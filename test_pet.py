"""
Tests for the desktop pet pipeline (macOS). GUI is not tested here; the
pipeline logic, timestamp re-stamping, device selection, and pause flag are.

Run: python -m unittest test_pet -v
"""

import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from meeting_store import MeetingStore
from pet_app import PetPipeline, restamp
from test_agent import make_summary


class TestRestamp(unittest.TestCase):
    def test_offsets_shift_minutes_and_seconds(self):
        text = "[00:05] hello\n[01:30] world"
        out = restamp(text, 125)  # +2m05s
        self.assertEqual(out, "[02:10] hello\n[03:35] world")

    def test_zero_offset_is_identity(self):
        self.assertEqual(restamp("[00:59] x", 0), "[00:59] x")


class TestDeviceSelection(unittest.TestCase):
    DEVICES = [
        {"name": "JBL Tune 770NC", "max_input_channels": 1, "default_samplerate": 16000},
        {"name": "Speakers", "max_input_channels": 0, "default_samplerate": 48000},
        {"name": "MacBook Pro Microphone", "max_input_channels": 1, "default_samplerate": 48000},
        {"name": "Microsoft Teams Audio", "max_input_channels": 1, "default_samplerate": 48000},
    ]

    def _patch_sd(self):
        import types
        fake = types.SimpleNamespace(
            query_devices=lambda i=None: self.DEVICES if i is None else self.DEVICES[i],
            default=types.SimpleNamespace(device=[2, 1]),
        )
        return patch.dict("sys.modules", {"sounddevice": fake})

    def test_prefers_teams_loopback_device(self):
        from audio_recorder_mac import find_input_device
        with self._patch_sd():
            idx, dev = find_input_device()
        self.assertEqual(dev["name"], "Microsoft Teams Audio")

    def test_env_preference_wins(self):
        from audio_recorder_mac import find_input_device
        with self._patch_sd():
            idx, dev = find_input_device("macbook pro")
        self.assertEqual(dev["name"], "MacBook Pro Microphone")


class _StubRecorder:
    def __init__(self, files=()):
        self.is_recording = False
        self.is_paused = False
        self.recorded_files = list(files)

    def stop(self):
        self.is_recording = False
        return self.recorded_files


class _StubAgent:
    """Just enough of MeetingAgent for PetPipeline._finish."""

    def __init__(self, store, process_result=True):
        self.store = store
        self.process_result = process_result
        self.processed = []

    @staticmethod
    def _save_transcript_file(meeting_id, transcript):
        from main import MeetingAgent
        return MeetingAgent._save_transcript_file(meeting_id, transcript)

    def process_stored_meeting(self, mid):
        self.processed.append(mid)
        if self.process_result:
            self.store.set_notion_url(mid, "https://notion.so/pet")
        else:
            self.store.set_status(mid, "failed", "boom")
        return self.process_result


def make_pipeline(store, recorder, process_result=True):
    p = PetPipeline.__new__(PetPipeline)
    p.events = queue.Queue()
    p.agent = _StubAgent(store, process_result)
    p.recorder = recorder
    p.ready = True
    p.current_meeting_id = None
    p.current_title = ""
    p._chunk_texts, p._chunk_offsets = {}, {}
    p._watcher = None
    p._monitor_stop = threading.Event()
    p.monitoring = False
    p._detect_stop = threading.Event()
    p.local_detection = False
    p.agent_paused = False
    return p


class TestPetPipelineFinish(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MeetingStore(db_path=str(Path(self.tmp.name) / "t.db"))
        from calendar_watcher import Meeting
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        self.meeting = Meeting(id="manual_1", title="Assisted Call",
                               start=now, end=now + timedelta(hours=1),
                               platform="manual")
        self.store.upsert_meeting(self.meeting, status="recording")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_finish_uses_live_chunks_without_retranscribing(self):
        p = make_pipeline(self.store, _StubRecorder())
        p.current_meeting_id = "manual_1"
        p._chunk_texts = {0: "[00:00] first chunk", 1: "[01:00] second chunk"}

        p._finish("manual_1")

        row = self.store.get_meeting("manual_1")
        self.assertEqual(row["status"], "published")
        self.assertIn("first chunk", row["transcript"])
        self.assertIn("second chunk", row["transcript"])
        self.assertEqual(p.agent.processed, ["manual_1"])
        states = [d["state"] for k, d in iter_queue(p.events) if k == "state"]
        self.assertEqual(states[-1], "completed")

    def test_finish_with_no_audio_marks_failed(self):
        p = make_pipeline(self.store, _StubRecorder())
        p.current_meeting_id = "manual_1"
        p._chunk_texts = {}

        p._finish("manual_1")

        row = self.store.get_meeting("manual_1")
        self.assertEqual(row["status"], "failed")
        self.assertIn("no audio", row["error"])
        self.assertEqual(p.agent.processed, [])

    def test_finish_processing_failure_reports_error_state(self):
        p = make_pipeline(self.store, _StubRecorder(), process_result=False)
        p.current_meeting_id = "manual_1"
        p._chunk_texts = {0: "[00:00] hi"}

        p._finish("manual_1")

        states = [d["state"] for k, d in iter_queue(p.events) if k == "state"]
        self.assertEqual(states[-1], "error")


class TestStopAssistIdempotent(unittest.TestCase):
    def test_second_stop_is_noop(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(db_path=str(Path(tmp.name) / "t.db"))
        self.addCleanup(store.close)
        p = make_pipeline(store, _StubRecorder())
        finishes = []
        p._finish = lambda mid: finishes.append(mid)
        p.current_meeting_id = "manual_x"

        p.stop_assist()
        p.stop_assist()  # must not start a second finish

        import time
        time.sleep(0.2)
        self.assertEqual(finishes, ["manual_x"])
        self.assertIsNone(p.current_meeting_id)


class TestLocalDetection(unittest.TestCase):
    """Drive one _detect_loop iteration per device state via a fake watcher."""

    def _run_iterations(self, states, p):
        import pet_app
        import types
        calls = {"start": [], "stop": []}
        p.start_assist = lambda title_prefix="Assisted Call": (
            calls["start"].append(title_prefix),
            setattr(p.recorder, "is_recording", True),
            setattr(p, "current_meeting_id", "auto_1"))[0]
        real_stop = []
        p.stop_assist = lambda: (calls["stop"].append(1),
                                 setattr(p.recorder, "is_recording", False),
                                 setattr(p, "current_meeting_id", None))[0]
        it = iter(states)

        def fake_running(dev):
            try:
                return next(it)
            except StopIteration:
                p._detect_stop.set()
                return False

        fake = types.SimpleNamespace(device_is_running=fake_running,
                                     find_device_id=lambda name: 1)
        with patch.dict("sys.modules", {"teams_call_watcher": fake}):
            p._detect_stop.clear()
            # don't actually sleep 5s per tick
            orig_wait = p._detect_stop.wait
            p._detect_stop.wait = lambda t=None: orig_wait(0.01)
            p._detect_loop(1)
        return calls

    def test_call_start_and_end(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(db_path=str(Path(tmp.name) / "t.db"))
        self.addCleanup(store.close)
        p = make_pipeline(store, _StubRecorder())
        # idle, call starts, stays, ends; 3 quiet ticks → stop
        calls = self._run_iterations(
            [False, True, True, False, False, False], p)
        self.assertEqual(calls["start"], ["Teams Call"])
        self.assertEqual(len(calls["stop"]), 1)


def iter_queue(q):
    items = []
    try:
        while True:
            items.append(q.get_nowait())
    except queue.Empty:
        return items


if __name__ == "__main__":
    unittest.main(verbosity=2)
