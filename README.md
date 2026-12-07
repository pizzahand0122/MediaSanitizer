# MediaSanitizer

MediaSanitizer is a command-line application that recursively scans a directory
and reports how many supported media files are clean or have issues. Scanning
and track inspection are read-only; repairs require explicit confirmation.

Repair mode follows a Detect → Preview → Confirm → Repair → Verify workflow.
Users select tracks by the number shown by the application; Matroska's internal
track identifiers remain an implementation detail. Repairs are limited to
default flags, names, and BCP 47 language tags. Track removal, media remuxing,
and re-encoding cannot be expressed by the repair model.

`MkvRepairExecutor` provides the guarded application layer for those plans. It
requires the caller to pass `confirmed=True`, verifies the target is a file,
and refuses to overwrite an existing sibling `.mediasanitizer.bak` file. It
copies the original to that backup before running the metadata-only command,
then validates the requested metadata with `mkvmerge`. After successful
validation the backup is removed by default; pass `--keep-backup` to retain it.
If execution or validation fails, the backup is atomically restored over the
target. Call `plan.preview()` before asking a user to confirm.

## Requirements

- Python 3.13 or newer
- MKVToolNix (`mkvmerge` and `mkvpropedit`) for MKV inspection and repair

## Installation

Clone the repository, change into its directory, and install the project in a
virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

For development, install an editable copy instead:

```bash
python -m pip install -e .
```

## Supported media formats

Files are recognized by extension. Extension matching is case-insensitive.

| Format | Extensions |
| --- | --- |
| Matroska Video | `.mkv` |
| MPEG-4 Video | `.mp4`, `.m4v` |
| Audio Video Interleave | `.avi` |
| QuickTime Video | `.mov` |

## CLI usage

After installation, pass one directory to `media-sanitizer`:

```bash
media-sanitizer <directory>
```

For example:

```bash
media-sanitizer ~/Videos
```

The directory and all of its subdirectories are scanned. A successful scan
prints a summary of matching files. Empty media files and files whose metadata
cannot be read from the filesystem are counted as files with issues:

```text
Total files: 12
Clean files: 12
Files with issues: 0
```

The CLI can also be run from the repository without installing the console
script:

```bash
python -m media_sanitizer.main <directory>
```

The command exits with status `0` after a successful scan, `1` when the supplied
path is not a directory, and `2` when it is given anything other than one
directory argument.

### Audit a library (read-only)

Check every video's tracks and write a CSV of files with problems:

```bash
media-sanitizer audit /data/media/Media --exclude /data/media/Media/Downloads \
  --report audit.csv
```

The audit reads MKV, MP4, M4V, AVI and MOV files with `mkvmerge -J` and never
changes them. It flags: no default audio or several defaults, a non-English
default when English audio exists, a commentary track set as default, missing
or unknown audio/subtitle languages, full (non-forced) subtitles that switch on
by default over English audio, several default subtitles, and empty or
unreadable files. Issues marked fixable can be corrected by the metadata-only
MKV repair. Files with more than one hard link are marked `protected`: they are
usually still seeding from a downloads folder, so repairs skip them.

### Clean MKV files (remove extra languages)

`clean` rewrites MKV files so they keep only English audio and subtitles (plus
tracks with no language set, which might be English) and play the right tracks
by default. Video and kept tracks are copied as they are, never re-encoded.

```bash
media-sanitizer clean /data/media/Media --exclude /data/media/Media/Downloads \
  --dry-run --report clean-plan.csv
media-sanitizer clean "/data/media/Media/Movies/Some Movie (2001)" --keep-backup
```

Rules:

- English audio plays by default; other audio languages are removed. Files with
  no English audio keep all their audio, so foreign films still play.
- Commentary tracks are kept but never the default (`--drop-commentary` removes
  them).
- Non-English subtitles are removed. Over English audio only forced English
  subtitles (signs, foreign dialogue) turn on; over other audio the English
  subtitles turn on.
- Hard-linked files (still seeding) and non-MKV files are skipped.

Each file is remuxed to a hidden temporary file in the same folder. It is checked
for the expected tracks, default flags and length before the original is
swapped out; on any failure the original is left untouched. `--keep-backup`
keeps the original as `<name>.mediasanitizer.bak`. Nothing happens until you
type the full word `yes`. `--limit N` cleans only the first N files.

### Inspect, preview, and repair

First list an MKV file's tracks. This is read-only:

```bash
media-sanitizer tracks movie.mkv
```

Then build a repair plan using the displayed track number. Preview it without
changing the file by adding `--dry-run`:

```bash
media-sanitizer repair movie.mkv 2 --default true \
  --name "Main Audio" --language en-US --dry-run
```

Omit `--dry-run` to apply the plan. Current and proposed metadata are printed
first, followed by a technical preview with the internal selector redacted.
Execution occurs only if the confirmation response is the full word `yes`
(case-insensitive). Any other response, including `y` or end-of-input, cancels
without invoking the repair executor. At least one of
`--default`, `--name`, or `--language` is required. The executor uses a sibling
`.mediasanitizer.bak` rollback copy and removes it after validation. Add
`--keep-backup` to retain that copy explicitly.

## Development

Run the test suite from the repository root:

```bash
python3 -m unittest discover -v
```
