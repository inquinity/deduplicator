#!/usr/bin/env python3
"""Remove "name (1).ext" duplicates left behind by a Mac bulk copy.

A copy is removed only when the original ("name.ext", same folder) exists and
has identical content. Before removal, the original's modification date is set
to the earlier of the two dates, so the true file date survives.

Nothing changes unless --apply is given. With --plan, a dry run saves what it
verified, and --apply can use that instead of reading every file again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

# "name (1).ext", "name (1) (1).ext", "name (1)" and "._name (1).ext"
COPY_PATTERN = re.compile(r"^(?P<stem>.+?)(?: \(1\))+(?P<ext>\.[^.]*)?$", re.DOTALL)

DEFAULT_EXCLUDES = (
    ".Spotlight-V100",
    ".TemporaryItems",
    ".Trashes",
    ".fseventsd",
    "#recycle",
    "#snapshot",
    "@Recently-Snapshot",
    "@Recycle",
    "@eaDir",
)

CHUNK_SIZE = 1024 * 1024
FILE_WEIGHT = 256 * 1024  # progress weight of one file, on top of its bytes
DATE_TOLERANCE_NS = 2_000_000_000  # some network file systems round times
MAX_CONSECUTIVE_ERRORS = 20
PLAN_FORMAT = "deduplicator-plan"
PLAN_VERSION = 1
RECORD_FIELDS = {"name": str, "original": str, "size": int, "mtime_ns": int,
                 "original_mtime_ns": int, "sha256": str, "rsrc": str}


LOCKED = stat.UF_IMMUTABLE  # "uchg", Finder's Locked box, SMB read-only


def is_locked(info) -> bool:
    return bool(getattr(info, "st_flags", 0) & LOCKED)


def set_locked(path: str, locked: bool) -> None:
    """Change only the lock, and confirm that the change took."""
    flags = os.lstat(path).st_flags
    os.chflags(path, flags | LOCKED if locked else flags & ~LOCKED)
    if is_locked(os.lstat(path)) != locked:
        raise OSError(f"could not {'lock' if locked else 'unlock'} {path}")


class Abort(Exception):
    """The run cannot safely continue."""


def original_name(name: str) -> str | None:
    """Return the original's name for a copy name, or None if not a copy."""
    match = COPY_PATTERN.match(name)
    if not match:
        return None
    return match["stem"] + (match["ext"] or "")


def printable(text: str) -> str:
    """Escape characters that would break a log line or the terminal."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape", "backslashreplace").decode()
        for char in text
    )


def human_bytes(count: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} TB"


def human_time(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{seconds:02d}s"


class Progress:
    """One updating line on a terminal; an occasional line otherwise."""

    def __init__(self, stream=None, enabled: bool = True):
        self.stream = stream or sys.stderr
        self.enabled = enabled
        self.tty = self.stream.isatty()
        self.interval = 0.2 if self.tty else 15.0
        self.last = 0.0

    def update(self, message: str, force: bool = False) -> None:
        now = time.monotonic()
        if not self.enabled or (not force and now - self.last < self.interval):
            return
        self.last = now
        if self.tty:
            width = shutil.get_terminal_size().columns - 1
            self.stream.write("\r\x1b[K" + message[:width])
        else:
            self.stream.write(message + "\n")
        self.stream.flush()

    def finish(self) -> None:
        if self.enabled and self.tty:
            self.stream.write("\n")
            self.stream.flush()


class Candidate:
    """A file whose name marks it as a copy, with what the scan learned."""

    def __init__(self, name: str, original: str, size: int, original_size: int | None,
                 record: dict | None = None):
        self.name = name
        self.original = original
        self.size = size
        self.original_size = original_size  # None: no usable original
        self.sidecar: Candidate | None = None  # this copy's "._" file
        self.record = record  # what a dry run verified, when working from a plan

    def read_size(self) -> int:
        """Bytes expected to be read to compare this file (both sides)."""
        if self.record or self.size != self.original_size:
            return 0
        return self.size + self.original_size


class Match:
    """A copy proven identical to its original."""

    def __init__(self, copy: str, original: str, copy_stat, original_stat, digest):
        self.copy = copy
        self.original = original
        self.copy_stat = copy_stat
        self.original_stat = original_stat
        self.digest = digest


def load_plan(path: Path, root: str) -> list[tuple[str, list[Candidate]]]:
    """Read a plan, refusing anything that could reach outside the target."""
    try:
        with open(path, encoding="utf-8") as handle:
            plan = json.load(handle)
        if (plan["format"], plan["version"]) != (PLAN_FORMAT, PLAN_VERSION):
            raise ValueError("not a plan this version understands")
        if plan["root"] != root:
            raise ValueError(f"plan was made for {plan['root']}, not {root}")
        found = []
        for folder in plan["folders"]:
            relative = folder["path"]
            parts = relative.split("/")
            if relative != "." and any(p in ("", ".", "..") for p in parts):
                raise ValueError(f"unsafe folder: {relative!r}")
            units = []
            for records in folder["units"]:
                unit, *side = [plan_candidate(r) for r in records]
                if side:
                    if len(side) != 1 or side[0].name != "._" + unit.name:
                        raise ValueError(f"unexpected companion of {unit.name!r}")
                    unit.sidecar = side[0]
                units.append(unit)
            full = root if relative == "." else os.path.join(root, relative)
            found.append((full, units))
        return found
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Abort(f"cannot use plan {path}: {error}") from error


def plan_candidate(record: dict) -> Candidate:
    for field, kind in RECORD_FIELDS.items():
        if not isinstance(record[field], kind):
            raise ValueError(f"bad value for {field}")
    name, original = record["name"], record["original"]
    if "/" in name or original_name(name) != original or original in ("", ".", ".."):
        raise ValueError(f"not a copy and its original: {name!r}, {original!r}")
    return Candidate(name, original, record["size"], record["size"], record)


def save_plan(path: Path, root: str, folders: list) -> None:
    plan = {"format": PLAN_FORMAT, "version": PLAN_VERSION, "root": root,
            "created": datetime.now().isoformat(timespec="seconds"), "folders": folders}
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w", encoding="ascii") as handle:
        json.dump(plan, handle)
    os.replace(partial, path)


class Deduplicator:
    def __init__(self, root: Path, apply: bool, log, progress: Progress,
                 pause: float = 0.5, batch: int = 100, excludes=DEFAULT_EXCLUDES,
                 plan_path: Path | None = None):
        self.root = os.path.abspath(root)
        self.plan_path = plan_path  # read when applying, written by a dry run
        self.planned_folders: list = []
        self.folder_units: list = []
        self.retimed: dict = {}  # original -> (state before, after) our date changes
        self.apply = apply
        self.log_file = log
        self.progress = progress
        self.pause = pause
        self.batch = batch
        self.excludes = set(excludes)
        self.counts = dict.fromkeys(
            ("deleted", "would_delete", "dated", "locked", "rechecked", "no_original", "different",
             "gone", "skipped", "failed"), 0)
        self.folders_scanned = 0
        self.total_folders = 0
        self.total_files = 0
        self.total_work = 0
        self.done_work = 0
        self.total_bytes = 0
        self.done_bytes = 0
        self.folder_number = 0
        self.file_number = 0
        self.consecutive_errors = 0
        self.root_device = None
        self.digests: dict = {}  # original -> (state, digest), current folder
        self.planned: dict = {}  # original -> date a dry run would give it
        self.started = 0.0
        self.scan_seconds = 0.0
        self.verify_seconds = 0.0
        self.paused_seconds = 0.0
        self.meta_seconds = 0.0  # small file operations: time and number
        self.meta_ops = 0
        self.current_folder = ""

    # -- logging ----------------------------------------------------------

    def log(self, action: str, path: str, detail: str = "") -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        fields = [stamp, action, printable(path)]
        if detail:
            fields.append(printable(detail))
        self.log_file.write("\t".join(fields) + "\n")
        self.log_file.flush()  # the log is the only record of what was removed

    def fail(self, path: str, error: Exception) -> None:
        self.counts["failed"] += 1
        self.log("FAILED", path, str(error))
        # Being refused one file or folder says nothing about the share.
        if not isinstance(error, PermissionError):
            self.consecutive_errors += 1
        if self.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            raise Abort(f"{self.consecutive_errors} errors in a row; is the share still mounted?")

    def check_root(self) -> None:
        """A missing file must not be confused with a dropped share."""
        try:
            device = os.stat(self.root).st_dev
        except OSError as error:
            raise Abort(f"lost access to {self.root}: {error}") from error
        if device != self.root_device:
            raise Abort(f"{self.root} is no longer the same volume; was the share dropped?")

    # -- phase 1: scan ----------------------------------------------------

    def scan(self) -> list[tuple[str, list[Candidate]]]:
        """List every folder once and collect the candidates in each."""
        self.root_device = os.stat(self.root).st_dev
        pending = [self.root]
        found = []
        candidate_count = 0
        while pending:
            folder = pending.pop()
            files = {}
            subfolders = []
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError as error:  # one bad entry, not the folder
                            self.fail(entry.path, error)
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            if entry.name not in self.excludes and info.st_dev == self.root_device:
                                subfolders.append(entry.path)
                        elif stat.S_ISREG(info.st_mode):
                            files[entry.name] = info.st_size
            except OSError as error:
                if folder == self.root:
                    raise Abort(f"cannot list {self.root}: {error}") from error
                self.check_root()
                self.fail(folder, error)
                continue
            self.consecutive_errors = 0
            self.folders_scanned += 1
            pending.extend(sorted(subfolders, reverse=True))

            candidates = []
            for name, size in files.items():
                original = original_name(name)
                if original is not None:
                    candidates.append(Candidate(name, original, size, files.get(original)))
            if candidates:
                candidates.sort(key=lambda c: c.name)
                candidate_count += len(candidates)
                found.append((folder, self.attach_sidecars(candidates)))
            self.progress.update(
                f"Scanning: {self.folders_scanned} folders, {candidate_count} copies found")
        self.progress.update(
            f"Scanned: {self.folders_scanned} folders, {candidate_count} copies found", force=True)
        self.progress.finish()
        return found

    @staticmethod
    def attach_sidecars(candidates: list[Candidate]) -> list[Candidate]:
        """Join each "._name (1)" to "name (1)" so they are decided together."""
        by_name = {c.name: c for c in candidates}
        units = []
        for c in candidates:
            owner = by_name.get(c.name[2:]) if c.name.startswith("._") else None
            if owner:
                owner.sidecar = c
            else:
                units.append(c)
        return units

    def plan(self, found) -> None:
        """Total up the work so that progress can be shown as a percentage."""
        self.total_folders = len(found)
        for _, units in found:
            for unit in units:
                for c in filter(None, (unit, unit.sidecar)):
                    self.total_files += 1
                    self.total_bytes += c.read_size()
                    self.total_work += FILE_WEIGHT + c.read_size()

    # -- phase 2: verify and remove ---------------------------------------

    def status(self, force: bool = False) -> None:
        self.total_bytes = max(self.total_bytes, self.done_bytes)
        fraction = min(self.done_work / self.total_work, 1.0) if self.total_work else 1.0
        elapsed = time.monotonic() - self.started
        eta = human_time(elapsed * (1 - fraction) / fraction) if fraction > 0.01 else "--"
        self.progress.update(
            f"[{int(fraction * 100):3d}%] folder {self.folder_number} of {self.total_folders}"
            f" | file {self.file_number} of {self.total_files}"
            f" | {human_bytes(self.done_bytes)} of {human_bytes(self.total_bytes)}"
            f" | ETA {eta} | {printable(self.current_folder)}",
            force=force)

    def timed(self, operation, *args):
        start = time.monotonic()
        try:
            return operation(*args)
        finally:
            self.meta_seconds += time.monotonic() - start
            self.meta_ops += 1

    def checksum(self, path: str) -> str:
        checksum = hashlib.sha256()
        with open(path, "rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                checksum.update(chunk)
                self.done_bytes += len(chunk)
                self.done_work += len(chunk)
                self.status()
        return checksum.hexdigest()

    def digest(self, path: str) -> tuple[str, str]:
        """Checksums of the content and of the Mac resource fork."""
        return self.checksum(path), self.fork_digest(path)

    def fork_digest(self, path: str) -> str:
        return self.timed(self.read_fork, path)

    def read_fork(self, path: str) -> str:
        fork = hashlib.sha256()
        try:
            with open(os.path.join(path, "..namedfork", "rsrc"), "rb") as handle:
                while chunk := handle.read(CHUNK_SIZE):
                    fork.update(chunk)
        except (FileNotFoundError, NotADirectoryError):
            pass  # no resource forks here
        return fork.hexdigest()

    def unchanged(self, match: Match, record: dict) -> bool:
        """True if both files still look as they did when the plan verified them."""
        copy, original = match.copy_stat, match.original_stat
        expected = (record["size"], record["original_mtime_ns"])
        before, after = self.retimed.get(match.original, (None, None))
        if before == expected:  # we moved it, starting from the verified state
            expected = after
        return ((copy.st_size, copy.st_mtime_ns) == (record["size"], record["mtime_ns"])
                and (original.st_size, original.st_mtime_ns) == expected
                # Resource forks are small and can change without the date moving.
                and self.fork_digest(match.copy) == record["rsrc"]
                and self.fork_digest(match.original) == record["rsrc"])

    def keep(self, reason: str, path: str, detail: str = "") -> None:
        key = {"KEPT-NO-ORIGINAL": "no_original", "KEPT-DIFFERENT": "different",
               "ALREADY-GONE": "gone", "SKIPPED": "skipped"}[reason]
        self.counts[key] += 1
        self.log(reason, path, detail)

    def verify(self, folder: str, candidate: Candidate) -> Match | None:
        """Prove a copy identical to its original, or log why it is kept."""
        copy = os.path.join(folder, candidate.name)
        original = os.path.join(folder, candidate.original)
        if candidate.original_size is None:
            return self.keep("KEPT-NO-ORIGINAL", copy)
        if candidate.size != candidate.original_size:
            return self.keep("KEPT-DIFFERENT", copy, "size differs")

        try:
            copy_before = self.timed(os.lstat, copy)
        except FileNotFoundError:
            self.check_root()
            return self.keep("ALREADY-GONE", copy)
        original_before = self.timed(os.lstat, original)
        if not (stat.S_ISREG(copy_before.st_mode) and stat.S_ISREG(original_before.st_mode)):
            return self.keep("SKIPPED", copy, "not a regular file")
        if os.path.samestat(copy_before, original_before):
            return self.keep("SKIPPED", copy, "same file as the original")

        if candidate.record:
            planned = Match(copy, original, copy_before, original_before,
                            (candidate.record["sha256"], candidate.record["rsrc"]))
            if self.unchanged(planned, candidate.record):
                return planned
            self.counts["rechecked"] += 1
            self.log("RECHECKING", copy, "changed since the plan was made")
            self.total_work += 2 * candidate.size
            self.total_bytes += 2 * candidate.size

        # Reuse the original's checksum only while it looks untouched.
        state = (original_before.st_size, original_before.st_mtime_ns)
        cached = self.digests.get(original)
        if cached is None or cached[0] != state:
            cached = self.digests[original] = (state, self.digest(original))
        copy_digest = self.digest(copy)
        if copy_digest != cached[1]:
            return self.keep("KEPT-DIFFERENT", copy, "content or resource fork differs")

        # Neither file may have changed while being read.
        copy_now = os.lstat(copy)
        original_now = os.lstat(original)
        for before, now in ((copy_before, copy_now), (original_before, original_now)):
            if (before.st_size, before.st_mtime_ns) != (now.st_size, now.st_mtime_ns):
                return self.keep("SKIPPED", copy, "changed during comparison")
        return Match(copy, original, copy_now, original_now, copy_digest)

    def remove(self, match: Match) -> None:
        """Move the older date to the original, then delete the copy."""
        wanted = match.copy_stat.st_mtime_ns
        current = self.planned.get(match.original, match.original_stat.st_mtime_ns)
        needs_date = wanted < current - DATE_TOLERANCE_NS
        date_text = datetime.fromtimestamp(match.copy_stat.st_mtime).isoformat(
            sep=" ", timespec="seconds")
        detail = f"sha256={match.digest[0]}"
        locked = is_locked(match.copy_stat)
        if not self.apply:
            if needs_date:
                self.planned[match.original] = wanted
                self.counts["dated"] += 1
                self.log("WOULD-SET-DATE", match.original, date_text)
            if locked:
                self.counts["locked"] += 1
                self.log("WOULD-UNLOCK", match.copy)
            self.counts["would_delete"] += 1
            self.log("WOULD-DELETE", match.copy, detail)
            return

        if needs_date:
            relock = is_locked(os.lstat(match.original))
            try:
                if relock:  # a locked file cannot be given a date
                    set_locked(match.original, False)
                os.utime(match.original, ns=(match.original_stat.st_atime_ns, wanted))
            finally:
                if relock:
                    set_locked(match.original, True)
            after = os.lstat(match.original)
            if abs(after.st_mtime_ns - wanted) > DATE_TOLERANCE_NS:
                raise OSError("date on the original did not change; copy kept")
            was = (match.original_stat.st_size, match.original_stat.st_mtime_ns)
            state = (after.st_size, after.st_mtime_ns)
            first, last = self.retimed.get(match.original, (None, None))
            self.retimed[match.original] = (first if last == was else was, state)
            cached = self.digests.pop(match.original, None)
            if cached and cached[0] == was:  # our change, content untouched
                self.digests[match.original] = (state, cached[1])
            self.counts["dated"] += 1
            self.log("SET-DATE", match.original, date_text)
        if locked:
            self.unlock_and_delete(match)
        else:
            os.unlink(match.copy)
        self.counts["deleted"] += 1
        self.log("DELETED", match.copy, detail)

    def unlock_and_delete(self, match: Match) -> None:
        """Delete a locked copy, leaving its lock on the original."""
        lock_original = not is_locked(os.lstat(match.original))
        try:
            if lock_original:
                set_locked(match.original, True)
            set_locked(match.copy, False)
            os.unlink(match.copy)
        except BaseException:  # including Ctrl-C: put both locks back
            if os.path.lexists(match.copy):
                set_locked(match.copy, True)
                if lock_original:
                    set_locked(match.original, False)
            raise
        if lock_original:
            self.log("LOCKED-ORIGINAL", match.original)
        self.counts["locked"] += 1
        self.log("UNLOCKED", match.copy, "to delete it")

    def record(self, *matches: Match) -> None:
        """Keep what a dry run verified, for the plan."""
        if self.apply or not self.plan_path:
            return
        self.folder_units.append([{
            "name": os.path.basename(m.copy),
            "original": os.path.basename(m.original),
            "size": m.copy_stat.st_size,
            "mtime_ns": m.copy_stat.st_mtime_ns,
            "original_mtime_ns": m.original_stat.st_mtime_ns,
            "sha256": m.digest[0],
            "rsrc": m.digest[1],
        } for m in matches])

    def excluded(self, folder: str) -> bool:
        return bool(self.excludes.intersection(os.path.relpath(folder, self.root).split(os.sep)))

    def check_folder(self, folder: str) -> bool:
        """A planned folder must still be a real folder inside the target."""
        relative = os.path.relpath(folder, self.root)
        expected = os.path.normpath(os.path.join(os.path.realpath(self.root), relative))
        try:
            return (os.path.realpath(folder) == expected
                    and os.stat(folder).st_dev == self.root_device)
        except OSError:
            return False

    def process(self, folder: str, unit: Candidate) -> bool:
        """Decide on one copy and its "._" file. True if the share was used."""
        copy = os.path.join(folder, unit.name)
        side = unit.sidecar
        if side and not os.path.lexists(copy):
            self.check_root()
            self.keep("ALREADY-GONE", copy)
            unit, side = side, None
            copy = os.path.join(folder, unit.name)
        if unit.name.startswith("._") and os.path.lexists(os.path.join(folder, unit.name[2:])):
            self.keep("SKIPPED", copy, "the file it describes is still there")
            return True
        side_name = "._" + unit.name
        side_path = os.path.join(folder, side_name)
        if side is None and not unit.name.startswith("._") and os.path.lexists(side_path):
            self.keep("SKIPPED", copy, 'has a "._" file that was not examined')
            return True

        read_before = self.done_bytes
        match = self.verify(folder, unit)
        if side is None:
            if match:
                self.remove(match)
                self.record(match)
            return bool(match) or self.done_bytes > read_before
        if match is None:
            self.keep("SKIPPED", side_path, "kept with its file")
            return self.done_bytes > read_before
        side_match = self.verify(folder, side)
        if side_match is None:
            self.keep("SKIPPED", copy, 'kept because its "._" file is not a verified copy')
            return True

        self.record(match, side_match)
        self.remove(match)
        if self.apply and not os.path.lexists(side_match.copy):
            self.check_root()  # the share removed it along with its file
            self.counts["deleted"] += 1
            self.log("DELETED", side_match.copy, "removed by the share with its file")
        else:
            self.remove(side_match)
        return True

    def run(self) -> None:
        mode = "APPLY" if self.apply else "DRY-RUN"
        self.log("START", self.root, mode)
        from_plan = self.apply and self.plan_path is not None
        if from_plan:
            found = load_plan(self.plan_path, self.root)
            self.root_device = os.stat(self.root).st_dev
            self.log("PLAN", str(self.plan_path))
        else:
            start = time.monotonic()
            found = self.scan()
            self.scan_seconds = time.monotonic() - start
        self.plan(found)
        self.started = time.monotonic()
        since_pause = 0
        for number, (folder, units) in enumerate(found, 1):
            self.folder_number = number
            self.current_folder = os.path.relpath(folder, self.root)
            self.digests = {}
            self.planned = {}
            self.retimed = {}
            self.folder_units = []
            self.check_root()
            if from_plan and (self.excluded(folder) or not self.check_folder(folder)):
                members = [c for u in units for c in (u, u.sidecar) if c]
                self.file_number += len(members)
                self.done_work += FILE_WEIGHT * len(members)
                self.counts["skipped"] += len(members)
                self.log("SKIPPED", folder, "folder is excluded, missing or moved")
                continue
            self.status(force=not self.progress.tty)
            for unit in units:
                members = [c for c in (unit, unit.sidecar) if c]
                self.file_number += len(members)
                expected = self.done_work + sum(FILE_WEIGHT + c.read_size() for c in members)
                work_before = self.total_work
                try:
                    if self.process(folder, unit):
                        self.consecutive_errors = 0
                except OSError as error:
                    if isinstance(error, FileNotFoundError):
                        self.check_root()
                    self.fail(os.path.join(folder, unit.name), error)
                expected += self.total_work - work_before
                # Keep the percentage honest when a file needed no reading.
                self.done_work = max(self.done_work, expected)
                self.status()
                since_pause += len(members)
                if self.batch and since_pause >= self.batch:
                    self.rest()
                    since_pause = 0
            if self.folder_units:
                self.planned_folders.append(
                    {"path": os.path.relpath(folder, self.root), "units": self.folder_units})
            if number < len(found):
                self.rest()
                since_pause = 0
        if found:
            self.status(force=True)
            self.progress.finish()
        self.verify_seconds = time.monotonic() - self.started

    def rest(self) -> None:
        time.sleep(self.pause)
        self.paused_seconds += self.pause

    def estimate(self) -> float:
        """Rough seconds that applying this dry run would take."""
        files = self.counts["would_delete"]
        per_operation = self.meta_seconds / self.meta_ops if self.meta_ops else 0.0
        # delete; set and check a date; lock the original and unlock the copy
        writes = files + 2 * self.counts["dated"] + 4 * self.counts["locked"]
        if self.plan_path:  # per file: two lookups and two resource forks
            return self.paused_seconds + (4 * files + writes) * per_operation
        return self.scan_seconds + self.verify_seconds + writes * per_operation

    def summary(self) -> str:
        c = self.counts
        action = "deleted" if self.apply else "would delete"
        removed = c["deleted"] if self.apply else c["would_delete"]
        dated = "dates restored" if self.apply else "dates to restore"
        return (
            f"copies found: {self.total_files} in {self.total_folders} folders\n"
            f"{action}: {removed}\n"
            f"{dated}: {c['dated']}\n"
            f"locked copies: {c['locked']}\n"
            f"kept, no original: {c['no_original']}\n"
            f"kept, different: {c['different']}\n"
            f"already gone: {c['gone']}\n"
            f"compared again: {c['rechecked']}\n"
            f"skipped: {c['skipped']}\n"
            f"failed: {c['failed']}"
        )


def default_path(root: Path, suffix: str) -> Path:
    """A name of its own for each run: target, time and process."""
    target = re.sub(r"[^\w.-]+", "_", Path(os.path.abspath(root)).name) or "root"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{target[:80]}-{stamp}-{os.getpid()}{suffix}"
    return Path.home() / "Library" / "Logs" / "deduplicator" / name


def non_negative(kind):
    def parse(text):
        value = kind(text)
        if not value >= 0:
            raise argparse.ArgumentTypeError("must be zero or more")
        return value
    return parse


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description='Remove "name (1).ext" files that are identical to "name.ext" '
                    "in the same folder. Dry run unless --apply is given.")
    parser.add_argument("root", type=Path, help="folder to search, including all subfolders")
    parser.add_argument("--apply", action="store_true",
                        help="delete copies and restore dates (default: report only)")
    parser.add_argument("--log", type=Path, help="log file (default: ~/Library/Logs/deduplicator/)")
    parser.add_argument("--plan", nargs="?", const=True, metavar="FILE",
                        help="dry run: save a plan; with --apply: use the plan in FILE")
    parser.add_argument("--pause", type=non_negative(float), default=0.5, metavar="SECONDS",
                        help="pause after each folder and batch (default: 0.5)")
    parser.add_argument("--batch", type=non_negative(int), default=100, metavar="FILES",
                        help="also pause after this many files; 0 disables (default: 100)")
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME",
                        help="folder name to skip; may be repeated")
    parser.add_argument("--no-progress", action="store_true", help="do not show progress")
    args = parser.parse_args(argv)
    if args.apply and args.plan is True:
        parser.error("--apply --plan needs the plan file that the dry run printed")
    return args


def finish_plan(tool: Deduplicator, path: Path, status: int) -> None:
    """Discard a plan that has been used up."""
    if status == 0 and not tool.counts["failed"] and not tool.counts["skipped"]:
        path.unlink(missing_ok=True)
        print(f"plan used and removed: {path}")
    else:
        print(f"plan kept, so that you can run it again: {path}")


def apply_command(root: str, plan_path: Path | None, args) -> str:
    """The command that carries out this dry run, with the same settings."""
    command = [sys.executable, os.path.abspath(__file__), root, "--apply"]
    if plan_path:
        command += ["--plan", os.path.abspath(plan_path)]
    if args.pause != 0.5:
        command += ["--pause", f"{args.pause:g}"]
    if args.batch != 100:
        command += ["--batch", str(args.batch)]
    for name in args.exclude:
        command += ["--exclude", name]
    return shlex.join(command)


def next_steps(tool: Deduplicator, plan_path: Path | None, args) -> None:
    """Save the plan, then say how long applying takes and how to do it."""
    estimate = tool.estimate()  # before saving: depends on using a plan
    if plan_path:
        try:
            save_plan(plan_path, tool.root, tool.planned_folders)
        except OSError as error:
            print(f"error: cannot write plan {plan_path}: {error}", file=sys.stderr)
            return
        print(f"plan: {plan_path}")
    duration = "under a minute" if estimate < 60 else f"about {human_time(estimate)}"
    if tool.paused_seconds >= 60:
        duration += f" ({human_time(tool.paused_seconds)} of it pauses; --pause 0 removes them)"
    print(f"\nrun time estimate: {duration}")
    print(f"run this script:\n  {apply_command(tool.root, plan_path, args)}")


def main(argv=None) -> int:
    args = parse_args(argv)
    if not args.root.is_dir():
        print(f"error: not a folder: {args.root}", file=sys.stderr)
        return 2
    log_path = args.log or default_path(args.root, ".log")
    plan_path = None
    if args.plan:
        plan_path = default_path(args.root, ".plan") if args.plan is True else Path(args.plan)
        if not args.apply and plan_path.exists():
            print(f"error: will not overwrite {plan_path}", file=sys.stderr)
            return 2
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "a", encoding="utf-8", errors="backslashreplace")
    except OSError as error:
        print(f"error: cannot write log {log_path}: {error}", file=sys.stderr)
        return 2

    with log_file:
        tool = Deduplicator(
            args.root, args.apply, log_file, Progress(enabled=not args.no_progress),
            pause=args.pause, batch=args.batch,
            excludes=DEFAULT_EXCLUDES + tuple(args.exclude), plan_path=plan_path)
        status = 0
        try:
            tool.run()
        except KeyboardInterrupt:
            tool.progress.finish()
            print("interrupted; it is safe to run again", file=sys.stderr)
            status = 130
        except Abort as error:
            tool.progress.finish()
            print(f"error: {error}", file=sys.stderr)
            status = 2
        summary = tool.summary()
        tool.log("END", tool.root, summary.replace("\n", "; "))

    print(("" if args.apply else "DRY RUN - nothing was changed\n") + summary)
    print(f"log: {log_path}")
    if args.apply:
        if plan_path:
            finish_plan(tool, plan_path, status)
    elif status:
        print("the dry run did not finish")
    elif not tool.counts["would_delete"]:
        print("nothing to apply")
    else:
        next_steps(tool, plan_path, args)
    return status or (1 if tool.counts["failed"] else 0)


if __name__ == "__main__":
    sys.exit(main())
