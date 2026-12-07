"""
Tests for the meeting agent pipeline. External services (Orca CLI, OpenAI,
Notion, calendars, audio devices) are mocked; SQLite is real (temp files).

Run: python -m unittest test_agent -v
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from calendar_watcher import Meeting, detect_platform
from meeting_store import MeetingStore
from orca_summarizer import (
    OrcaSummarizer, extract_json, summary_from_dict, validate_summary_dict,
)
from transcriber import MeetingSummary


def make_meeting(mid="m1", title="Sprint Planning"):
    now = datetime.now(timezone.utc)
    return Meeting(
        id=mid, title=title, start=now - timedelta(minutes=30),
        end=now + timedelta(minutes=30), platform="zoom",
        meeting_url="https://zoom.us/j/123", attendees=["a@x.com", "b@x.com"],
        organizer="a@x.com",
    )


def make_summary(**kw):
    defaults = dict(
        title="Sprint Planning — Q1",
        summary="We planned the sprint.",
        key_decisions=["Ship on Friday"],
        action_items=[{"task": "Write tests", "owner": "Devi", "due": "Friday",
                       "priority": "high", "status": "open"}],
        topics_discussed=["sprint", "testing"],
        unresolved_questions=["Who reviews the RFC?"],
        risks_and_blockers=["CI is flaky"],
        transcript="[00:01] hello world",
    )
    defaults.update(kw)
    return MeetingSummary(**defaults)


class TestDetection(unittest.TestCase):
    def test_platform_detection(self):
        self.assertEqual(
            detect_platform("join https://teams.microsoft.com/l/meetup-join/xyz")[0],
            "teams")
        self.assertEqual(detect_platform("https://us02web.zoom.us/j/99")[0], "zoom")
        self.assertEqual(detect_platform("lunch with sam")[0], "unknown")


class TestMeetingStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MeetingStore(db_path=str(Path(self.tmp.name) / "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_pipeline_stages_and_retry_state(self):
        m = make_meeting()
        self.store.upsert_meeting(m, status="recorded", audio_files=["a.wav"])
        self.store.set_status(m.id, "transcribing")
        self.store.set_transcript(m.id, "[00:01] hello world", "/tmp/t.txt")

        row = self.store.get_meeting(m.id)
        self.assertEqual(row["status"], "transcribed")
        self.assertEqual(row["audio_files"], ["a.wav"])

        self.store.save_summary(m.id, make_summary())
        row = self.store.get_meeting(m.id)
        self.assertEqual(row["status"], "summarized")
        self.assertEqual(row["key_decisions"], ["Ship on Friday"])
        self.assertEqual(len(row["action_items"]), 1)
        self.assertEqual(row["action_items"][0]["deadline"], "Friday")
        self.assertTrue(json.loads(row["summary_json"])["title"])

        # Not yet published → shows as incomplete
        self.assertEqual([r["id"] for r in self.store.get_incomplete()], [m.id])

        self.store.set_notion_url(m.id, "https://notion.so/page")
        self.assertEqual(self.store.get_incomplete(), [])
        self.assertEqual(self.store.get_meeting(m.id)["status"], "published")

    def test_upsert_is_idempotent(self):
        m = make_meeting()
        self.store.upsert_meeting(m, status="recorded")
        self.store.upsert_meeting(m, status="recorded")  # duplicate detection
        rows = self.store.list_meetings()
        self.assertEqual(len(rows), 1)

    def test_fts_search_survives_updates(self):
        # Regression: the old manual INSERT OR REPLACE FTS sync left the index
        # stale/duplicated after updates.
        m = make_meeting()
        self.store.upsert_meeting(m, status="recorded")
        self.store.set_transcript(m.id, "we discussed the quarterly budget", "")
        self.store.save_summary(m.id, make_summary())

        hits = self.store.search_meetings("budget")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], m.id)

        # Update transcript; old content must stop matching, new must match
        self.store.set_transcript(m.id, "we discussed the roadmap instead", "")
        self.assertEqual(self.store.search_meetings("budget"), [])
        self.assertEqual(len(self.store.search_meetings("roadmap")), 1)

    def test_action_items_and_unresolved(self):
        m = make_meeting()
        self.store.upsert_meeting(m)
        self.store.save_summary(m.id, make_summary())

        items = self.store.get_action_items(owner="devi")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["task"], "Write tests")

        qs = self.store.get_unresolved_questions()
        self.assertEqual(qs[0]["unresolved_questions"], ["Who reviews the RFC?"])

        # Re-saving must not duplicate action items
        self.store.save_summary(m.id, make_summary())
        self.assertEqual(len(self.store.get_action_items(meeting_id=m.id)), 1)


class TestSummaryParsing(unittest.TestCase):
    GOOD = {
        "title": "T", "summary": "S", "key_decisions": ["d"],
        "action_items": [{"task": "t", "owner": None, "due": None,
                          "priority": None, "status": "open"}],
        "risks_and_blockers": [], "unresolved_questions": ["q"],
    }

    def test_extract_json_plain_fenced_and_prose(self):
        blob = json.dumps(self.GOOD)
        self.assertEqual(extract_json(blob)["title"], "T")
        self.assertEqual(extract_json(f"```json\n{blob}\n```")["title"], "T")
        self.assertEqual(extract_json(f"Here you go:\n{blob}\nDone.")["title"], "T")
        with self.assertRaises(ValueError):
            extract_json("no json here")

    def test_validation(self):
        self.assertEqual(validate_summary_dict(self.GOOD), [])
        bad = dict(self.GOOD)
        del bad["key_decisions"]
        bad["action_items"] = [{"owner": "x"}]  # missing task
        errors = validate_summary_dict(bad)
        self.assertIn("missing key: key_decisions", errors)
        self.assertTrue(any("missing 'task'" in e for e in errors))

    def test_summary_from_dict_handles_nulls(self):
        s = summary_from_dict(self.GOOD, transcript="tr")
        self.assertEqual(s.title, "T")
        self.assertEqual(s.action_items[0]["task"], "t")
        self.assertEqual(s.transcript, "tr")
        self.assertEqual(s.unresolved_questions, ["q"])


class TestOrcaSummarizer(unittest.TestCase):
    """OrcaSummarizer with the orca CLI mocked at the subprocess layer."""

    def _mk(self, replies):
        """replies: list of dicts returned by successive _run calls after init."""
        with patch.object(OrcaSummarizer, "_run", return_value={"result": {"agents": []}}):
            s = OrcaSummarizer(cli="orca", agent="claude", timeout=5)
        s.POLL_INTERVAL = 0
        self._calls = []
        it = iter(replies)

        def fake_run(cmd, timeout):
            self._calls.append(cmd)
            return next(it)

        s._run = fake_run
        return s

    def test_summarize_launch_poll_parse(self):
        launch = {"result": {"outcome": {"sessionId": "sess1"}}}
        working = {"result": {"state": "working", "entries": []}}
        done = {"result": {"state": "done", "entries": [
            {"kind": "message", "role": "user", "text": "prompt"},
            {"kind": "message", "role": "assistant",
             "text": json.dumps(TestSummaryParsing.GOOD)},
        ]}}
        s = self._mk([launch, working, done])
        summary = s.summarize("[00:01] hello", "Calendar Title",
                              transcript_path=__file__)
        self.assertEqual(summary.title, "T")
        self.assertEqual(self._calls[0][:3], ["orca", "agent", "launch"])
        self.assertIn("read", self._calls[1])

    def test_summarize_rejects_invalid_schema(self):
        launch = {"result": {"outcome": {"sessionId": "sess1"}}}
        done = {"result": {"state": "done", "entries": [
            {"kind": "message", "role": "assistant", "text": '{"title": "only"}'},
        ]}}
        s = self._mk([launch, done])
        with self.assertRaises(ValueError):
            s.summarize("[00:01] hello", "T", transcript_path=__file__)


class _FakeNotionClient:
    """In-memory stand-in for notion_client.Client (pages + block children)."""

    PAGE_SIZE = 100  # Notion children.list page size

    def __init__(self):
        import types
        self.create_calls = 0
        self._pages = {}    # page_id -> dict
        self._children = {} # block_id -> list[block dict]
        self._next = 0

        self.pages = types.SimpleNamespace(create=self._page_create,
                                           retrieve=self._page_retrieve)
        self.blocks = types.SimpleNamespace(
            children=types.SimpleNamespace(append=self._append, list=self._list))

    def _new_id(self, prefix):
        self._next += 1
        return f"{prefix}-{self._next}"

    def _page_create(self, parent=None, properties=None, children=None):
        self.create_calls += 1
        pid = self._new_id("page")
        self._pages[pid] = {"id": pid, "url": f"https://notion.so/{pid}", "archived": False}
        self._children[pid] = []
        if children:
            self._append(block_id=pid, children=children)
        return self._pages[pid]

    def _page_retrieve(self, page_id=None):
        if page_id not in self._pages:
            raise KeyError(f"no page {page_id}")
        return self._pages[page_id]

    def _append(self, block_id=None, children=None):
        stored = []
        for block in children:
            b = dict(block)
            b["id"] = self._new_id("blk")
            self._children.setdefault(b["id"], [])
            self._children.setdefault(block_id, []).append(b)
            stored.append(b)
        return {"results": stored}

    def _list(self, block_id=None, start_cursor=None):
        kids = self._children.get(block_id, [])
        start = int(start_cursor or 0)
        page = kids[start:start + self.PAGE_SIZE]
        has_more = start + self.PAGE_SIZE < len(kids)
        return {"results": page, "has_more": has_more,
                "next_cursor": str(start + self.PAGE_SIZE) if has_more else None}


class TestNotionPusher(unittest.TestCase):
    def setUp(self):
        import notion_pusher
        from notion_pusher import NotionPusher
        patch.object(notion_pusher.time, "sleep", lambda s: None).start()
        self.addCleanup(patch.stopall)
        self.fake = _FakeNotionClient()
        self.pusher = NotionPusher(client=self.fake)

    def _page(self):
        pid, url = self.pusher.ensure_page(
            make_summary(), platform="zoom", meeting_id="m1",
            attendees=["a@x.com"], duration_minutes=65)
        return pid, url

    def test_ensure_page_creates_then_reuses(self):
        pid, url = self._page()
        self.assertEqual(self.fake.create_calls, 1)
        pid2, _ = self.pusher.ensure_page(make_summary(), meeting_id="m1", page_id=pid)
        self.assertEqual(pid2, pid)
        self.assertEqual(self.fake.create_calls, 1)  # no duplicate

    def test_long_transcript_not_truncated(self):
        # 205 chunks = 410K chars; the old code truncated at 100 blocks
        pid, _ = self._page()
        transcript = "x" * (205 * 2000)
        n = self.pusher.publish_transcript(pid, transcript)
        self.assertEqual(n, 205)
        self.assertTrue(self.pusher.verify(pid, transcript))

    def test_partial_upload_resumes_without_duplicates(self):
        pid, _ = self._page()
        transcript = "y" * (150 * 2000)
        # Simulate a crash: toggle + only 40 chunks uploaded
        from notion_pusher import _chunk_transcript
        resp = self.fake._append(block_id=pid, children=[{
            "object": "block", "type": "toggle",
            "toggle": {"rich_text": [{"type": "text", "text": {"content": "Full transcript"}}]},
        }])
        toggle_id = resp["results"][0]["id"]
        self.fake._append(block_id=toggle_id, children=[
            {"object": "block", "type": "paragraph",
             "paragraph": {"rich_text": [{"type": "text", "text": {"content": c}}]}}
            for c in _chunk_transcript(transcript)[:40]
        ])

        n = self.pusher.publish_transcript(pid, transcript)
        self.assertEqual(n, 150)
        self.assertEqual(len(self.fake._children[toggle_id]), 150)  # not 190
        self.assertTrue(self.pusher.verify(pid, transcript))

    def test_verify_fails_on_incomplete_transcript(self):
        pid, _ = self._page()
        self.pusher.publish_transcript(pid, "z" * 2000)
        self.assertFalse(self.pusher.verify(pid, "z" * 6000))  # expects 3 chunks

    def test_blocks_mark_unspecified_owner_and_deadline(self):
        summary = make_summary(action_items=[{"task": "Do thing"}])
        blocks = self.pusher._build_blocks(summary, platform="zoom", attendees=None)
        text = json.dumps(blocks)
        self.assertIn("owner: Not specified", text)
        self.assertIn("due: Not specified", text)
        self.assertIn("Attendees: Not specified", text)
        self.assertIn("Meeting information", text)


class _StubRecorder:
    def __init__(self):
        self.is_recording = False
        self.recorded_files = []
        self.started = []

    def start(self, meeting_id):
        self.started.append(meeting_id)
        self.is_recording = True

    def stop(self):
        self.is_recording = False
        return self.recorded_files

    def merge_chunks(self):
        return None


class _StubNotion:
    """Mirrors NotionPusher's two-phase API."""

    def __init__(self):
        self.created = []       # meeting_ids that triggered a page create
        self.transcripts = []   # page_ids that received a transcript
        self.fail_create = False
        self.fail_verify = False

    def ensure_page(self, summary, platform="unknown", meeting_date=None,
                    duration_minutes=None, attendees=None, meeting_id="",
                    page_id=None):
        if self.fail_create:
            raise RuntimeError("notion down")
        if page_id:
            return page_id, "https://notion.so/ok"
        self.created.append(meeting_id)
        return f"pg-{len(self.created)}", "https://notion.so/ok"

    def publish_transcript(self, page_id, transcript):
        self.transcripts.append(page_id)
        return 1

    def verify(self, page_id, transcript):
        return not self.fail_verify


class _StubSummarizer:
    def __init__(self):
        self.calls = 0

    def summarize(self, transcript, title="", transcript_path=None):
        self.calls += 1
        return make_summary(transcript=transcript)


class TestAgentPipeline(unittest.TestCase):
    def setUp(self):
        from main import MeetingAgent
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MeetingAgent()
        self.agent.store = MeetingStore(db_path=str(Path(self.tmp.name) / "t.db"))
        self.agent.recorder = _StubRecorder()
        self.agent.notion = _StubNotion()
        self.agent.summarizer = _StubSummarizer()

    def tearDown(self):
        self.agent.store.close()
        self.tmp.cleanup()

    def test_silence_stop_processes_instead_of_rerecording(self):
        """Regression for the confirmed data-loss bug: recorder auto-stops on
        silence while the meeting is still active on the calendar. The old loop
        restarted recording (wiping recorded_files); it must process instead."""
        m = make_meeting()
        self.agent.active_meeting = m
        self.agent.recorder.is_recording = False  # silence auto-stop happened
        processed = []
        self.agent._process_recording = lambda mtg: processed.append(mtg.id)

        self.agent._tick([m])  # meeting still active on calendar

        self.assertEqual(processed, [m.id])
        self.assertEqual(self.agent.recorder.started, [])  # no re-record
        self.assertIsNone(self.agent.active_meeting)

        # Next tick: meeting is in _processed_meetings → nothing starts
        self.agent._tick([m])
        self.assertEqual(self.agent.recorder.started, [])

    def test_process_stored_meeting_full_run_and_idempotency(self):
        m = make_meeting()
        self.agent.store.upsert_meeting(m, status="recorded")
        self.agent.store.set_transcript(m.id, "[00:01] hello", "")

        self.assertTrue(self.agent.process_stored_meeting(m.id))
        row = self.agent.store.get_meeting(m.id)
        self.assertEqual(row["status"], "published")
        self.assertEqual(self.agent.summarizer.calls, 1)
        self.assertEqual(len(self.agent.notion.created), 1)
        self.assertEqual(len(self.agent.notion.transcripts), 1)
        self.assertTrue(row["notion_page_id"])

        # Re-running must not duplicate Notion pages or summaries
        self.assertTrue(self.agent.process_stored_meeting(m.id))
        self.assertEqual(self.agent.summarizer.calls, 1)
        self.assertEqual(len(self.agent.notion.created), 1)
        self.assertEqual(len(self.agent.notion.transcripts), 1)

    def test_notion_failure_keeps_local_data_and_is_retryable(self):
        m = make_meeting()
        self.agent.store.upsert_meeting(m, status="recorded")
        self.agent.store.set_transcript(m.id, "[00:01] hello", "")
        self.agent.notion.fail_create = True  # simulate Notion outage

        self.assertFalse(self.agent.process_stored_meeting(m.id))
        row = self.agent.store.get_meeting(m.id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("notion", row["error"])
        self.assertTrue(row["summary_json"])  # summary persisted locally

        # Retry after Notion recovers: summary is reused, only publish runs
        self.agent.notion.fail_create = False
        self.assertTrue(self.agent.process_stored_meeting(m.id))
        self.assertEqual(self.agent.summarizer.calls, 1)  # not re-summarized
        self.assertEqual(self.agent.store.get_meeting(m.id)["status"], "published")

    def test_verify_failure_recovers_on_same_page(self):
        """Partial publish: page created but verification fails (e.g. crash
        mid-transcript). Retry must reuse the SAME page, never duplicate."""
        m = make_meeting()
        self.agent.store.upsert_meeting(m, status="recorded")
        self.agent.store.set_transcript(m.id, "[00:01] hello", "")
        self.agent.notion.fail_verify = True

        self.assertFalse(self.agent.process_stored_meeting(m.id))
        row = self.agent.store.get_meeting(m.id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("verification", row["error"])
        self.assertTrue(row["notion_page_id"])  # page recorded before failure
        self.assertEqual(len(self.agent.notion.created), 1)

        self.agent.notion.fail_verify = False
        self.assertTrue(self.agent.process_stored_meeting(m.id))
        # No second page created: the stored page_id was reused
        self.assertEqual(len(self.agent.notion.created), 1)
        self.assertEqual(self.agent.store.get_meeting(m.id)["status"], "published")

    def test_summarization_failure_marks_failed(self):
        m = make_meeting()
        self.agent.store.upsert_meeting(m, status="recorded")
        self.agent.store.set_transcript(m.id, "[00:01] hello", "")

        def boom(*a, **k):
            raise TimeoutError("orca timed out")
        self.agent.summarizer.summarize = boom

        self.assertFalse(self.agent.process_stored_meeting(m.id))
        row = self.agent.store.get_meeting(m.id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("summarization", row["error"])
        self.assertEqual(len(self.agent.notion.created), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
