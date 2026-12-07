"""Read-only track audits for a media library.

Nothing in this module changes a media file. It asks ``mkvmerge`` to
describe each file, applies a set of checks to the tracks, and produces
results that can be written as a report.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
import csv
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess

from media_sanitizer.scanner import scan


@dataclass(frozen=True)
class Track:
    """One audio, video or subtitle track as described by ``mkvmerge``."""

    number: int
    kind: str
    codec: str
    default: bool = False
    forced: bool = False
    name: str | None = None
    language: str | None = None
    # mkvmerge's own track ID, used to select tracks when remuxing.
    id: int | None = field(default=None, compare=False)

    @property
    def is_english(self) -> bool:
        return language_is_english(self.language)

    @property
    def language_known(self) -> bool:
        return language_is_known(self.language)

    @property
    def is_commentary(self) -> bool:
        return bool(self.name) and "commentary" in self.name.casefold()


@dataclass(frozen=True)
class Issue:
    """A problem found in one file.

    ``fixable`` means the metadata-only repair tool could correct it for an
    MKV file. Informational issues are reported but never changed.
    """

    code: str
    message: str
    fixable: bool = False


@dataclass(frozen=True)
class AuditResult:
    path: Path
    issues: tuple[Issue, ...] = ()
    protected: bool = False

    @property
    def is_clean(self) -> bool:
        return not self.issues


def language_is_known(language: str | None) -> bool:
    return bool(language) and language.casefold() not in {"und", "zxx", "mis", "any"}


def language_is_english(language: str | None) -> bool:
    if not language:
        return False
    primary = language.casefold().replace("_", "-").split("-", 1)[0]
    return primary in {"en", "eng"}


def is_protected(path: Path) -> bool:
    """Return whether a file shares its data with another path.

    Library files that are hard links to a download are still being seeded,
    so editing them in place would also change the torrent's data.
    """
    try:
        return path.stat().st_nlink > 1
    except OSError:
        return False


class ProbeError(Exception):
    """``mkvmerge`` could not describe a file."""


class TrackProbe:
    """Describe the tracks of any container ``mkvmerge`` can read."""

    def __init__(
        self,
        executable: str = "mkvmerge",
        *,
        runner: Callable[..., object] = subprocess.run,
        timeout: float = 120,
    ) -> None:
        self.executable = executable
        self._runner = runner
        self.timeout = timeout

    def tracks(self, path: Path) -> tuple[Track, ...]:
        return self.describe(path)[0]

    def describe(self, path: Path) -> tuple[tuple[Track, ...], int | None]:
        """Return a file's tracks and its duration in nanoseconds, if known."""
        try:
            completed = self._runner(
                (self.executable, "-J", str(path)),
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ProbeError(str(error)) from error

        # Exit code 1 means warnings; the description is still valid.
        if completed.returncode not in (0, 1):
            raise ProbeError(_first_line(completed.stdout, completed.stderr))
        try:
            document = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise ProbeError("unreadable description from mkvmerge") from error

        container = document.get("container") or {}
        if not container.get("recognized", True) or not container.get(
            "supported", True
        ):
            errors = document.get("errors") or ["container not supported"]
            raise ProbeError(str(errors[0]))

        tracks = []
        for number, track in enumerate(document.get("tracks") or (), start=1):
            properties = track.get("properties") or {}
            tracks.append(
                Track(
                    number=number,
                    kind=str(track.get("type", "unknown")),
                    codec=str(track.get("codec", "unknown")),
                    default=bool(properties.get("default_track", False)),
                    forced=bool(properties.get("forced_track", False)),
                    name=properties.get("track_name") or None,
                    # Prefer the ISO 639-2 code: mkvmerge always writes it,
                    # while the IETF tag only appears in some files, so the
                    # same track reads the same before and after a remux.
                    language=(
                        properties.get("language")
                        or properties.get("language_ietf")
                        or None
                    ),
                    id=track.get("id") if isinstance(track.get("id"), int) else None,
                )
            )
        duration = (container.get("properties") or {}).get("duration")
        if not isinstance(duration, int) or isinstance(duration, bool):
            duration = None
        return tuple(tracks), duration


def _first_line(*texts: str | None) -> str:
    for text in texts:
        if not text:
            continue
        try:
            document = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            errors = document.get("errors") if isinstance(document, dict) else None
            if errors:
                return str(errors[0])
        stripped = text.strip()
        if stripped:
            return stripped.splitlines()[0]
    return "mkvmerge failed"


def check_tracks(tracks: Iterable[Track], *, mkv: bool = True) -> tuple[Issue, ...]:
    """Apply every track check and return the issues found."""
    tracks = tuple(tracks)
    audio = [track for track in tracks if track.kind == "audio"]
    subtitles = [track for track in tracks if track.kind == "subtitles"]
    issues: list[Issue] = []

    def add(code: str, message: str, fixable: bool = False) -> None:
        issues.append(Issue(code, message, fixable and mkv))

    if not any(track.kind == "video" for track in tracks):
        add("NO_VIDEO", "No video track.")

    if not audio:
        add("NO_AUDIO", "No audio track.")
    else:
        english = [track for track in audio if track.is_english]
        main_english = [t for t in english if not t.is_commentary]
        known = [track for track in audio if track.language_known]
        defaults = [track for track in audio if track.default]

        several = len(audio) > 1

        # A single audio track always plays, so its flags and language only
        # matter once there is a choice to make.
        if not known and several:
            add(
                "AUDIO_LANGUAGE_UNKNOWN",
                "Audio language is not set, so players can't tell it's English.",
                fixable=True,
            )
        elif known and not english:
            languages = ", ".join(sorted({str(t.language) for t in known}))
            add("NO_ENGLISH_AUDIO", f"No English audio (has: {languages}).")

        if not defaults and several:
            add("NO_DEFAULT_AUDIO", "No audio track is marked default.", fixable=True)
        elif len(defaults) > 1:
            numbers = ", ".join(str(t.number) for t in defaults)
            add(
                "MULTIPLE_DEFAULT_AUDIO",
                f"Several audio tracks are marked default (tracks {numbers}).",
                fixable=True,
            )

        first_default = defaults[0] if defaults else None
        if first_default is not None and first_default.is_commentary:
            add(
                "DEFAULT_AUDIO_IS_COMMENTARY",
                f"Default audio is a commentary track (track {first_default.number}).",
                fixable=True,
            )
        elif (
            first_default is not None
            and first_default.language_known
            and not first_default.is_english
            and main_english
        ):
            add(
                "DEFAULT_AUDIO_NOT_ENGLISH",
                f"Default audio is {first_default.language} but English audio "
                f"exists (track {main_english[0].number}).",
                fixable=True,
            )

        commentary = [track for track in audio if track.is_commentary]
        if commentary:
            numbers = ", ".join(str(t.number) for t in commentary)
            add("COMMENTARY_TRACK", f"Has commentary audio (tracks {numbers}).")

    if subtitles:
        default_subs = [track for track in subtitles if track.default]
        if len(default_subs) > 1:
            numbers = ", ".join(str(t.number) for t in default_subs)
            add(
                "MULTIPLE_DEFAULT_SUBTITLES",
                f"Several subtitle tracks are marked default (tracks {numbers}).",
                fixable=True,
            )
        default_audio = next((t for t in audio if t.default), None)
        if default_audio is None and len(audio) == 1:
            default_audio = audio[0]
        audio_is_english = default_audio is not None and default_audio.is_english
        always_on = [t for t in default_subs if not t.forced]
        if audio_is_english and always_on:
            add(
                "SUBTITLES_ON_BY_DEFAULT",
                "Full subtitles turn on by default even though the audio is "
                f"English (track {always_on[0].number}).",
                fixable=True,
            )
        if all(track.language_known for track in subtitles) and not any(
            track.is_english for track in subtitles
        ):
            add("NO_ENGLISH_SUBTITLES", "Has subtitles, but none in English.")
        elif any(not track.language_known for track in subtitles):
            add(
                "SUBTITLE_LANGUAGE_UNKNOWN",
                "A subtitle track has no language set.",
                fixable=True,
            )

    return tuple(issues)


def audit_file(path: Path, probe: TrackProbe) -> AuditResult:
    protected = is_protected(path)
    try:
        if path.stat().st_size == 0:
            return AuditResult(path, (Issue("EMPTY", "File is empty."),), protected)
    except OSError as error:
        return AuditResult(
            path, (Issue("UNREADABLE", f"Cannot read file: {error}"),), protected
        )
    try:
        tracks = probe.tracks(path)
    except ProbeError as error:
        return AuditResult(
            path, (Issue("UNREADABLE", f"Cannot read tracks: {error}"),), protected
        )
    issues = check_tracks(tracks, mkv=path.suffix.lower() == ".mkv")
    return AuditResult(path, issues, protected)


def audit_library(
    root: str | Path,
    *,
    probe: TrackProbe | None = None,
    exclude: Iterable[str | Path] = (),
) -> Iterator[AuditResult]:
    """Audit every supported file under ``root`` without changing anything."""
    probe = probe or TrackProbe()
    excluded = [Path(item).resolve() for item in exclude]
    for path in scan(root):
        resolved = path.resolve()
        if any(resolved.is_relative_to(item) for item in excluded):
            continue
        yield audit_file(path, probe)


REPORT_FIELDS = ("path", "format", "protected", "fixable", "codes", "details")


def write_report(results: Iterable[AuditResult], destination: Path) -> None:
    """Write one CSV row per file that has at least one issue."""
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(REPORT_FIELDS)
        for result in results:
            if result.is_clean:
                continue
            writer.writerow(
                (
                    str(result.path),
                    result.path.suffix.lower().lstrip("."),
                    "yes" if result.protected else "no",
                    "yes" if any(issue.fixable for issue in result.issues) else "no",
                    " ".join(issue.code for issue in result.issues),
                    " | ".join(issue.message for issue in result.issues),
                )
            )


@dataclass(frozen=True)
class AuditSummary:
    total: int
    clean: int
    with_issues: int
    fixable: int
    protected_with_issues: int
    by_code: dict[str, int]

    @classmethod
    def from_results(cls, results: Iterable[AuditResult]) -> "AuditSummary":
        total = clean = fixable = protected = 0
        codes: Counter[str] = Counter()
        for result in results:
            total += 1
            if result.is_clean:
                clean += 1
                continue
            codes.update({issue.code for issue in result.issues})
            if any(issue.fixable for issue in result.issues):
                if result.protected:
                    protected += 1
                else:
                    fixable += 1
        return cls(
            total=total,
            clean=clean,
            with_issues=total - clean,
            fixable=fixable,
            protected_with_issues=protected,
            by_code=dict(codes.most_common()),
        )

    def lines(self) -> list[str]:
        lines = [
            f"Total files: {self.total}",
            f"Clean files: {self.clean}",
            f"Files with issues: {self.with_issues}",
            f"  Fixable by repair: {self.fixable}",
            f"  Fixable but seeding (skipped): {self.protected_with_issues}",
        ]
        if self.by_code:
            lines.append("Issues by type (files):")
            lines.extend(f"  {code}: {count}" for code, count in self.by_code.items())
        return lines
