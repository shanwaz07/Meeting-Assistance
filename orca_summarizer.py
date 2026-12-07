"""
Orca Summarizer — generates structured meeting intelligence via the Claude
agent inside the Orca IDE harness. No Anthropic or OpenAI API key needed:
it reuses the Orca harness's own agent authentication.

Mechanism (validated against the Orca CLI):
  1. Write the transcript to a file inside the project (Windows argv limit
     makes passing the transcript inline impossible for real meetings).
  2. `orca agent launch --agent claude --prompt <instructions> --json`
     The prompt tells the agent to read the transcript file and reply with
     ONLY a JSON object matching our schema.
  3. Poll `orca agent read orca_session_id:<id> --json` until state == "done".
  4. Parse + validate the last assistant message as JSON.

Requires the Orca desktop app to be running on this machine with the
`claude` agent installed (`orca agent installed --json`).
"""

import json
import logging
import subprocess
import time
from pathlib import Path

from config import config
from transcriber import MeetingSummary

logger = logging.getLogger(__name__)

SUMMARY_PROMPT = """You are a professional executive assistant and meeting analyst.
Read the meeting transcript file at: {transcript_path}
(If the file is missing, say so in the error field below.)

Then reply with ONLY a JSON object — no markdown fences, no prose — with exactly these keys:
{{"title": string, "summary": string (2-4 paragraph executive summary: purpose, discussion, outcomes),
"key_decisions": [string (decision + rationale when stated)],
"action_items": [{{"task": string, "owner": string|null, "due": string|null, "priority": "high"|"medium"|"low"|null, "status": "open"|"completed"|"blocked"|"unknown"}}],
"attendees_mentioned": [string], "topics_discussed": [string],
"discussion_topics": [{{"topic": string, "details": string}}],
"risks_and_blockers": [string], "unresolved_questions": [string],
"follow_up": [string (next steps grounded in the discussion)],
"follow_up_date": string (next meeting date if stated, else ""),
"sentiment": "positive"|"neutral"|"tense"|"mixed",
"key_quotes": [string (max 5, format: "quote" — speaker, attribute speaker only when reliable)]}}

Rules: Never invent attendees, owners, deadlines, decisions, or commitments.
Use null for unknown owner/due/priority. Distinguish explicit statements from
inferred context. Include implied action items ("I'll send that over").
Calendar title of this meeting: {meeting_title}
Answer directly; do not use tools other than reading the transcript file."""

REQUIRED_KEYS = {
    "title": str, "summary": str, "key_decisions": list, "action_items": list,
    "risks_and_blockers": list, "unresolved_questions": list,
}


def validate_summary_dict(data: dict) -> list[str]:
    """Return a list of schema violations (empty = valid)."""
    errors = []
    if not isinstance(data, dict):
        return ["response is not a JSON object"]
    for key, typ in REQUIRED_KEYS.items():
        if key not in data:
            errors.append(f"missing key: {key}")
        elif not isinstance(data[key], typ):
            errors.append(f"wrong type for {key}: expected {typ.__name__}")
    for i, item in enumerate(data.get("action_items", [])):
        if not isinstance(item, dict) or not item.get("task"):
            errors.append(f"action_items[{i}] missing 'task'")
    return errors


def extract_json(text: str) -> dict:
    """Parse a JSON object out of an agent reply (tolerates fences/prose)."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in agent reply")
    return json.loads(text[start:end + 1])


def summary_from_dict(data: dict, transcript: str = "") -> MeetingSummary:
    """Build a MeetingSummary from a validated response dict."""
    def _strs(key):
        return [str(x) for x in data.get(key) or [] if x]

    return MeetingSummary(
        title=str(data.get("title") or ""),
        summary=str(data.get("summary") or ""),
        key_decisions=_strs("key_decisions"),
        action_items=[i for i in data.get("action_items") or [] if isinstance(i, dict)],
        attendees_mentioned=_strs("attendees_mentioned"),
        topics_discussed=_strs("topics_discussed"),
        discussion_topics=[t for t in data.get("discussion_topics") or [] if isinstance(t, dict)],
        risks_and_blockers=_strs("risks_and_blockers"),
        unresolved_questions=_strs("unresolved_questions"),
        follow_up=_strs("follow_up"),
        follow_up_date=str(data.get("follow_up_date") or ""),
        sentiment=str(data.get("sentiment") or ""),
        key_quotes=[q if isinstance(q, str) else json.dumps(q) for q in data.get("key_quotes") or []],
        transcript=transcript,
    )


class OrcaSummarizer:
    """Summarizes transcripts through the Orca harness's Claude agent."""

    POLL_INTERVAL = 10  # seconds between agent read polls

    def __init__(self, cli: str | None = None, agent: str | None = None,
                 timeout: int | None = None):
        self.cli = cli or config.ORCA_CLI
        self.agent = agent or config.ORCA_AGENT
        self.timeout = timeout or config.ORCA_TIMEOUT
        # Fail fast if the CLI isn't available / Orca isn't running
        self._run([self.cli, "agent", "installed", "--json"], timeout=30)
        logger.info(f"OrcaSummarizer ready (cli={self.cli}, agent={self.agent})")

    @staticmethod
    def _run(cmd: list[str], timeout: int) -> dict:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"orca command failed: {' '.join(cmd[:3])}: {proc.stderr.strip()[:500]}")
        return json.loads(proc.stdout)

    def summarize(self, transcript: str, meeting_title: str = "",
                  transcript_path: str | Path | None = None) -> MeetingSummary:
        """Generate a structured summary. Raises on failure (caller handles retry)."""
        if not transcript.strip():
            logger.warning("Empty transcript, skipping summarization")
            return MeetingSummary(title=meeting_title, transcript="(empty)")

        # The agent reads the transcript from a file (argv is size-limited,
        # especially on Windows), so make sure one exists.
        if transcript_path is None:
            config.TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
            transcript_path = config.TRANSCRIPTS_DIR / f"_tmp_{int(time.time())}.txt"
            Path(transcript_path).write_text(transcript, encoding="utf-8")
        transcript_path = Path(transcript_path).absolute()

        prompt = SUMMARY_PROMPT.format(
            transcript_path=transcript_path,
            meeting_title=meeting_title or "Unknown",
        )

        launch = self._run(
            [self.cli, "agent", "launch", "--agent", self.agent, "--prompt", prompt, "--json"],
            timeout=120,
        )
        session_id = launch["result"]["outcome"]["sessionId"]
        logger.info(f"Orca Claude agent launched (session {session_id}); waiting for summary...")

        reply = self._wait_for_reply(session_id)
        data = extract_json(reply)
        errors = validate_summary_dict(data)
        if errors:
            raise ValueError(f"Agent reply failed schema validation: {errors}")

        summary = summary_from_dict(data, transcript=transcript)
        logger.info(
            f"Orca summary generated: {len(summary.action_items)} action items, "
            f"{len(summary.key_decisions)} decisions"
        )
        return summary

    def _wait_for_reply(self, session_id: str) -> str:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            read = self._run(
                [self.cli, "agent", "read", f"orca_session_id:{session_id}", "--json"],
                timeout=60,
            )
            result = read.get("result", {})
            assistant = [e.get("text", "") for e in result.get("entries", [])
                         if e.get("kind") == "message" and e.get("role") == "assistant"]
            if result.get("state") == "done" and assistant:
                return assistant[-1]
            time.sleep(self.POLL_INTERVAL)
        raise TimeoutError(f"Orca agent did not finish within {self.timeout}s (session {session_id})")
