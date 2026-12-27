"""Tests run only against temporary folders."""

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import deduplicator  # noqa: E402

OLD = 1_500_000_000
NEW = 1_700_000_000


class NameTests(unittest.TestCase):
    def test_copy_names(self):
        cases = {
            "a (1).txt": "a.txt",
            "a (1) (1).txt": "a.txt",
            "._a (1).pdf": "._a.pdf",
            "README (1)": "README",
            "v1.2 notes (1).doc": "v1.2 notes.doc",
            "archive.tar (1).gz": "archive.tar.gz",
        }
        for copy, original in cases.items():
            with self.subTest(copy=copy):
                self.assertEqual(deduplicator.original_name(copy), original)

    def test_other_names(self):
        for name in ("a.txt", "a (2).txt", "a(1).txt", " (1).txt", "a (1) final.txt"):
            with self.subTest(name=name):
                self.assertIsNone(deduplicator.original_name(name))


class RunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "share"
        self.root.mkdir()
        self.log = self.base / "run.log"

    def make(self, name, content="same", mtime=NEW):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        os.utime(path, (mtime, mtime))
        return path

    def run_tool(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            status = deduplicator.main(
                [str(self.root), "--log", str(self.log), "--pause", "0", *extra])
        return status, out.getvalue()

    def test_dry_run_changes_nothing(self):
        original = self.make("a.txt")
        copy = self.make("a (1).txt", mtime=OLD)
        status, out = self.run_tool()
        self.assertEqual(status, 0)
        self.assertTrue(copy.exists())
        self.assertEqual(original.stat().st_mtime, NEW)
        self.assertIn("would delete: 1", out)
        self.assertIn("dates to restore: 1", out)

    def test_apply_deletes_and_restores_date(self):
        original = self.make("deep/er/a.txt")
        copy = self.make("deep/er/a (1).txt", mtime=OLD)
        status, out = self.run_tool("--apply")
        self.assertEqual(status, 0)
        self.assertFalse(copy.exists())
        self.assertEqual(original.stat().st_mtime, OLD)
        self.assertIn("deleted: 1", out)

    def test_newer_copy_does_not_change_date(self):
        original = self.make("a.txt", mtime=OLD)
        self.make("a (1).txt", mtime=NEW)
        self.run_tool("--apply")
        self.assertEqual(original.stat().st_mtime, OLD)

    def test_double_copy_without_single_copy(self):
        self.make("a.txt")
        double = self.make("a (1) (1).txt")
        self.run_tool("--apply")
        self.assertFalse(double.exists())

    def test_oldest_of_several_copies_wins(self):
        original = self.make("a.txt")
        self.make("a (1).txt", mtime=OLD + 100)
        self.make("a (1) (1).txt", mtime=OLD)
        self.run_tool("--apply")
        self.assertEqual(original.stat().st_mtime, OLD)

    def test_keeps_anything_not_identical(self):
        self.make("a.txt", "one")
        same_size = self.make("a (1).txt", "two")
        self.make("b.txt", "one")
        other_size = self.make("b (1).txt", "longer")
        orphan = self.make("c (1).txt")
        status, out = self.run_tool("--apply")
        self.assertEqual(status, 0)
        for path in (same_size, other_size, orphan):
            self.assertTrue(path.exists(), path)
        self.assertIn("kept, different: 2", out)
        self.assertIn("kept, no original: 1", out)

    def test_symlinks_and_excluded_folders_are_untouched(self):
        self.make("a.txt")
        (self.root / "a (1).txt").symlink_to("a.txt")
        self.make("#recycle/b.txt")
        recycled = self.make("#recycle/b (1).txt")
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "c.txt").write_text("same")
        (outside / "c (1).txt").write_text("same")
        (self.root / "link").symlink_to(outside)
        self.run_tool("--apply")
        self.assertTrue((self.root / "a (1).txt").is_symlink())
        self.assertTrue(recycled.exists())
        self.assertTrue((outside / "c (1).txt").exists())

    def test_folders_named_like_copies_are_searched_not_removed(self):
        self.make("dir (1)/a.txt")
        copy = self.make("dir (1)/a (1).txt")
        self.run_tool("--apply")
        self.assertFalse(copy.exists())
        self.assertTrue((self.root / "dir (1)" / "a.txt").exists())

    def test_copy_is_kept_when_date_cannot_be_set(self):
        self.make("a.txt")
        copy = self.make("a (1).txt", mtime=OLD)
        with mock.patch.object(deduplicator.os, "utime", side_effect=OSError("refused")):
            status, out = self.run_tool("--apply")
        self.assertEqual(status, 1)
        self.assertTrue(copy.exists())
        self.assertIn("failed: 1", out)

    def test_copy_is_kept_when_date_silently_does_not_change(self):
        self.make("a.txt")
        copy = self.make("a (1).txt", mtime=OLD)
        with mock.patch.object(deduplicator.os, "utime"):
            status, _ = self.run_tool("--apply")
        self.assertEqual(status, 1)
        self.assertTrue(copy.exists())

    def test_log_escapes_newlines(self):
        self.make("a\nb.txt")
        self.make("a\nb (1).txt")
        self.run_tool()
        for line in self.log.read_text().splitlines():
            self.assertIn("\t", line)

    def test_progress_reports_percent_and_folder_count(self):
        for folder in ("one", "two"):
            self.make(f"{folder}/a.txt")
            self.make(f"{folder}/a (1).txt")
        stream = io.StringIO()
        with open(self.log, "w") as log:
            progress = deduplicator.Progress(stream=stream)
            progress.interval = 0
            tool = deduplicator.Deduplicator(self.root, False, log, progress, pause=0)
            tool.run()
        self.assertIn("folder 1 of 2", stream.getvalue())
        self.assertIn("[100%] folder 2 of 2", stream.getvalue())

    def test_original_edited_between_copies_is_not_trusted(self):
        original = self.make("a.txt", "AAAA")
        self.make("a (1) (1).txt", "AAAA")  # sorts, and is handled, first
        second = self.make("a (1).txt", "AAAA")
        real_unlink = os.unlink

        def unlink_then_edit(path):
            real_unlink(path)
            original.write_text("BBBB")

        with mock.patch.object(deduplicator.os, "unlink", unlink_then_edit):
            self.run_tool("--apply")
        self.assertEqual(second.read_text(), "AAAA")

    @unittest.skipUnless(sys.platform == "darwin", "resource forks are macOS only")
    def test_different_resource_forks_are_kept(self):
        original = self.make("font", "")
        copy = self.make("font (1)", "")
        for path, data in ((original, b"one"), (copy, b"two")):
            with open(f"{path}/..namedfork/rsrc", "wb") as fork:
                fork.write(data)
        self.run_tool("--apply")
        self.assertTrue(copy.exists())

    def test_sidecar_stays_with_a_kept_file(self):
        self.make("f.pdf", "one")
        kept = self.make("f (1).pdf", "two")
        self.make("._f.pdf", "meta")
        side = self.make("._f (1).pdf", "meta")
        self.run_tool("--apply")
        self.assertTrue(kept.exists())
        self.assertTrue(side.exists())

    def test_different_sidecar_keeps_the_file(self):
        self.make("f.pdf")
        copy = self.make("f (1).pdf")
        self.make("._f.pdf", "one")
        side = self.make("._f (1).pdf", "two")
        self.run_tool("--apply")
        self.assertTrue(copy.exists())
        self.assertTrue(side.exists())

    def test_matching_file_and_sidecar_are_both_removed(self):
        self.make("f.pdf")
        copy = self.make("f (1).pdf")
        self.make("._f.pdf", "meta")
        side = self.make("._f (1).pdf", "meta")
        _, out = self.run_tool("--apply")
        self.assertFalse(copy.exists())
        self.assertFalse(side.exists())
        self.assertIn("deleted: 2", out)

    def test_sidecar_removed_by_the_share_is_counted(self):
        self.make("f.pdf")
        self.make("f (1).pdf")
        self.make("._f.pdf", "meta")
        side = self.make("._f (1).pdf", "meta")
        real_unlink = os.unlink

        def unlink_with_sidecar(path):
            real_unlink(path)
            if path.endswith("/f (1).pdf"):
                real_unlink(side)

        with mock.patch.object(deduplicator.os, "unlink", unlink_with_sidecar):
            status, out = self.run_tool("--apply")
        self.assertEqual(status, 0)
        self.assertIn("deleted: 2", out)

    def test_dropped_share_is_not_success(self):
        self.make("a.txt")
        self.make("a (1).txt")
        real_plan = deduplicator.Deduplicator.plan

        def plan_then_unmount(tool, found):
            real_plan(tool, found)
            self.root.rename(self.base / "gone")

        with mock.patch.object(deduplicator.Deduplicator, "plan", plan_then_unmount):
            status, _ = self.run_tool("--apply")
        self.assertEqual(status, 2)

    def test_permission_errors_do_not_abort(self):
        for number in range(deduplicator.MAX_CONSECUTIVE_ERRORS + 2):
            folder = self.root / f"locked{number:02d}"
            folder.mkdir()
            folder.chmod(0)
            self.addCleanup(folder.chmod, 0o700)
        self.make("z/a.txt")
        copy = self.make("z/a (1).txt")
        status, _ = self.run_tool("--apply")
        self.assertEqual(status, 1)
        self.assertFalse(copy.exists())

    def test_dry_run_and_apply_count_the_same_dates(self):
        self.make("a.txt")
        self.make("a (1).txt", mtime=OLD)
        self.make("a (1) (1).txt", mtime=OLD)
        _, dry = self.run_tool()
        _, real = self.run_tool("--apply")
        self.assertIn("dates to restore: 1", dry)
        self.assertIn("dates restored: 1", real)

    def make_plan(self):
        plan = self.base / "run.plan"
        self.run_tool("--plan", str(plan))
        return plan

    def test_plan_is_applied_without_reading_content_again(self):
        original = self.make("d/a.txt")
        copy = self.make("d/a (1).txt", mtime=OLD)
        self.make("d/a (1) (1).txt", mtime=OLD + 100)
        self.make("._x", "meta")
        self.make("x")
        self.make("x (1)")
        side = self.make("._x (1)", "meta")
        plan = self.make_plan()
        self.assertTrue(plan.exists())
        with mock.patch.object(deduplicator.Deduplicator, "checksum",
                               side_effect=AssertionError("content was read")):
            status, out = self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(status, 0)
        self.assertFalse(copy.exists())
        self.assertFalse(side.exists())
        self.assertEqual(original.stat().st_mtime, OLD)
        self.assertIn("deleted: 4", out)
        self.assertIn("compared again: 0", out)
        self.assertFalse(plan.exists(), "a used-up plan is removed")

    def test_changed_files_are_compared_again(self):
        self.make("a.txt", "AAAA")
        edited = self.make("a (1).txt", "AAAA")
        original = self.make("b.txt", "AAAA")
        other = self.make("b (1).txt", "AAAA")
        plan = self.make_plan()
        edited.write_text("BBBB")
        original.write_text("CCCC")
        _, out = self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(edited.read_text(), "BBBB")
        self.assertTrue(other.exists())
        self.assertIn("compared again: 2", out)

    def test_plan_leaves_new_duplicates_alone(self):
        self.make("a.txt")
        self.make("a (1).txt")
        plan = self.make_plan()
        self.make("b.txt")
        new = self.make("b (1).txt")
        self.run_tool("--apply", "--plan", str(plan))
        self.assertTrue(new.exists())

    def test_plan_for_another_folder_is_refused(self):
        self.make("a.txt")
        copy = self.make("a (1).txt")
        plan = self.make_plan()
        data = json.loads(plan.read_text())
        data["root"] = str(self.base / "elsewhere")
        plan.write_text(json.dumps(data))
        status, _ = self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(status, 2)
        self.assertTrue(copy.exists())
        self.assertTrue(plan.exists())

    def test_tampered_plan_cannot_reach_other_files(self):
        self.make("a.txt")
        self.make("a (1).txt")
        plan = self.make_plan()
        good = json.loads(plan.read_text())
        outside = self.base / "keep.txt"
        outside.write_text("same")
        for folder, name in (("..", "a (1).txt"), ("/tmp", "a (1).txt"),
                             (".", "a.txt"), (".", "../keep.txt")):
            with self.subTest(folder=folder, name=name):
                bad = json.loads(json.dumps(good))
                bad["folders"][0]["path"] = folder
                bad["folders"][0]["units"][0][0]["name"] = name
                plan.write_text(json.dumps(bad))
                status, _ = self.run_tool("--apply", "--plan", str(plan))
                self.assertEqual(status, 2)
        self.assertTrue(outside.exists())
        self.assertTrue((self.root / "a.txt").exists())

    def test_folder_replaced_by_a_link_is_skipped(self):
        self.make("d/a.txt")
        self.make("d/a (1).txt")
        plan = self.make_plan()
        moved = self.base / "moved"
        (self.root / "d").rename(moved)
        (self.root / "d").symlink_to(moved)
        self.run_tool("--apply", "--plan", str(plan))
        self.assertTrue((moved / "a (1).txt").exists())

    def test_stale_plan_is_not_trusted_after_our_date_change(self):
        original = self.make("a.txt", "AAAA")
        newer = self.make("a (1) (1).txt", "AAAA")
        only_old = self.make("a (1).txt", "AAAA")
        plan = self.make_plan()
        for path, mtime in ((original, NEW + 100), (newer, OLD)):
            path.write_text("BBBB")
            os.utime(path, (mtime, mtime))
        self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(only_old.read_text(), "AAAA")

    def test_exclude_applies_to_a_plan(self):
        self.make("keep/a.txt")
        copy = self.make("keep/a (1).txt")
        plan = self.make_plan()
        self.run_tool("--apply", "--plan", str(plan), "--exclude", "keep")
        self.assertTrue(copy.exists())
        self.assertTrue(plan.exists(), "something was skipped")

    def test_rerun_removes_a_sidecar_left_by_an_interrupted_run(self):
        self.make("x")
        copy = self.make("x (1)")
        self.make("._x", "meta")
        side = self.make("._x (1)", "meta")
        plan = self.make_plan()
        copy.unlink()
        status, _ = self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(status, 0)
        self.assertFalse(side.exists())

    def test_dry_run_gives_estimate_and_command(self):
        self.make("a.txt")
        self.make("a (1).txt")
        _, direct = self.run_tool("--exclude", "x y")
        self.assertIn("run time estimate: under a minute", direct)
        self.assertIn("run this script:", direct)
        self.assertIn("--apply --pause 0 --exclude 'x y'", direct)
        _, planned = self.run_tool("--plan", str(self.base / "p.plan"))
        self.assertIn("--apply --plan", planned)

    def test_nothing_to_apply(self):
        self.make("a.txt")
        _, out = self.run_tool()
        self.assertIn("nothing to apply", out)
        self.assertNotIn("run this script", out)

    def test_apply_needs_a_named_plan(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            deduplicator.parse_args([str(self.root), "--apply", "--plan"])

    def test_existing_plan_is_not_overwritten(self):
        plan = self.base / "run.plan"
        plan.write_text("mine")
        status, _ = self.run_tool("--plan", str(plan))
        self.assertEqual(status, 2)
        self.assertEqual(plan.read_text(), "mine")

    def test_default_names_are_per_target_and_process(self):
        name = deduplicator.default_path(Path("/x/My Share"), ".plan").name
        self.assertRegex(name, rf"^My_Share-\d{{8}}-\d{{6}}-{os.getpid()}\.plan$")

    def test_missing_root(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(deduplicator.main([str(self.base / "nope")]), 2)


@unittest.skipUnless(hasattr(os, "chflags"), "file locks need macOS or BSD")
class LockTests(unittest.TestCase):
    setUp_base = RunTests.setUp
    make = RunTests.make
    run_tool = RunTests.run_tool

    def setUp(self):
        self.setUp_base()
        self.addCleanup(self.unlock_all)  # or the folder cannot be removed

    def unlock_all(self):
        for path in self.base.rglob("*"):
            os.chflags(path, 0)

    def lock(self, path):
        os.chflags(path, stat.UF_IMMUTABLE)

    def locked(self, path):
        return bool(path.stat().st_flags & stat.UF_IMMUTABLE)

    def test_dry_run_reports_locks_and_changes_nothing(self):
        original = self.make("a.txt")
        copy = self.make("a (1).txt")
        self.lock(copy)
        _, out = self.run_tool()
        self.assertIn("locked copies: 1", out)
        self.assertTrue(self.locked(copy))
        self.assertFalse(self.locked(original))

    def test_locked_copy_is_deleted_and_the_lock_moves_to_the_original(self):
        original = self.make("a.txt")
        copy = self.make("a (1).txt", mtime=OLD)
        self.lock(copy)
        status, out = self.run_tool("--apply")
        self.assertEqual(status, 0, out)
        self.assertFalse(copy.exists())
        self.assertTrue(self.locked(original))
        self.assertEqual(original.stat().st_mtime, OLD)

    def test_already_locked_original_still_gets_the_date(self):
        original = self.make("a.txt")
        self.make("a (1).txt", mtime=OLD)
        self.lock(original)
        status, out = self.run_tool("--apply")
        self.assertEqual(status, 0, out)
        self.assertEqual(original.stat().st_mtime, OLD)
        self.assertTrue(self.locked(original))

    def test_locked_copy_that_differs_stays_locked(self):
        original = self.make("a.txt", "one")
        copy = self.make("a (1).txt", "two")
        self.lock(copy)
        self.run_tool("--apply")
        self.assertTrue(self.locked(copy))
        self.assertFalse(self.locked(original))

    def test_lock_is_restored_when_delete_fails(self):
        self.make("a.txt")
        copy = self.make("a (1).txt")
        self.lock(copy)
        with mock.patch.object(deduplicator.os, "unlink", side_effect=OSError("refused")):
            status, _ = self.run_tool("--apply")
        self.assertEqual(status, 1)
        self.assertTrue(self.locked(copy))
        self.assertFalse(self.locked(self.root / "a.txt"))

    def test_interrupt_puts_the_locks_back(self):
        original = self.make("a.txt")
        copy = self.make("a (1).txt")
        self.lock(copy)
        with mock.patch.object(deduplicator.os, "unlink", side_effect=KeyboardInterrupt):
            status, _ = self.run_tool("--apply")
        self.assertEqual(status, 130)
        self.assertTrue(self.locked(copy))
        self.assertFalse(self.locked(original))

    def test_locked_original_is_relocked_if_checking_the_unlock_fails(self):
        original = self.make("a.txt")
        self.make("a (1).txt", mtime=OLD)
        self.lock(original)
        real = deduplicator.set_locked

        def fail_after_unlocking(path, locked):
            real(path, locked)
            if not locked:
                raise OSError("timed out")

        with mock.patch.object(deduplicator, "set_locked", fail_after_unlocking):
            self.run_tool("--apply")
        self.assertTrue(self.locked(original))

    def test_two_locked_copies_with_a_plan(self):
        original = self.make("a.txt")
        first = self.make("a (1).txt", mtime=OLD + 100)
        second = self.make("a (1) (1).txt", mtime=OLD)
        self.lock(first)
        self.lock(second)
        plan = self.base / "p.plan"
        self.run_tool("--plan", str(plan))
        status, out = self.run_tool("--apply", "--plan", str(plan))
        self.assertEqual(status, 0, out)
        self.assertFalse(first.exists() or second.exists())
        self.assertIn("compared again: 0", out)
        self.assertEqual(original.stat().st_mtime, OLD)
        self.assertTrue(self.locked(original))


if __name__ == "__main__":
    unittest.main()
