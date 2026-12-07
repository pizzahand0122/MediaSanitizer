import csv
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from media_sanitizer.audit import (
    AuditResult,
    AuditSummary,
    Issue,
    ProbeError,
    Track,
    TrackProbe,
    audit_file,
    audit_library,
    check_tracks,
    language_is_english,
    write_report,
)
from media_sanitizer.main import main


def video():
    return Track(1, "video", "HEVC", default=True)


def audio(number, language="eng", default=False, name=None):
    return Track(number, "audio", "AAC", default=default, name=name, language=language)


def subs(number, language="eng", default=False, forced=False):
    return Track(
        number, "subtitles", "SRT", default=default, forced=forced, language=language
    )


def codes(tracks, **kwargs):
    return [issue.code for issue in check_tracks(tracks, **kwargs)]


class FakeProbe:
    def __init__(self, tracks=None, error=None):
        self._tracks = tracks if tracks is not None else (video(), audio(2, default=True))
        self._error = error
        self.calls = []

    def tracks(self, path):
        self.calls.append(path)
        if self._error:
            raise ProbeError(self._error)
        return self._tracks


class LanguageTests(unittest.TestCase):
    def test_english_variants(self):
        for tag in ("en", "eng", "en-US", "EN_gb"):
            self.assertTrue(language_is_english(tag), tag)
        for tag in (None, "", "und", "jpn", "enm"):
            self.assertFalse(language_is_english(tag), tag)


class CheckTrackTests(unittest.TestCase):
    def test_clean_file(self):
        self.assertEqual(codes((video(), audio(2, default=True))), [])

    def test_forced_english_subtitle_default_is_fine(self):
        tracks = (video(), audio(2, default=True), subs(3, default=True, forced=True))
        self.assertEqual(codes(tracks), [])

    def test_no_audio_and_no_video(self):
        self.assertEqual(codes(()), ["NO_VIDEO", "NO_AUDIO"])

    def test_no_default_audio(self):
        self.assertEqual(codes((video(), audio(2), audio(3, "jpn"))), ["NO_DEFAULT_AUDIO"])

    def test_single_audio_track_needs_no_flag_or_language(self):
        self.assertEqual(codes((video(), audio(2, "und"))), [])
        self.assertEqual(codes((video(), audio(2, "any"))), [])

    def test_single_unflagged_english_audio_still_checks_subtitles(self):
        tracks = (video(), audio(2), subs(3, default=True))
        self.assertEqual(codes(tracks), ["SUBTITLES_ON_BY_DEFAULT"])

    def test_multiple_default_audio(self):
        tracks = (video(), audio(2, default=True), audio(3, "jpn", default=True))
        self.assertEqual(codes(tracks), ["MULTIPLE_DEFAULT_AUDIO"])

    def test_default_audio_not_english(self):
        tracks = (video(), audio(2, "jpn", default=True), audio(3))
        issues = check_tracks(tracks)
        self.assertEqual([i.code for i in issues], ["DEFAULT_AUDIO_NOT_ENGLISH"])
        self.assertIn("track 3", issues[0].message)
        self.assertTrue(issues[0].fixable)

    def test_english_only_in_commentary_does_not_count_as_main_audio(self):
        tracks = (
            video(),
            audio(2, "jpn", default=True),
            audio(3, name="Director's Commentary"),
        )
        self.assertEqual(codes(tracks), ["COMMENTARY_TRACK"])

    def test_default_audio_is_commentary(self):
        tracks = (video(), audio(2, default=True, name="Commentary"), audio(3))
        self.assertEqual(
            codes(tracks), ["DEFAULT_AUDIO_IS_COMMENTARY", "COMMENTARY_TRACK"]
        )

    def test_foreign_film_without_english_audio(self):
        tracks = (video(), audio(2, "jpn", default=True), subs(3))
        self.assertEqual(codes(tracks), ["NO_ENGLISH_AUDIO"])

    def test_unknown_audio_language(self):
        tracks = (video(), audio(2, "und", default=True), audio(3, "und"))
        self.assertEqual(codes(tracks), ["AUDIO_LANGUAGE_UNKNOWN"])

    def test_full_subtitles_on_by_default_with_english_audio(self):
        tracks = (video(), audio(2, default=True), subs(3, default=True))
        self.assertEqual(codes(tracks), ["SUBTITLES_ON_BY_DEFAULT"])

    def test_multiple_default_subtitles(self):
        tracks = (
            video(),
            audio(2, "jpn", default=True),
            subs(3, default=True),
            subs(4, "spa", default=True),
        )
        self.assertEqual(codes(tracks), ["NO_ENGLISH_AUDIO", "MULTIPLE_DEFAULT_SUBTITLES"])

    def test_no_english_subtitles(self):
        tracks = (video(), audio(2, default=True), subs(3, "spa"))
        self.assertEqual(codes(tracks), ["NO_ENGLISH_SUBTITLES"])

    def test_unknown_subtitle_language(self):
        tracks = (video(), audio(2, default=True), subs(3, "und"))
        self.assertEqual(codes(tracks), ["SUBTITLE_LANGUAGE_UNKNOWN"])

    def test_non_mkv_issues_are_never_fixable(self):
        issues = check_tracks((video(), audio(2), audio(3)), mkv=False)
        self.assertEqual([i.code for i in issues], ["NO_DEFAULT_AUDIO"])
        self.assertFalse(issues[0].fixable)


class ProbeTests(unittest.TestCase):
    def run_probe(self, stdout, returncode=0, stderr=""):
        def runner(command, **kwargs):
            self.command = command
            return subprocess.CompletedProcess(command, returncode, stdout, stderr)

        return TrackProbe(runner=runner).tracks(Path("movie.mp4"))

    def test_parses_tracks_read_only(self):
        document = {
            "container": {"recognized": True, "supported": True},
            "tracks": [
                {"type": "video", "codec": "AVC", "properties": {"default_track": True}},
                {
                    "type": "audio",
                    "codec": "AAC",
                    "properties": {
                        "language": "eng",
                        "language_ietf": "en",
                        "track_name": "Stereo",
                        "default_track": True,
                    },
                },
                {
                    "type": "subtitles",
                    "codec": "SRT",
                    "properties": {"language": "eng", "forced_track": True},
                },
            ],
        }
        tracks = self.run_probe(json.dumps(document))
        self.assertEqual(self.command, ("mkvmerge", "-J", "movie.mp4"))
        self.assertEqual(
            tracks,
            (
                Track(1, "video", "AVC", default=True),
                Track(2, "audio", "AAC", True, False, "Stereo", "eng"),
                Track(3, "subtitles", "SRT", False, True, None, "eng"),
            ),
        )

    def test_warnings_exit_code_still_parses(self):
        self.assertEqual(self.run_probe('{"tracks": []}', returncode=1), ())

    def test_failure_raises(self):
        with self.assertRaises(ProbeError):
            self.run_probe('{"errors": ["broken file"]}', returncode=2)

    def test_unrecognized_container_raises(self):
        document = {"container": {"recognized": False}, "errors": ["unknown type"]}
        with self.assertRaisesRegex(ProbeError, "unknown type"):
            self.run_probe(json.dumps(document))


class AuditFileTests(unittest.TestCase):
    def test_empty_unreadable_and_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            empty = root / "empty.mkv"
            empty.touch()
            broken = root / "broken.mkv"
            broken.write_bytes(b"x")
            seeding = root / "seeding.mkv"
            seeding.write_bytes(b"x")
            os.link(seeding, root / "download.mkv")

            self.assertEqual(audit_file(empty, FakeProbe()).issues[0].code, "EMPTY")
            result = audit_file(broken, FakeProbe(error="bad"))
            self.assertEqual(result.issues[0].code, "UNREADABLE")
            self.assertTrue(audit_file(seeding, FakeProbe()).protected)
            self.assertFalse(audit_file(broken, FakeProbe()).protected)

    def test_library_respects_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Movies").mkdir()
            (root / "Downloads").mkdir()
            (root / "Movies" / "a.mkv").write_bytes(b"x")
            (root / "Downloads" / "b.mkv").write_bytes(b"x")
            probe = FakeProbe()
            results = list(audit_library(root, probe=probe, exclude=[root / "Downloads"]))
            self.assertEqual([r.path.name for r in results], ["a.mkv"])


class ReportTests(unittest.TestCase):
    def results(self):
        return [
            AuditResult(Path("/m/clean.mkv")),
            AuditResult(Path("/m/a.mkv"), (Issue("NO_DEFAULT_AUDIO", "x", True),)),
            AuditResult(
                Path("/m/b.mkv"), (Issue("NO_DEFAULT_AUDIO", "y", True),), protected=True
            ),
            AuditResult(Path("/m/c.avi"), (Issue("NO_ENGLISH_AUDIO", "z"),)),
        ]

    def test_summary(self):
        summary = AuditSummary.from_results(self.results())
        self.assertEqual(
            (summary.total, summary.clean, summary.with_issues),
            (4, 1, 3),
        )
        self.assertEqual(summary.fixable, 1)
        self.assertEqual(summary.protected_with_issues, 1)
        self.assertEqual(summary.by_code, {"NO_DEFAULT_AUDIO": 2, "NO_ENGLISH_AUDIO": 1})

    def test_report_lists_only_files_with_issues(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.csv"
            write_report(self.results(), report)
            with report.open(newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual([row["path"] for row in rows], ["/m/a.mkv", "/m/b.mkv", "/m/c.avi"])
        self.assertEqual(rows[1]["protected"], "yes")
        self.assertEqual(rows[2]["fixable"], "no")
        self.assertEqual(rows[2]["format"], "avi")


class AuditCommandTests(unittest.TestCase):
    def test_audit_command_writes_report_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / "movie.mkv"
            movie.write_bytes(b"media")
            before = movie.stat().st_mtime_ns
            report = root / "out.csv"
            output = StringIO()
            probe = FakeProbe(tracks=(video(), audio(2), audio(3)))
            with redirect_stdout(output), redirect_stderr(StringIO()):
                exit_code = main(["audit", directory, "--report", str(report)], probe=probe)
            self.assertEqual(exit_code, 0)
            self.assertIn("Files with issues: 1", output.getvalue())
            self.assertIn("NO_DEFAULT_AUDIO: 1", output.getvalue())
            self.assertIn("no files were changed", output.getvalue())
            self.assertTrue(report.exists())
            self.assertEqual(movie.read_bytes(), b"media")
            self.assertEqual(movie.stat().st_mtime_ns, before)

    def test_audit_usage_errors(self):
        for arguments in (["audit"], ["audit", "--report"], ["audit", "a", "b"]):
            with redirect_stdout(StringIO()):
                self.assertEqual(main(arguments), 2, arguments)

    def test_audit_missing_directory(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["audit", "/does/not/exist"]), 1)


if __name__ == "__main__":
    unittest.main()
