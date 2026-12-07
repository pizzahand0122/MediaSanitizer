import json
from pathlib import Path
import tempfile
import unittest

from media_sanitizer.repair import RepairResult
from media_sanitizer.workflow import (
    MkvInspector,
    MkvRepairWorkflow,
    RepairRequest,
)


class MkvInspectorTests(unittest.TestCase):
    def test_maps_identified_tracks_to_user_facing_numbers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "movie.mkv"
            path.touch()

            class Completed:
                stdout = json.dumps(
                    {
                        "tracks": [
                            {
                                "type": "video",
                                "codec": "AVC/H.264",
                                "properties": {"uid": 901, "default_track": True},
                            },
                            {
                                "type": "audio",
                                "codec": "AAC",
                                "properties": {
                                    "uid": 42,
                                    "language_ietf": "en-US",
                                    "track_name": "Main",
                                },
                            },
                        ]
                    }
                )

            tracks = MkvInspector(runner=lambda *args, **kwargs: Completed()).inspect(path)

            self.assertEqual([track.number for track in tracks], [1, 2])
            self.assertEqual(tracks[1].label, "Track 2 (audio, AAC, en-US, Main)")
            self.assertNotIn("42", tracks[1].label)


class MkvRepairWorkflowTests(unittest.TestCase):
    class Inspector:
        def inspect(self, path):
            from media_sanitizer.workflow import MkvTrack

            return (MkvTrack(1, 777, "audio", "AAC", False, None, "eng"),)

    class Executor:
        executable = "mkvpropedit"

        def __init__(self):
            self.calls = []

        def execute(self, plan, *, confirmed=False, keep_backup=False):
            self.calls.append((plan, confirmed, keep_backup))
            return RepairResult(plan.path, None, plan.command())

    def test_prepares_preview_without_exposing_internal_identifier(self):
        workflow = MkvRepairWorkflow(inspector=self.Inspector(), executor=self.Executor())

        prepared = workflow.prepare(
            RepairRequest(Path("movie.mkv"), 1, default=True, language="en-US")
        )

        self.assertIn("Track 1 (audio, AAC, eng)", prepared.preview)
        self.assertIn("Default: False -> True", prepared.preview)
        self.assertIn("Language: eng -> en-US", prepared.preview)
        self.assertNotIn("777", prepared.preview)
        self.assertEqual(prepared.plan.changes[0].track_uid, 777)

    def test_apply_delegates_confirmation_and_verification_to_executor(self):
        executor = self.Executor()
        workflow = MkvRepairWorkflow(inspector=self.Inspector(), executor=executor)
        prepared = workflow.prepare(RepairRequest(Path("movie.mkv"), 1, name="Main"))

        workflow.apply(prepared, confirmed=True, keep_backup=True)

        self.assertEqual(executor.calls, [(prepared.plan, True, True)])

    def test_rejects_unknown_track_number(self):
        workflow = MkvRepairWorkflow(inspector=self.Inspector(), executor=self.Executor())

        with self.assertRaisesRegex(ValueError, "track number 2"):
            workflow.prepare(RepairRequest(Path("movie.mkv"), 2, name="Main"))


if __name__ == "__main__":
    unittest.main()
