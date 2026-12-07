import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from media_sanitizer.audit import Track
from media_sanitizer.clean import (
    BACKUP_SUFFIX,
    CleanError,
    CleanExecutor,
    CleanPolicy,
    ProtectedFileError,
    plan_clean,
)
from media_sanitizer.main import main


def t(number, kind, language="eng", default=False, forced=False, name=None, codec=None):
    return Track(
        number,
        kind,
        codec or {"video": "HEVC", "audio": "AAC", "subtitles": "SRT"}[kind],
        default=default,
        forced=forced,
        name=name,
        language=language,
        id=number - 1,
    )


V = t(1, "video", default=True)
PATH = Path("/library/movie.mkv")


def summary(plan):
    removed = [(x.kind, x.language) for x in plan.remove]
    defaults = {x.number: w for x in plan.keep for i, w in plan.defaults if i == x.id}
    return removed, defaults


class PlanTests(unittest.TestCase):
    def test_clean_file_needs_nothing(self):
        plan = plan_clean(PATH, (V, t(2, "audio", default=True), t(3, "subtitles")))
        self.assertFalse(plan.has_changes)

    def test_drops_foreign_audio_and_subtitles_and_fixes_default(self):
        tracks = (
            V,
            t(2, "audio", "rus", default=True),
            t(3, "audio", "eng"),
            t(4, "subtitles", "rus", default=True),
            t(5, "subtitles", "eng"),
            t(6, "subtitles", "eng", forced=True),
        )
        plan = plan_clean(PATH, tracks)
        removed, defaults = summary(plan)
        self.assertEqual(removed, [("audio", "rus"), ("subtitles", "rus")])
        self.assertEqual(defaults, {3: True, 5: False, 6: True})
        self.assertEqual(
            plan.command("mkvmerge", Path("/tmp/out.mkv")),
            (
                "mkvmerge", "--quiet", "-o", "/tmp/out.mkv",
                "--audio-tracks", "2",
                "--subtitle-tracks", "4,5",
                "--default-track-flag", "2:1",
                "--default-track-flag", "4:0",
                "--default-track-flag", "5:1",
                str(PATH),
            ),
        )

    def test_turns_off_full_subtitles_over_english_audio(self):
        tracks = (V, t(2, "audio", default=True), t(3, "subtitles", default=True))
        plan = plan_clean(PATH, tracks)
        self.assertEqual(plan.remove, ())
        self.assertEqual(summary(plan)[1], {2: True, 3: False})
        self.assertNotIn("--subtitle-tracks", plan.command("m", Path("o")))

    def test_removes_all_subtitles_when_none_are_english(self):
        tracks = (V, t(2, "audio", default=True), t(3, "subtitles", "spa"))
        command = plan_clean(PATH, tracks).command("m", Path("o"))
        self.assertIn("--no-subtitles", command)

    def test_foreign_film_keeps_its_audio_and_shows_english_subtitles(self):
        tracks = (
            V,
            t(2, "audio", "jpn", default=True),
            t(3, "audio", "fre"),
            t(4, "subtitles", "eng", forced=True),
            t(5, "subtitles", "eng"),
            t(6, "subtitles", "fre"),
        )
        plan = plan_clean(PATH, tracks)
        removed, defaults = summary(plan)
        self.assertEqual(removed, [("subtitles", "fre")])
        self.assertEqual(defaults, {2: True, 3: False, 4: False, 5: True})

    def test_keeps_unknown_language_tracks(self):
        tracks = (V, t(2, "audio", default=True), t(3, "audio", "und"), t(4, "subtitles", None))
        self.assertEqual(plan_clean(PATH, tracks).remove, ())

    def test_commentary_kept_by_default_and_never_the_default(self):
        tracks = (
            V,
            t(2, "audio", default=True, name="Commentary"),
            t(3, "audio"),
        )
        plan = plan_clean(PATH, tracks)
        self.assertEqual(plan.remove, ())
        self.assertEqual(summary(plan)[1], {2: False, 3: True})
        dropped = plan_clean(PATH, tracks, CleanPolicy(keep_commentary=False))
        self.assertEqual([x.number for x in dropped.remove], [2])

    def test_several_english_defaults_keep_the_first(self):
        tracks = (V, t(2, "audio", default=True), t(3, "audio", default=True))
        self.assertEqual(summary(plan_clean(PATH, tracks))[1], {2: True, 3: False})

    def test_missing_ids_refused(self):
        with self.assertRaises(ValueError):
            plan_clean(PATH, (Track(1, "audio", "AAC"),))


class FakeProbe:
    """Answers for the original and, after mkvmerge runs, the output."""

    def __init__(self, original, output=None, durations=(10**12, 10**12)):
        self.original = original
        self.output = output
        self.durations = durations

    def tracks(self, path):
        return self.describe(path)[0]

    def describe(self, path):
        if Path(path).name.endswith(".mediasanitizer-tmp.mkv"):
            return self.output, self.durations[1]
        return self.original, self.durations[0]


def fake_mkvmerge(returncode=0, content=b"new"):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        output = Path(command[command.index("-o") + 1])
        if returncode in (0, 1):
            output.write_bytes(content)
        return subprocess.CompletedProcess(command, returncode, "", "")

    runner.calls = calls
    return runner


ORIGINAL = (
    V,
    t(2, "audio", "rus", default=True),
    t(3, "audio", "eng"),
    t(4, "subtitles", "spa"),
)
CLEANED = (V, t(2, "audio", "eng", default=True))


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"original data")
        self.plan = plan_clean(self.movie, ORIGINAL)

    def tearDown(self):
        self.directory.cleanup()

    def executor(self, output=CLEANED, runner=None, durations=(10**12, 10**12)):
        return CleanExecutor(
            probe=FakeProbe(ORIGINAL, output, durations),
            runner=runner or fake_mkvmerge(),
        )

    def leftovers(self):
        return sorted(p.name for p in self.root.iterdir() if p.name != "movie.mkv")

    def test_requires_confirmation(self):
        with self.assertRaises(PermissionError):
            self.executor().execute(self.plan)
        self.assertEqual(self.movie.read_bytes(), b"original data")

    def test_success_swaps_file_and_removes_backup(self):
        result = self.executor().execute(self.plan, confirmed=True)
        self.assertEqual(self.movie.read_bytes(), b"new")
        self.assertEqual((result.old_size, result.new_size), (13, 3))
        self.assertEqual(self.leftovers(), [])

    def test_keep_backup(self):
        result = self.executor().execute(self.plan, confirmed=True, keep_backup=True)
        self.assertEqual(result.backup_path.read_bytes(), b"original data")
        self.assertEqual(self.leftovers(), ["movie.mkv" + BACKUP_SUFFIX])

    def test_mkvmerge_failure_leaves_original(self):
        with self.assertRaises(CleanError):
            self.executor(runner=fake_mkvmerge(returncode=2)).execute(
                self.plan, confirmed=True
            )
        self.assertEqual(self.movie.read_bytes(), b"original data")
        self.assertEqual(self.leftovers(), [])

    def test_wrong_tracks_in_output_leaves_original(self):
        with self.assertRaisesRegex(CleanError, "expected tracks"):
            self.executor(output=(V,)).execute(self.plan, confirmed=True)
        self.assertEqual(self.movie.read_bytes(), b"original data")
        self.assertEqual(self.leftovers(), [])

    def test_wrong_defaults_in_output_leaves_original(self):
        output = (V, t(2, "audio", "eng", default=False))
        with self.assertRaisesRegex(CleanError, "default"):
            self.executor(output=output).execute(self.plan, confirmed=True)
        self.assertEqual(self.movie.read_bytes(), b"original data")

    def test_length_mismatch_leaves_original(self):
        with self.assertRaisesRegex(CleanError, "length"):
            self.executor(durations=(10**12, 10**11)).execute(self.plan, confirmed=True)
        self.assertEqual(self.movie.read_bytes(), b"original data")
        self.assertEqual(self.leftovers(), [])

    def test_seeding_file_refused(self):
        os.link(self.movie, self.root / "download.mkv")
        runner = fake_mkvmerge()
        with self.assertRaises(ProtectedFileError):
            self.executor(runner=runner).execute(self.plan, confirmed=True)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.movie.read_bytes(), b"original data")

    def test_leftover_backup_blocks(self):
        (self.root / ("movie.mkv" + BACKUP_SUFFIX)).write_bytes(b"old")
        with self.assertRaises(CleanError):
            self.executor().execute(self.plan, confirmed=True)
        self.assertEqual(self.movie.read_bytes(), b"original data")


class CleanCommandTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        for name in ("a.mkv", "b.mkv", "seeding.mkv"):
            (self.root / name).write_bytes(b"original")
        (self.root / "clip.mp4").write_bytes(b"x")
        os.link(self.root / "seeding.mkv", self.root / "download.bin")
        self.probe = FakeProbe(ORIGINAL, CLEANED)

    def tearDown(self):
        self.directory.cleanup()

    def run_main(self, *arguments, answer="yes"):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()):
            code = main(
                ["clean", str(self.root), *arguments],
                input_fn=lambda: answer,
                probe=self.probe,
                clean_executor=CleanExecutor(probe=self.probe, runner=fake_mkvmerge()),
            )
        return code, output.getvalue()

    def contents(self):
        return {p.name: p.read_bytes() for p in self.root.glob("*.mkv")}

    def test_dry_run_changes_nothing_and_writes_report(self):
        report = self.root / "plan.csv"
        code, output = self.run_main("--dry-run", "--report", str(report))
        self.assertEqual(code, 0)
        self.assertIn("MKV files to rewrite: 2", output)
        self.assertIn("Tracks to remove: 4", output)
        self.assertIn("Skipped, still seeding: 1", output)
        self.assertIn("Skipped, not MKV: 1", output)
        self.assertIn("Dry run", output)
        self.assertEqual(set(self.contents().values()), {b"original"})
        self.assertIn("skipped: seeding", report.read_text())

    def test_anything_but_yes_cancels(self):
        code, output = self.run_main(answer="y")
        self.assertIn("Cancelled", output)
        self.assertEqual(set(self.contents().values()), {b"original"})

    def test_yes_cleans_all_but_seeding(self):
        code, output = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(
            self.contents(),
            {"a.mkv": b"new", "b.mkv": b"new", "seeding.mkv": b"original"},
        )
        self.assertIn("Cleaned: 2, failed: 0", output)

    def test_limit_and_preview(self):
        code, output = self.run_main("--limit", "1")
        self.assertIn("remove audio 2 (rus)", output)
        self.assertIn("keep   audio 3 (eng)  default off -> on", output)
        self.assertEqual(sorted(self.contents().values()), [b"new", b"original", b"original"])

    def test_usage_errors(self):
        for arguments in (["--limit"], ["--limit", "0"], ["--bogus"]):
            code, _ = self.run_main(*arguments)
            self.assertEqual(code, 2, arguments)


if __name__ == "__main__":
    unittest.main()
