"""Application workflow for safe, user-facing Matroska repairs."""

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import shlex
import subprocess

from media_sanitizer.repair import (
    MkvRepairExecutor,
    MkvRepairPlan,
    RepairResult,
    TrackMetadataChange,
)


@dataclass(frozen=True)
class MkvTrack:
    """User-facing track metadata plus its private editing identifier."""

    number: int
    _uid: int = field(repr=False)
    kind: str
    codec: str
    default: bool
    name: str | None = None
    language: str | None = None

    @property
    def label(self) -> str:
        details = [self.kind, self.codec]
        if self.language:
            details.append(self.language)
        if self.name:
            details.append(self.name)
        return f"Track {self.number} ({', '.join(details)})"


class MkvInspector:
    """Read Matroska track metadata without changing the media file."""

    def __init__(
        self,
        executable: str = "mkvmerge",
        *,
        runner: Callable[..., object] = subprocess.run,
    ) -> None:
        self.executable = executable
        self._runner = runner

    def inspect(self, path: str | Path) -> tuple[MkvTrack, ...]:
        target = Path(path)
        if target.suffix.lower() != ".mkv":
            raise ValueError("repair is limited to MKV files")
        if not target.is_file():
            raise FileNotFoundError(f"repair target is not a file: {target}")

        completed = self._runner(
            (
                self.executable,
                "--identify",
                "--identification-format",
                "json",
                str(target),
            ),
            check=True,
            capture_output=True,
            text=True,
        )
        document = json.loads(completed.stdout)
        tracks = []
        for number, track in enumerate(document.get("tracks", ()), start=1):
            properties = track.get("properties", {})
            uid = properties.get("uid")
            if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
                raise ValueError(f"track {number} has no valid editing identifier")
            tracks.append(
                MkvTrack(
                    number=number,
                    _uid=uid,
                    kind=str(track.get("type", "unknown")),
                    codec=str(track.get("codec", "unknown")),
                    default=bool(properties.get("default_track", False)),
                    name=properties.get("track_name"),
                    language=(
                        properties.get("language_ietf")
                        or properties.get("language")
                    ),
                )
            )
        return tuple(tracks)


@dataclass(frozen=True)
class RepairRequest:
    """A repair expressed entirely in user-facing terms."""

    path: Path
    track_number: int
    default: bool | None = None
    name: str | None = None
    language: str | None = None


@dataclass(frozen=True)
class PreparedRepair:
    """Detected metadata, safe internal plan, and user-facing preview."""

    track: MkvTrack
    plan: MkvRepairPlan
    preview: str


class MkvRepairWorkflow:
    """Coordinate Detect -> Preview -> Confirm -> Repair -> Verify."""

    def __init__(
        self,
        *,
        inspector: MkvInspector | None = None,
        executor: MkvRepairExecutor | None = None,
    ) -> None:
        self.inspector = inspector or MkvInspector()
        self.executor = executor or MkvRepairExecutor()

    def prepare(self, request: RepairRequest) -> PreparedRepair:
        tracks = self.inspector.inspect(request.path)
        try:
            track = next(
                track for track in tracks if track.number == request.track_number
            )
        except StopIteration as error:
            available = f"1-{len(tracks)}" if tracks else "none"
            raise ValueError(
                f"track number {request.track_number} was not found "
                f"(available: {available})"
            ) from error

        change = TrackMetadataChange(
            track._uid,
            default=request.default,
            name=request.name,
            language=request.language,
        )
        plan = MkvRepairPlan(Path(request.path), (change,))
        lines = ["Repair plan (metadata only):", f"  {track.label}"]
        comparisons = (
            ("Default", track.default, request.default),
            ("Name", track.name or "(none)", request.name),
            ("Language", track.language or "(none)", request.language),
        )
        for label, current, requested in comparisons:
            if requested is not None:
                display = requested if requested != "" else "(none)"
                lines.append(f"  {label}: {current} -> {display}")
        redacted_command = tuple(
            "track:<selected>" if argument.startswith("track:=") else argument
            for argument in plan.command(self.executor.executable)
        )
        lines.extend(("Technical preview:", f"  {shlex.join(redacted_command)}"))
        return PreparedRepair(track, plan, "\n".join(lines))

    def apply(
        self,
        prepared: PreparedRepair,
        *,
        confirmed: bool = False,
        keep_backup: bool = False,
    ) -> RepairResult:
        """Apply and verify a prepared repair through the guarded executor."""
        return self.executor.execute(
            prepared.plan, confirmed=confirmed, keep_backup=keep_backup
        )
