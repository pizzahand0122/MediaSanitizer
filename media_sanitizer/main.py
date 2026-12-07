import csv
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from media_sanitizer.audit import (
    AuditSummary,
    ProbeError,
    TrackProbe,
    audit_library,
    is_protected,
    write_report,
)
from media_sanitizer.clean import (
    CleanExecutor,
    CleanPlan,
    CleanPolicy,
    plan_clean,
)
from media_sanitizer.models import ScanSummary
from media_sanitizer.repair import MkvRepairExecutor
from media_sanitizer.scanner import scan, scan_library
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
_CLEAN_USAGE = (
    "Usage: python -m media_sanitizer.main clean <directory-or-file.mkv> "
    "[--exclude <directory>]... [--dry-run] [--limit <n>] [--details] "
    "[--drop-commentary] [--keep-backup] [--report <file.csv>]"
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


def _parse_clean_arguments(arguments: Sequence[str]) -> dict[str, object]:
    options: dict[str, object] = {
        "target": None,
        "exclude": [],
        "dry_run": False,
        "limit": None,
        "details": False,
        "drop_commentary": False,
        "keep_backup": False,
        "report": None,
    }
    flags = {
        "--dry-run": "dry_run",
        "--details": "details",
        "--drop-commentary": "drop_commentary",
        "--keep-backup": "keep_backup",
    }
    position = 1
    while position < len(arguments):
        argument = arguments[position]
        if argument in flags:
            options[flags[argument]] = True
            position += 1
            continue
        if argument in {"--exclude", "--limit", "--report"}:
            if position + 1 >= len(arguments):
                raise ValueError(f"{argument} requires a value")
            value = arguments[position + 1]
            if argument == "--exclude":
                options["exclude"].append(value)
            elif argument == "--limit":
                try:
                    options["limit"] = int(value)
                except ValueError as error:
                    raise ValueError("--limit must be a positive number") from error
                if options["limit"] <= 0:
                    raise ValueError("--limit must be a positive number")
            else:
                options["report"] = Path(value)
            position += 2
            continue
        if argument.startswith("--") or options["target"] is not None:
            raise ValueError(_CLEAN_USAGE)
        options["target"] = Path(argument)
        position += 1
    if options["target"] is None:
        raise ValueError(_CLEAN_USAGE)
    return options


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _run_clean(
    arguments: Sequence[str],
    *,
    input_fn: Callable[[], str],
    probe: TrackProbe | None,
    executor: CleanExecutor | None,
) -> int:
    try:
        options = _parse_clean_arguments(arguments)
    except ValueError as error:
        print(error if str(error).startswith("Usage") else f"Error: {error}")
        return 2

    target: Path = options["target"]
    probe = probe or TrackProbe()
    if target.is_file():
        files = [target]
    elif target.is_dir():
        excluded = [Path(item).resolve() for item in options["exclude"]]
        files = [
            path
            for path in scan(target)
            if not any(path.resolve().is_relative_to(item) for item in excluded)
        ]
    else:
        print(f"Error: not a file or directory: {target}")
        return 1

    policy = CleanPolicy(keep_commentary=not options["drop_commentary"])
    plans: list[CleanPlan] = []
    rows: list[list[str]] = []
    skipped_format = skipped_seeding = unreadable = 0
    for count, path in enumerate(files, start=1):
        if count % 100 == 0:
            print(f"Checked {count} files...", file=sys.stderr, flush=True)
        if path.suffix.lower() != ".mkv":
            skipped_format += 1
            continue
        try:
            tracks = probe.tracks(path)
            plan = plan_clean(path, tracks, policy)
        except (ProbeError, ValueError, OSError) as error:
            unreadable += 1
            rows.append([str(path), "unreadable", "", "", str(error)])
            continue
        if not plan.has_changes:
            continue
        if is_protected(path):
            skipped_seeding += 1
            rows.append(
                [str(path), "skipped: seeding", plan.describe_removed(),
                 plan.describe_defaults(), ""]
            )
            continue
        if options["limit"] is not None and len(plans) >= options["limit"]:
            continue
        plans.append(plan)

    removed = sum(len(plan.remove) for plan in plans)
    if options["details"] or (options["limit"] and len(plans) <= 20):
        for plan in plans:
            for line in plan.preview_lines():
                print(line)
    print(f"MKV files to rewrite: {len(plans)}")
    print(f"Tracks to remove: {removed}")
    print(f"Skipped, still seeding: {skipped_seeding}")
    print(f"Skipped, not MKV: {skipped_format}")
    if unreadable:
        print(f"Skipped, unreadable: {unreadable}")

    def write_rows(extra: list[list[str]]) -> None:
        if options["report"] is None:
            return
        with options["report"].open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(("path", "outcome", "removed", "default changes", "notes"))
            writer.writerows(extra + rows)

    if options["dry_run"] or not plans:
        write_rows(
            [[str(p.path), "planned", p.describe_removed(), p.describe_defaults(), ""]
             for p in plans]
        )
        print("Dry run: no files were changed." if plans else "Nothing to change.")
        return 0

    print(
        f"Type 'yes' to rewrite {len(plans)} files (video is copied, not "
        "re-encoded): ",
        end="",
        flush=True,
    )
    try:
        response = input_fn()
    except EOFError:
        response = ""
    if not sys.stdin.isatty():
        print()
    if response.strip().casefold() != "yes":
        write_rows([])
        print("Cancelled. No files were changed.")
        return 0

    executor = executor or CleanExecutor(probe=probe)
    outcomes: list[list[str]] = []
    saved = failed = 0
    for number, plan in enumerate(plans, start=1):
        try:
            result = executor.execute(
                plan, confirmed=True, keep_backup=options["keep_backup"]
            )
        except Exception as error:
            failed += 1
            outcomes.append(
                [str(plan.path), "failed (original kept)", plan.describe_removed(),
                 plan.describe_defaults(), str(error)]
            )
            print(f"[{number}/{len(plans)}] FAILED {plan.path.name}: {error}")
            continue
        saved += result.old_size - result.new_size
        note = f"saved {_human_size(result.old_size - result.new_size)}"
        if result.backup_path:
            note += f"; backup {result.backup_path}"
        outcomes.append(
            [str(plan.path), "cleaned", plan.describe_removed(),
             plan.describe_defaults(), note]
        )
        print(f"[{number}/{len(plans)}] cleaned {plan.path.name} ({note})", flush=True)

    write_rows(outcomes)
    print(f"Cleaned: {len(plans) - failed}, failed: {failed}")
    print(f"Space saved: {_human_size(saved)}")
    return 1 if failed else 0


def main(
    argv: Sequence[str] | None = None,
    *,
    input_fn: Callable[[], str] = input,
    repair_executor: MkvRepairExecutor | None = None,
    repair_workflow: MkvRepairWorkflow | None = None,
    inspector: MkvInspector | None = None,
    probe: TrackProbe | None = None,
    clean_executor: CleanExecutor | None = None,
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

    if arguments and arguments[0] == "clean":
        return _run_clean(
            arguments, input_fn=input_fn, probe=probe, executor=clean_executor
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
