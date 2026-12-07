"""Rewrite MKV files keeping only the tracks worth keeping.

``plan_clean`` decides, from a file's tracks, which audio and subtitle tracks
to keep and which should play by default. ``CleanExecutor`` applies a plan by
remuxing with ``mkvmerge`` into a temporary file next to the original,
verifying the result, and only then swapping it in. Video is never
re-encoded; tracks are copied as they are.

The default policy keeps English audio and subtitles, plus any track whose
language is not set (it might be English). Files with no English audio keep
all their audio so foreign-language films still play.
"""

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from media_sanitizer.audit import ProbeError, Track, TrackProbe, is_protected


TEMP_SUFFIX = ".mediasanitizer-tmp.mkv"
BACKUP_SUFFIX = ".mediasanitizer.bak"


@dataclass(frozen=True)
class CleanPolicy:
    keep_commentary: bool = True


@dataclass(frozen=True)
class CleanPlan:
    path: Path
    tracks: tuple[Track, ...]
    keep: tuple[Track, ...]
    remove: tuple[Track, ...]
    # Desired default flag for every kept audio and subtitle track, by ID.
    defaults: tuple[tuple[int, bool], ...]

    @property
    def default_changes(self) -> tuple[tuple[Track, bool], ...]:
        by_id = {track.id: track for track in self.keep}
        return tuple(
            (by_id[track_id], wanted)
            for track_id, wanted in self.defaults
            if by_id[track_id].default != wanted
        )

    @property
    def has_changes(self) -> bool:
        return bool(self.remove or self.default_changes)

    def command(self, executable: str, output: Path) -> tuple[str, ...]:
        command: list[str] = [executable, "--quiet", "-o", str(output)]
        for kind, keep_flag, none_flag in (
            ("audio", "--audio-tracks", "--no-audio"),
            ("subtitles", "--subtitle-tracks", "--no-subtitles"),
        ):
            if not any(track.kind == kind for track in self.remove):
                continue
            kept = [str(track.id) for track in self.keep if track.kind == kind]
            command.extend((keep_flag, ",".join(kept)) if kept else (none_flag,))
        for track_id, wanted in self.defaults:
            command.extend(("--default-track-flag", f"{track_id}:{int(wanted)}"))
        command.append(str(self.path))
        return tuple(command)

    def describe_removed(self) -> str:
        parts = []
        for kind in ("audio", "subtitles"):
            languages = [
                track.language or "und" for track in self.remove if track.kind == kind
            ]
            if languages:
                parts.append(f"{kind}: {', '.join(languages)}")
        return "; ".join(parts)

    def describe_defaults(self) -> str:
        return "; ".join(
            f"{track.kind} {track.number} ({track.language or 'und'}) "
            f"{'on' if wanted else 'off'}"
            for track, wanted in self.default_changes
        )

    def preview_lines(self) -> list[str]:
        lines = [str(self.path)]
        wanted = dict(self.defaults)
        for track in self.tracks:
            if track.kind not in {"audio", "subtitles"}:
                continue
            action = "remove" if track in self.remove else "keep  "
            details = [track.language or "und"]
            if track.name:
                details.append(f'"{track.name}"')
            if track.forced:
                details.append("forced")
            line = f"  {action} {track.kind} {track.number} ({', '.join(details)})"
            if track.id in wanted and wanted[track.id] != track.default:
                line += f"  default {'off -> on' if wanted[track.id] else 'on -> off'}"
            elif track.id in wanted and wanted[track.id]:
                line += "  [default]"
            lines.append(line)
        return lines


def _keep_language(track: Track) -> bool:
    return track.is_english or not track.language_known


def plan_clean(
    path: Path, tracks: tuple[Track, ...], policy: CleanPolicy = CleanPolicy()
) -> CleanPlan:
    if any(track.id is None for track in tracks):
        raise ValueError("mkvmerge did not report track IDs")

    audio = [track for track in tracks if track.kind == "audio"]
    subtitles = [track for track in tracks if track.kind == "subtitles"]
    english_main = [t for t in audio if t.is_english and not t.is_commentary]

    if english_main:
        kept_audio = [
            track
            for track in audio
            if _keep_language(track)
            and (policy.keep_commentary or not track.is_commentary)
        ]
    else:
        kept_audio = list(audio)
    kept_subtitles = [track for track in subtitles if _keep_language(track)]

    kept_ids = {track.id for track in kept_audio + kept_subtitles}
    remove = tuple(
        track for track in audio + subtitles if track.id not in kept_ids
    )
    keep = tuple(track for track in tracks if track not in remove)

    # Pick the audio that should play first.
    candidates = english_main or [t for t in kept_audio if not t.is_commentary]
    candidates = candidates or kept_audio
    main_audio = next((t for t in candidates if t.default), None) or (
        candidates[0] if candidates else None
    )

    # English audio: only forced subtitles (signs, foreign dialogue) play.
    # Other audio: English subtitles play so the film is understandable.
    english_subs = [t for t in kept_subtitles if t.is_english]
    if main_audio is not None and main_audio.is_english:
        forced = [t for t in english_subs if t.forced]
        main_subtitle = forced[0] if forced else None
    elif main_audio is not None and main_audio.language_known:
        full = [t for t in english_subs if not t.forced]
        main_subtitle = (full or english_subs or [None])[0]
    else:
        # Unknown audio language: keep whatever subtitle default exists.
        main_subtitle = next((t for t in kept_subtitles if t.default), None)

    defaults = tuple(
        (track.id, track is main_audio or track is main_subtitle)
        for track in keep
        if track.kind in {"audio", "subtitles"}
    )
    return CleanPlan(path, tuple(tracks), keep, remove, defaults)


class CleanError(Exception):
    """A clean could not be applied; the original file is unchanged."""


class ProtectedFileError(CleanError):
    """The file shares data with another path (usually a seeding torrent)."""


@dataclass(frozen=True)
class CleanResult:
    path: Path
    old_size: int
    new_size: int
    backup_path: Path | None = None


class CleanExecutor:
    def __init__(
        self,
        executable: str = "mkvmerge",
        *,
        probe: TrackProbe | None = None,
        runner: Callable[..., object] = subprocess.run,
        timeout: float = 3600,
    ) -> None:
        self.executable = executable
        self.probe = probe or TrackProbe(executable)
        self._runner = runner
        self.timeout = timeout

    def execute(
        self, plan: CleanPlan, *, confirmed: bool = False, keep_backup: bool = False
    ) -> CleanResult:
        if not confirmed:
            raise PermissionError("cleaning requires explicit confirmation")
        path = plan.path
        if path.suffix.lower() != ".mkv" or not path.is_file():
            raise CleanError(f"not an MKV file: {path}")
        if is_protected(path):
            raise ProtectedFileError(f"file is hard-linked (seeding?): {path}")

        temp = path.with_name(f".{path.name}{TEMP_SUFFIX}")
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        for existing in (temp, backup):
            if existing.exists():
                raise CleanError(f"leftover file in the way: {existing}")

        original = path.stat()
        if shutil.disk_usage(path.parent).free < original.st_size * 1.1 + 2**30:
            raise CleanError("not enough free space to rewrite the file")

        try:
            _, original_duration = self.probe.describe(path)
            completed = self._runner(
                plan.command(self.executable, temp),
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if completed.returncode not in (0, 1):
                raise CleanError(
                    "mkvmerge failed: "
                    + ((completed.stdout or completed.stderr or "").strip()[:300])
                )
            self._verify(plan, temp, original_duration)
            os.chown(temp, original.st_uid, original.st_gid)
            os.chmod(temp, original.st_mode & 0o7777)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

        new_size = temp.stat().st_size
        os.rename(path, backup)
        try:
            os.rename(temp, path)
        except BaseException:
            os.rename(backup, path)
            temp.unlink(missing_ok=True)
            raise
        if keep_backup:
            return CleanResult(path, original.st_size, new_size, backup)
        backup.unlink()
        return CleanResult(path, original.st_size, new_size)

    def _verify(
        self, plan: CleanPlan, output: Path, original_duration: int | None
    ) -> None:
        if not output.is_file() or output.stat().st_size == 0:
            raise CleanError("mkvmerge produced no output")
        try:
            tracks, duration = self.probe.describe(output)
        except ProbeError as error:
            raise CleanError(f"rewritten file is unreadable: {error}") from error

        def shape(items):
            return [(t.kind, t.codec, t.language) for t in items]

        if shape(tracks) != shape(plan.keep):
            raise CleanError("rewritten file does not have the expected tracks")
        wanted = [w for _, w in plan.defaults]
        got = [t.default for t in tracks if t.kind in {"audio", "subtitles"}]
        if got != wanted:
            raise CleanError("rewritten file has unexpected default tracks")
        if original_duration and duration:
            tolerance = max(2_000_000_000, original_duration // 200)
            if abs(duration - original_duration) > tolerance:
                raise CleanError("rewritten file's length does not match")
