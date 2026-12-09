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
    p._failed_chunks = {}
    p._finishing = False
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


class TestMonitorTicksWhileRecording(unittest.TestCase):
    def test_tick_runs_during_calendar_recording(self):
        # Regression: guarding _tick on recorder.is_recording made the
        # stop-at-meeting-end branch unreachable — calendar recordings never ended.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(db_path=str(Path(tmp.name) / "t.db"))
        self.addCleanup(store.close)
        p = make_pipeline(store, _StubRecorder())
        p.recorder.is_recording = True  # calendar-started recording in flight
        ticks = []
        p.agent.calendar = type("C", (), {"get_active_meetings": staticmethod(lambda: [])})()
        p.agent._tick = lambda meetings: (ticks.append(1), p._monitor_stop.set())[0]
        p._monitor_stop.clear()
        orig_wait = p._monitor_stop.wait
        p._monitor_stop.wait = lambda t=None: orig_wait(0.01)
        p._monitor_loop()
        self.assertEqual(len(ticks), 1)

    def test_tick_skipped_during_assist_recording(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(db_path=str(Path(tmp.name) / "t.db"))
        self.addCleanup(store.close)
        p = make_pipeline(store, _StubRecorder())
        p.current_meeting_id = "manual_1"  # assist recording owns the recorder
        ticks = []
        p.agent.calendar = type("C", (), {"get_active_meetings": staticmethod(lambda: [])})()
        p.agent._tick = lambda meetings: ticks.append(1)
        p._monitor_stop.clear()
        orig_wait = p._monitor_stop.wait
        calls = {"n": 0}

        def fast_wait(t=None):
            calls["n"] += 1
            if calls["n"] >= 2:
                p._monitor_stop.set()
            return orig_wait(0.01)
        p._monitor_stop.wait = fast_wait
        p._monitor_loop()
        self.assertEqual(ticks, [])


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


class TestLifecycleGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MeetingStore(db_path=str(Path(self.tmp.name) / "t.db"))
        self.addCleanup(self.store.close)
        self.addCleanup(self.tmp.cleanup)

    def _meeting(self, mid="manual_1"):
        from datetime import datetime, timedelta, timezone
        from calendar_watcher import Meeting
        now = datetime.now(timezone.utc)
        return Meeting(id=mid, title="Assisted Call", start=now,
                       end=now + timedelta(hours=1), platform="manual")

    def test_start_assist_blocked_while_finishing(self):
        """Regression: starting during a pending _finish wiped the previous
        meeting's chunks (cross-meeting transcript contamination)."""
        p = make_pipeline(self.store, _StubRecorder())
        p._finishing = True
        err = p.start_assist()
        self.assertIn("still being processed", err)

        p._finishing = False
        watcher = threading.Thread(target=lambda: threading.Event().wait(2))
        watcher.start()
        p._watcher = watcher
        err = p.start_assist()
        self.assertIn("still being processed", err)

    def test_failed_chunk_never_published_as_placeholder(self):
        """Regression: '[transcription failed …]' placeholders were published
        to Notion as the real transcript. Now the meeting falls back to
        're-transcribe from audio' via the retry path."""
        rec = _StubRecorder(files=["c0.wav"])
        p = make_pipeline(self.store, rec)
        self.store.upsert_meeting(self._meeting(), status="recording")
        p._chunk_texts = {0: "[00:01] hello"}
        p._failed_chunks = {1: "c1.wav"}

        class _FailingTranscriber:
            def transcribe_file(self, path):
                raise RuntimeError("whisper down")
        p.agent.transcriber = _FailingTranscriber()

        p._finish("manual_1")
        row = self.store.get_meeting("manual_1")
        self.assertEqual(row["status"], "recorded")  # retryable, NOT published
        self.assertIn("failed transcription", row["error"])
        self.assertNotIn("[transcription failed", row["transcript"] or "")
        self.assertEqual(p.agent.processed, [])  # never reached publish

    def test_failed_chunk_retried_successfully_in_finish(self):
        rec = _StubRecorder(files=["c0.wav"])
        p = make_pipeline(self.store, rec)
        self.store.upsert_meeting(self._meeting(), status="recording")
        p._chunk_texts = {0: "[00:01] hello"}
        p._failed_chunks = {1: "c1.wav"}
        p._chunk_offsets = {1: 60.0}

        class _HealedTranscriber:
            def transcribe_file(self, path):
                return "[00:02] world"
        p.agent.transcriber = _HealedTranscriber()

        p._finish("manual_1")
        row = self.store.get_meeting("manual_1")
        self.assertEqual(row["status"], "published")
        self.assertIn("[01:02] world", row["transcript"])  # restamped by offset

    def test_shutdown_persists_live_recording(self):
        """Regression: Quit mid-recording left the row at 'recording' forever
        with audio_files=[], invisible to recovery."""
        rec = _StubRecorder(files=["c0.wav", "c1.wav"])
        rec.is_recording = True
        p = make_pipeline(self.store, rec)
        self.store.upsert_meeting(self._meeting(), status="recording")
        p.current_meeting_id = "manual_1"

        p.shutdown()
        row = self.store.get_meeting("manual_1")
        self.assertEqual(row["status"], "recorded")
        self.assertEqual(row["audio_files"], ["c0.wav", "c1.wav"])
        self.assertIn("manual_1", [r["id"] for r in self.store.get_incomplete()])


class TestMacPartialChunk(unittest.TestCase):
    def test_stream_failure_saves_partial_chunk(self):
        """Regression: an exception from stream.read() mid-chunk discarded all
        frames captured so far (device drop at call end = lost final chunk)."""
        import numpy as np
        from audio_recorder_mac import MacAudioRecorder

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        r = MacAudioRecorder.__new__(MacAudioRecorder)
        r.output_dir = Path(tmp.name)
        r.meeting_id = "m1"
        r.chunk_duration = 10
        r._stop_event = threading.Event()
        r._pause_event = threading.Event()

        state = {"reads": 0}

        class _DyingStream:
            @staticmethod
            def read(blocksize):
                state["reads"] += 1
                if state["reads"] > 2:
                    raise OSError("device disappeared")
                return np.ones((blocksize, 1), dtype=np.int16) * 1000, False

        path = r._record_one_chunk(_DyingStream(), 0, channels=1,
                                   sample_rate=1024, blocksize=1024,
                                   silence_threshold=0.0001,
                                   max_silence_blocks=10_000)
        self.assertIsNotNone(path)
        self.assertTrue(Path(path).exists())  # the 2 captured blocks were saved
        self.assertTrue(r._stop_event.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
