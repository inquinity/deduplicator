# deduplicator

Removes the `name (1).ext` duplicates that a Mac bulk copy can leave next to
the originals, and puts the original file dates back.

Python 3.9 or later, standard library only.

## Use

Start with a dry run. It changes nothing.

```bash
python3 deduplicator.py /Volumes/MyShare
```

Read the log. Then, if the results are what you expect:

```bash
python3 deduplicator.py /Volumes/MyShare --apply
```

| Option | Meaning |
| --- | --- |
| `--apply` | Delete copies and restore dates. Without it, report only. |
| `--log FILE` | Log file. Default: `~/Library/Logs/deduplicator/`. |
| `--pause SECONDS` | Rest after each folder and batch. Default 0.5. |
| `--batch FILES` | Also rest after this many files. Default 100, 0 disables. |
| `--exclude NAME` | Folder name to skip. May be repeated. |
| `--no-progress` | Hide the progress line. |

Exit status: 0 success, 1 some files failed, 2 could not run, 130 interrupted.

## What gets deleted

A file is deleted only when all of these are true:

- its name ends in ` (1)` or ` (1) (1)` (and so on) before the extension
- the file without that suffix exists in the same folder
- both have the same size, SHA-256 and Mac resource fork
- if the copy has a `._` file, that matches the original's `._` file too;
  the two are kept or removed together

Everything else is kept and logged. Symbolic links, other mounted volumes and
NAS recycle and snapshot folders are not entered. Folders are never removed.

## Dates

Before a copy is deleted, the original's modification date is set to the
earlier of the two. If the date cannot be set, the copy is kept.

## Progress

The folders are scanned first, then verified and cleaned:

```text
[ 42%] folder 17 of 230 | file 812 of 1618 | 3.1 GB of 7.4 GB | ETA 12m05s | Photos/2019
```

`folder n of N` counts the folders that contain copies. The percentage and ETA
are based mostly on the bytes that must be read, so large files move it more.

## Limits

- **Deletion is permanent.** Network shares usually have no Trash. The log
  lists what was removed. Have a backup or snapshot if you can.
- Finder tags and other extended attributes are not compared, apart from the
  resource fork.
- A server-side symbolic link can look like a normal file over a network share.
  If `name.ext` on the NAS is a link to `name (1).ext`, deleting the copy
  destroys the data. Check for such links on the NAS before using `--apply`.
- Creation dates are not restored.
- A file you named `something (1)` yourself is deleted if it is identical to
  `something` next to it.

Reading both files of every pair is what takes the time on a network share. An
interrupted run can simply be started again.

## Tests

```bash
python3 -m unittest discover -s tests
```
