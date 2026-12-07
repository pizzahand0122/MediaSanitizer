import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from media_sanitizer.audit import (
    AuditSummary,
    TrackProbe,
    audit_library,
    write_report,
)
from media_sanitizer.models import ScanSummary
from media_sanitizer.repair import MkvRepairExecutor
from media_sanitizer.scanner import scan_library
from media_sanitizer.workflow import (
    MkvRepairWorkflow,
    MkvInspector,
    MkvTrack,
    RepairRequest,
)


_SCAN_USAGE = "Usage: python -m media_sanitizer.main <directory>"
_TRACKS_USAGE = "Usage: python -m media_sanitizer.main tracks <file.mkv>"
_AUDIT_USAGE = (
    "Usage: python -m media_sanitizer.main audit <directory> "
    "[--report <file.csv>] [--exclude <directory>]..."
)
_REPAIR_USAGE = (
    "Usage: python -m media_sanitizer.main repair <file.mkv> <track-number> "
    "[--default true|false] [--name <name>] [--language <tag>] [--dry-run] "
    "[--keep-backup]"
)


def _parse_repair_arguments(
    arguments: Sequence[str],
) -> tuple[RepairRequest, bool, bool]:
    if len(arguments) < 3:
        raise ValueError(_REPAIR_USAGE)

    path = Path(arguments[1])
    try:
        track_number = int(arguments[2])
    except ValueError as error:
        raise ValueError("track number must be a positive integer") from error
    if track_number <= 0:
        raise ValueError("track number must be a positive integer")

    values: dict[str, object] = {
        "path": path,
        "track_number": track_number,
    }
    dry_run = False
    keep_backup = False
    position = 3
    while position < len(arguments):
        option = arguments[position]
        if option == "--dry-run":
            if dry_run:
                raise ValueError("--dry-run may only be specified once")
            dry_run = True
            position += 1
            continue
        if option == "--keep-backup":
            if keep_backup:
                raise ValueError("--keep-backup may only be specified once")
            keep_backup = True
            position += 1
            continue
        if option not in {"--default", "--name", "--language"}:
            raise ValueError(f"unknown repair option: {option}")
        key = option[2:]
        if key in values:
            raise ValueError(f"{option} may only be specified once")
        if position + 1 >= len(arguments):
            raise ValueError(f"{option} requires a value")
        value: object = arguments[position + 1]
        if option == "--default":
            normalized = str(value).casefold()
            if normalized not in {"true", "false"}:
                raise ValueError("--default must be true or false")
            value = normalized == "true"
        values[key] = value
        position += 2

    request = RepairRequest(**values)
    if (
        request.default is None
        and request.name is None
        and request.language is None
    ):
        raise ValueError("repair must modify at least one property")
    return request, dry_run, keep_backup


class _InjectedExecutorInspector:
    """Compatibility adapter for callers that inject only an executor."""

    def __init__(self, track_number: int) -> None:
        self.track_number = track_number

    def inspect(self, path: Path) -> tuple[MkvTrack, ...]:
        return (
            MkvTrack(
                self.track_number,
                self.track_number,
                "selected",
                "unknown codec",
                False,
            ),
        )


def _run_repair(
    arguments: Sequence[str],
    *,
    input_fn: Callable[[], str],
    workflow: MkvRepairWorkflow | None,
    executor: MkvRepairExecutor | None,
) -> int:
    try:
        request, dry_run, keep_backup = _parse_repair_arguments(arguments)
        if workflow is None:
            workflow = MkvRepairWorkflow(
                inspector=(
                    _InjectedExecutorInspector(request.track_number)
                    if executor is not None
                    else None
                ),
                executor=executor,
            )
        prepared = workflow.prepare(request)
    except (TypeError, ValueError) as error:
        print(f"Error: {error}")
        return 2
    except (FileNotFoundError, OSError) as error:
        print(f"Error: cannot inspect repair target: {error}")
        return 1
    except Exception as error:
        print(f"Error: metadata detection failed: {error}")
        return 1

    print(prepared.preview)
    if dry_run:
        print("Dry run: no changes made.")
        return 0

    print("Type 'yes' to apply this repair: ", end="", flush=True)
    try:
        response = input_fn()
    except EOFError:
        response = ""
    if response.strip().casefold() != "yes":
        print("Repair cancelled.")
        return 0

    try:
        result = workflow.apply(
            prepared, confirmed=True, keep_backup=keep_backup
        )
    except subprocess.CalledProcessError:
        print("Error: repair tool failed; the original file was restored.")
        return 1
    except Exception as error:
        print(f"Error: repair failed: {error}")
        return 1

    if result.backup_path is None:
        print("Repair applied and validated.")
    else:
        print(f"Repair applied. Backup retained at: {result.backup_path}")
    return 0


def _run_audit(arguments: Sequence[str], *, probe: TrackProbe | None) -> int:
    directory: Path | None = None
    report: Path | None = None
    exclude: list[str] = []
    position = 1
    while position < len(arguments):
        argument = arguments[position]
        if argument in {"--report", "--exclude"}:
            if position + 1 >= len(arguments):
                print(_AUDIT_USAGE)
                return 2
            value = arguments[position + 1]
            if argument == "--report":
                if report is not None:
                    print("Error: --report may only be specified once")
                    return 2
                report = Path(value)
            else:
                exclude.append(value)
            position += 2
            continue
        if argument.startswith("--") or directory is not None:
            print(_AUDIT_USAGE)
            return 2
        directory = Path(argument)
        position += 1

    if directory is None:
        print(_AUDIT_USAGE)
        return 2
    if not directory.is_dir():
        print(f"Error: not a directory: {directory}")
        return 1

    results = []
    for count, result in enumerate(
        audit_library(directory, probe=probe, exclude=exclude), start=1
    ):
        results.append(result)
        if count % 100 == 0:
            print(f"Checked {count} files...", file=sys.stderr, flush=True)

    if report is not None:
        write_report(results, report)
    for line in AuditSummary.from_results(results).lines():
        print(line)
    if report is not None:
        print(f"Report written to: {report}")
    print("Audit is read-only: no files were changed.")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    input_fn: Callable[[], str] = input,
    repair_executor: MkvRepairExecutor | None = None,
    repair_workflow: MkvRepairWorkflow | None = None,
    inspector: MkvInspector | None = None,
    probe: TrackProbe | None = None,
) -> int:
    """Scan a directory or preview and confirm a metadata-only MKV repair."""
    arguments = sys.argv[1:] if argv is None else argv

    if arguments and arguments[0] == "repair":
        return _run_repair(
            arguments,
            input_fn=input_fn,
            workflow=repair_workflow,
            executor=repair_executor,
        )

    if arguments and arguments[0] == "audit":
        return _run_audit(arguments, probe=probe)

    if arguments and arguments[0] == "tracks":
        if len(arguments) != 2:
            print(_TRACKS_USAGE)
            return 2
        try:
            tracks = (inspector or MkvInspector()).inspect(arguments[1])
        except Exception as error:
            print(f"Error: metadata detection failed: {error}")
            return 1
        if not tracks:
            print("No tracks found.")
            return 0
        print(f"Tracks in {arguments[1]}:")
        for track in tracks:
            default = " [default]" if track.default else ""
            print(f"  {track.label}{default}")
        return 0

    if len(arguments) != 1:
        print(_SCAN_USAGE)
        return 2

    directory = Path(arguments[0])
    if not directory.is_dir():
        print(f"Error: not a directory: {directory}")
        return 1

    summary = ScanSummary.from_results(scan_library(directory))

    print(f"Total files: {summary.total_files}")
    print(f"Clean files: {summary.clean_files}")
    print(f"Files with issues: {summary.files_with_issues}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
