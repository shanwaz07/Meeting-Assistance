"""Tests for the Fireflies.ai pusher and its pipeline integration.
All network calls are mocked — runs anywhere, no API key needed."""

import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from fireflies_pusher import FirefliesPusher, FirefliesError
from meeting_store import MeetingStore
from test_agent import _StubNotion, _StubSummarizer, make_meeting


def _make_wav(path: Path, frames: int = 1600) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * frames)
    return path


def _resp(status=200, body=None):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = body or {}
    r.text = ""
    return r


def _api_responses(upload_status=204):
    """requests.post side effect for the happy path: createUploadUrl,
    storage upload, confirmUpload — dispatched by URL."""
    create = _resp(body={"data": {"createUploadUrl": {
        "upload_url": "https://storage.example/bucket",
        "upload_method": "POST",
        "upload_fields": [{"name": "key", "value": "abc/upload.m4a"}],
        "meeting_id": "ff123",
        "expires_at": "2026-01-01T00:00:00Z",
    }}})
    confirm = _resp(body={"data": {"confirmUpload": {
        "success": True, "meeting_id": "ff123", "message": "ok",
        "url": "https://app.fireflies.ai/view/ff123",
    }}})
    graphql = iter([create, confirm])
    calls = []

    def side_effect(url, **kwargs):
        calls.append((url, kwargs))
        if url.startswith("https://api.fireflies.ai"):
            return next(graphql)
        return _resp(status=upload_status)

    return side_effect, calls


class TestPushFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.pusher = FirefliesPusher(api_key="k")

    def tearDown(self):
        self.tmp.cleanup()

    def test_merge_concatenates_chunks(self):
        a = _make_wav(self.dir / "a.wav", 1000)
        b = _make_wav(self.dir / "b.wav", 500)
        merged = FirefliesPusher._merge_wavs([a, b], self.dir / "m.wav")
        with wave.open(str(merged), "rb") as wf:
            self.assertEqual(wf.getnframes(), 1500)

    def test_push_happy_path_wav(self):
        wavs = [_make_wav(self.dir / "a.wav"), _make_wav(self.dir / "b.wav")]
        side_effect, calls = _api_responses()
        with mock.patch("fireflies_pusher.shutil.which", return_value=None), \
             mock.patch("fireflies_pusher.requests.post", side_effect=side_effect):
            ff_id, url = self.pusher.push("m1", "Sprint Planning", wavs)

        self.assertEqual(ff_id, "ff123")
        self.assertEqual(url, "https://app.fireflies.ai/view/ff123")
        self.assertEqual(len(calls), 3)

        # createUploadUrl carried auth + the WAV content type
        gql_url, gql_kwargs = calls[0]
        self.assertEqual(gql_kwargs["headers"]["Authorization"], "Bearer k")
        self.assertEqual(gql_kwargs["json"]["variables"]["input"]["content_type"],
                         "audio/wav")

        # storage upload: returned fields first, file LAST, named "file"
        _, upload_kwargs = calls[1]
        parts = upload_kwargs["files"]
        self.assertEqual(parts[0], ("key", (None, "abc/upload.m4a")))
        self.assertEqual(parts[-1][0], "file")

    def test_fatal_error_raises_without_retry(self):
        wavs = [_make_wav(self.dir / "a.wav")]
        err = _resp(body={"errors": [{"message": "upgrade needed",
                                      "extensions": {"code": "paid_required"}}]})
        with mock.patch("fireflies_pusher.shutil.which", return_value=None), \
             mock.patch("fireflies_pusher.requests.post",
                        return_value=err) as post:
            with self.assertRaises(FirefliesError) as ctx:
                self.pusher.push("m1", "T", wavs)
        self.assertEqual(ctx.exception.code, "paid_required")
        self.assertEqual(post.call_count, 1)

    def test_transient_error_retries(self):
        import requests as _requests
        wavs = [_make_wav(self.dir / "a.wav")]
        good, _ = _api_responses()
        seq = [_requests.ConnectionError("boom")]

        def side_effect(url, **kwargs):
            if seq:
                raise seq.pop()
            return good(url, **kwargs)

        with mock.patch("fireflies_pusher.shutil.which", return_value=None), \
             mock.patch("fireflies_pusher.time.sleep"), \
             mock.patch("fireflies_pusher.requests.post", side_effect=side_effect):
            ff_id, _ = self.pusher.push("m1", "T", wavs)
        self.assertEqual(ff_id, "ff123")

    def test_no_audio_raises(self):
        with self.assertRaises(FirefliesError):
            self.pusher.push("m1", "T", [self.dir / "missing.wav"])


class TestTranscriptFetch(unittest.TestCase):
    def setUp(self):
        self.pusher = FirefliesPusher(api_key="k")

    def test_fetch_transcript_formats_sentences(self):
        data = {"transcript": {"sentences": [
            {"text": "Hi", "speaker_name": "Al", "start_time": 65.0},
            {"text": "Hey", "speaker_name": None, "start_time": 70.4},
        ]}}
        with mock.patch.object(self.pusher, "_graphql", return_value=data):
            text = self.pusher.fetch_transcript("ff1")
        self.assertEqual(text, "[01:05] Al: Hi\n[01:10] Speaker: Hey")

    def test_fetch_transcript_not_ready_returns_none(self):
        with mock.patch.object(self.pusher, "_graphql",
                               return_value={"transcript": {"sentences": None}}):
            self.assertIsNone(self.pusher.fetch_transcript("ff1"))
        with mock.patch.object(self.pusher, "_graphql",
                               side_effect=FirefliesError("nope", code="object_not_found")):
            self.assertIsNone(self.pusher.fetch_transcript("ff1"))

    def test_wait_for_transcript_times_out(self):
        with mock.patch.object(self.pusher, "fetch_transcript", return_value=None), \
             mock.patch("fireflies_pusher.time.sleep"):
            self.assertIsNone(self.pusher.wait_for_transcript(
                "ff1", timeout=0.05, poll_interval=0.01))

    def test_wait_for_transcript_returns_text(self):
        with mock.patch.object(self.pusher, "fetch_transcript",
                               side_effect=[None, "[00:01] A: hi"]), \
             mock.patch("fireflies_pusher.time.sleep"):
            self.assertEqual(
                self.pusher.wait_for_transcript("ff1", timeout=60, poll_interval=0.01),
                "[00:01] A: hi")

    def test_graphql_nonfatal_error_keeps_message(self):
        # The final raise must surface the actual API error, not claim the
        # API was unreachable.
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"errors": [{
            "message": "server hiccup",
            "extensions": {"code": "internal_error"}}]}
        with mock.patch("fireflies_pusher.requests.post", return_value=resp), \
             mock.patch("fireflies_pusher.time.sleep"):
            with self.assertRaises(FirefliesError) as ctx:
                self.pusher._graphql("query q", {})
        self.assertIn("server hiccup", str(ctx.exception))
        self.assertNotIn("unreachable", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "internal_error")

    def test_wait_for_transcript_aborts(self):
        with mock.patch.object(self.pusher, "fetch_transcript",
                               return_value=None) as fetch, \
             mock.patch("fireflies_pusher.time.sleep"):
            out = self.pusher.wait_for_transcript(
                "ff1", timeout=600, poll_interval=1, abort=lambda: True)
        self.assertIsNone(out)
        self.assertEqual(fetch.call_count, 1)

    def test_wait_zero_timeout_single_attempt(self):
        with mock.patch.object(self.pusher, "fetch_transcript",
                               return_value=None) as fetch:
            self.assertIsNone(self.pusher.wait_for_transcript("ff1", timeout=0))
        self.assertEqual(fetch.call_count, 1)


class TestPipelineIntegration(unittest.TestCase):
    def setUp(self):
        from main import MeetingAgent
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MeetingAgent()
        self.agent.store = MeetingStore(db_path=str(Path(self.tmp.name) / "t.db"))
        self.agent.notion = _StubNotion()
        self.agent.summarizer = _StubSummarizer()
        self.agent.fireflies = mock.Mock()
        self.agent.fireflies.push.return_value = ("ff123", "https://app.fireflies.ai/view/ff123")
        self.agent.fireflies.wait_for_transcript.return_value = None

        self.meeting = make_meeting()
        wav = _make_wav(Path(self.tmp.name) / "a.wav")
        self.agent.store.upsert_meeting(self.meeting, status="recorded",
                                        audio_files=[wav])
        self.agent.store.set_transcript(self.meeting.id, "[00:01] hello", "")

    def tearDown(self):
        self.agent.store.close()
        self.tmp.cleanup()

    def test_full_run_records_fireflies_and_publishes(self):
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["fireflies_meeting_id"], "ff123")
        self.assertEqual(self.agent.fireflies.push.call_count, 1)

        # Re-run: upload must not repeat
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(self.agent.fireflies.push.call_count, 1)

    def test_summarizer_receives_fireflies_transcript(self):
        self.agent.fireflies.wait_for_transcript.return_value = "[00:01] A: hi"
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(self.agent.summarizer.extra, {"fireflies": "[00:01] A: hi"})
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["fireflies_transcript"], "[00:01] A: hi")
        self.assertEqual(row["status"], "published")

    def test_pipeline_publishes_when_transcript_never_ready(self):
        self.agent.fireflies.wait_for_transcript.return_value = None
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(self.agent.summarizer.extra, {})
        self.assertEqual(
            self.agent.store.get_meeting(self.meeting.id)["status"], "published")

    def test_chorus_dropfile_picked_up(self):
        from config import config
        self.agent.fireflies = None
        tdir = Path(self.tmp.name) / "transcripts"
        tdir.mkdir()
        (tdir / f"{self.meeting.id}.chorus.txt").write_text(
            "[00:02] C: chorus view", encoding="utf-8")
        with mock.patch.object(config, "TRANSCRIPTS_DIR", tdir):
            self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(self.agent.summarizer.extra,
                         {"chorus": "[00:02] C: chorus view"})
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["chorus_transcript"], "[00:02] C: chorus view")
        self.assertEqual(row["status"], "published")

    def test_wait_abort_hook_wired(self):
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        kwargs = self.agent.fireflies.wait_for_transcript.call_args.kwargs
        self.assertEqual(kwargs.get("abort"), self.agent._aux_wait_abort)

    def test_aux_wait_abort_detects_new_meeting(self):
        self.assertFalse(self.agent._aux_wait_abort())  # no calendar watcher
        self.agent.calendar = mock.Mock()
        self.agent.calendar.get_active_meetings.return_value = [
            make_meeting(mid="next-meeting")]
        self.assertTrue(self.agent._aux_wait_abort())
        self.agent.recorder = mock.Mock(is_recording=True)
        self.assertFalse(self.agent._aux_wait_abort())

    def test_chorus_dropfile_utf16(self):
        from config import config
        self.agent.fireflies = None
        tdir = Path(self.tmp.name) / "transcripts"
        tdir.mkdir()
        (tdir / f"{self.meeting.id}.chorus.txt").write_bytes(
            "[00:02] C: chorus view".encode("utf-16"))
        with mock.patch.object(config, "TRANSCRIPTS_DIR", tdir):
            self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(self.agent.summarizer.extra,
                         {"chorus": "[00:02] C: chorus view"})

    def test_upload_failure_keeps_meeting_retryable(self):
        self.agent.fireflies.push.side_effect = FirefliesError("outage")
        self.assertFalse(self.agent.process_stored_meeting(self.meeting.id))
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("fireflies", row["error"])
        # Upload now runs before summarization: nothing half-summarized
        self.assertEqual(row["summary_json"], "")

        # Retry after recovery: publishes, no duplicate Notion page
        self.agent.fireflies.push.side_effect = None
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["fireflies_meeting_id"], "ff123")
        self.assertEqual(len(self.agent.notion.created), 1)

    def test_audio_deleted_by_retention_skips_upload(self):
        self.agent.store._conn.execute(
            "UPDATE meetings SET audio_files = '[]' WHERE id = ?",
            (self.meeting.id,))
        self.agent.store._conn.commit()
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        row = self.agent.store.get_meeting(self.meeting.id)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["fireflies_meeting_id"], "")
        self.agent.fireflies.push.assert_not_called()

    def test_disabled_when_no_key(self):
        self.agent.fireflies = None
        self.assertTrue(self.agent.process_stored_meeting(self.meeting.id))
        self.assertEqual(
            self.agent.store.get_meeting(self.meeting.id)["status"], "published")


if __name__ == "__main__":
    unittest.main()
