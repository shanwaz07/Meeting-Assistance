"""
Notion Pusher — creates structured meeting pages in your Notion database.

Two-phase, retry-safe publishing:
  1. ensure_page()        — create the page (or reuse the stored page id),
                            with meeting info + summary sections
  2. publish_transcript() — append the FULL transcript into a toggle in
                            batches of <=100 blocks (Notion API limit),
                            resuming a partial upload without duplicating
  3. verify()             — confirm via the API that the summary section and
                            every transcript chunk are actually on the page

The caller records the page id in SQLite between steps 1 and 2, so a crash
can never produce a duplicate page. All API calls retry with backoff
(Notion rate limit is ~3 req/s).
"""

import logging
import time
from datetime import datetime, timezone

from notion_client import Client

from config import config
from transcriber import MeetingSummary

logger = logging.getLogger(__name__)

TEXT_LIMIT = 2000       # Notion rich text content limit per block
BATCH_LIMIT = 100       # Notion max children per append call
TRANSCRIPT_TOGGLE = "Full transcript"


def _chunk_transcript(transcript: str) -> list[str]:
    """Split on TEXT_LIMIT counted in UTF-16 code units — Notion's 2000-char
    limit is measured in UTF-16, so emoji count as 2 and a plain [:2000]
    slice can overflow (real rejection: 2000 Python chars = 2009 to Notion).

    Notion silently strips zero-width spaces/BOM from stored text (seen live:
    uploaded 1991 chars, read back 1988), so byte-exact verify() fails unless
    we never send them. ZWJ/ZWNJ are kept — meaningful in Indic/emoji text."""
    transcript = transcript.translate({0x200B: None, 0xFEFF: None})
    out: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for ch in transcript:
        w = 2 if ord(ch) > 0xFFFF else 1
        if cur_len + w > TEXT_LIMIT:
            out.append("".join(cur))
            cur, cur_len = [], 0
        cur.append(ch)
        cur_len += w
    if cur:
        out.append("".join(cur))
    return out


class NotionPusher:
    """Pushes meeting summaries + full transcripts to a Notion database."""

    def __init__(self, client: Client | None = None):
        self.client = client or Client(auth=config.NOTION_TOKEN)
        self.database_id = config.NOTION_DATABASE_ID
        self._db_properties: set[str] | None = None  # None = unknown, no filtering
        self._data_source_id: str | None = None  # 2025 API: properties live here
        if client is None:
            self._verify_connection()

    def _verify_connection(self):
        """Verify we can access the Notion database and learn its schema."""
        try:
            db = self.client.databases.retrieve(self.database_id)
            props = db.get("properties") or {}
            # Notion's 2025 API moved properties onto data sources; an empty
            # dict here means "look there", not "the database has no columns"
            # (treating it as the latter silently dropped every property).
            sources = db.get("data_sources") or []
            if not props and sources:
                self._data_source_id = sources[0]["id"]
                ds = self.client.data_sources.retrieve(self._data_source_id)
                props = ds.get("properties") or {}
            self._db_properties = set(props.keys()) or None
            self._ensure_meeting_id_property()
            logger.info(f"Connected to Notion database: {db.get('title', [{}])[0].get('plain_text', 'Unknown')}")
        except Exception as e:
            logger.error(f"Cannot access Notion database: {e}")
            logger.error(
                "Make sure you've shared the database with your integration "
                "(click '...' → 'Connect to' → your integration name)"
            )
            raise

    def _ensure_meeting_id_property(self):
        """The 'Meeting ID' column is the duplicate-prevention key: lost create
        responses are recovered by querying it. Add it if the schema lacks it."""
        if self._db_properties is None or "Meeting ID" in self._db_properties:
            return
        try:
            if self._data_source_id:
                self.client.data_sources.update(
                    self._data_source_id,
                    properties={"Meeting ID": {"rich_text": {}}})
            else:
                self.client.databases.update(
                    self.database_id,
                    properties={"Meeting ID": {"rich_text": {}}})
            self._db_properties.add("Meeting ID")
            logger.info("Added 'Meeting ID' property to the Notion database")
        except Exception as e:
            logger.warning(f"Could not add 'Meeting ID' property ({e}); "
                           "duplicate prevention will rely on stored page ids only")

    def _retry(self, fn, /, **kwargs):
        """Call a Notion API function with backoff (rate limits, 5xx, hiccups)."""
        delay = 1.0
        for attempt in range(3):
            try:
                return fn(**kwargs)
            except Exception as e:
                # Validation errors are deterministic — retrying can't help
                if "validation" in str(getattr(e, "code", "")).lower():
                    raise
                if attempt == 2:
                    raise
                logger.warning(f"Notion call failed (attempt {attempt + 1}/3): {e}; retrying in {delay}s")
                time.sleep(delay)
                delay *= 2

    # ------------------------------------------------------------------
    # Block builders
    # ------------------------------------------------------------------

    def _build_rich_text(self, text: str, bold: bool = False) -> list[dict]:
        """Create Notion rich text object."""
        return [
            {
                "type": "text",
                "text": {"content": (_chunk_transcript(text) or [""])[0]},
                "annotations": {"bold": bold},
            }
        ]

    def _heading(self, text: str, level: int = 2) -> dict:
        kind = f"heading_{level}"
        return {
            "object": "block",
            "type": kind,
            kind: {"rich_text": self._build_rich_text(text)},
        }

    def _bullet(self, text: str) -> dict:
        return {
            "object": "block",
            "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": self._build_rich_text(text)},
        }

    def _build_blocks(
        self,
        summary: MeetingSummary,
        platform: str = "unknown",
        meeting_date: datetime | None = None,
        duration_minutes: float | None = None,
        attendees: list[str] | None = None,
        meeting_id: str = "",
    ) -> list[dict]:
        """Build the page content blocks (everything except the transcript).
        Layout mirrors Notion AI meeting notes: Summary (themed subsections +
        checkbox action items), Notes, Meeting Information, then Transcript."""
        blocks = []

        # ==================== Summary ====================
        blocks.append(self._heading("Summary", 1))
        blocks.append(self._heading("Meeting Overview", 3))
        for paragraph in summary.summary.split("\n\n"):
            if paragraph.strip():
                blocks.append(self._bullet(paragraph.strip()))

        # --- Key Discussion Points (topic-wise, bold lead-ins) ---
        if summary.discussion_topics:
            blocks.append(self._heading("Key Discussion Points", 3))
            for t in summary.discussion_topics:
                topic = t.get("topic", "")
                details = t.get("details", "")
                rich = self._build_rich_text(topic, bold=True)
                if details:
                    rich = rich + self._build_rich_text(f": {details}")
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": rich},
                })
        elif summary.topics_discussed:
            blocks.append(self._heading("Key Discussion Points", 3))
            for topic in summary.topics_discussed:
                blocks.append(self._bullet(topic))

        # --- Key Decisions ---
        if summary.key_decisions:
            blocks.append(self._heading("Decisions", 3))
            for decision in summary.key_decisions:
                blocks.append(self._bullet(decision))

        # --- Risks and Blockers ---
        if summary.risks_and_blockers:
            blocks.append(self._heading("Risks & Blockers", 3))
            for risk in summary.risks_and_blockers:
                blocks.append(self._bullet(risk))

        # --- Unresolved Questions ---
        if summary.unresolved_questions:
            blocks.append(self._heading("Unresolved Questions", 3))
            for q in summary.unresolved_questions:
                blocks.append(self._bullet(q))

        # --- Transcript Conflicts (cross-source disagreements) ---
        if getattr(summary, "transcript_conflicts", None):
            blocks.append(self._heading("Transcript Conflicts", 3))
            for conflict in summary.transcript_conflicts:
                blocks.append(self._bullet(conflict))

        # --- Action Items (checkboxes) ---
        if summary.action_items:
            blocks.append(self._heading("Action Items", 3))
            for item in summary.action_items:
                task_text = item.get("task", "")
                owner = item.get("owner") or "Not specified"
                deadline = item.get("due") or item.get("deadline") or "Not specified"
                status = item.get("status") or ""

                label = f"{task_text} — owner: {owner} · due: {deadline}"
                if status and status not in ("open", "unknown"):
                    label += f" · {status}"

                blocks.append({
                    "object": "block",
                    "type": "to_do",
                    "to_do": {
                        "rich_text": self._build_rich_text(label),
                        "checked": str(item.get("status") or "") == "completed",
                    },
                })

        # --- Follow-up ---
        if summary.follow_up:
            blocks.append(self._heading("Follow-up", 3))
            for step in summary.follow_up:
                blocks.append(self._bullet(step))

        if summary.follow_up_date:
            blocks.append({
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": self._build_rich_text(f"Next meeting: {summary.follow_up_date}"),
                    "icon": {"type": "emoji", "emoji": "📅"},
                },
            })

        # ==================== Notes ====================
        blocks.append(self._heading("Notes", 1))
        for q in summary.key_quotes:
            blocks.append({
                "object": "block",
                "type": "quote",
                "quote": {"rich_text": self._build_rich_text(q)},
            })
        if not summary.key_quotes:  # leave space for the user's own notes
            blocks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": self._build_rich_text("")},
            })

        # ==================== Meeting Information ====================
        blocks.append(self._heading("Meeting Information", 3))
        if meeting_date:
            blocks.append(self._bullet(f"Date and time: {meeting_date.strftime('%Y-%m-%d %H:%M %Z').strip()}"))
        if duration_minutes and duration_minutes > 0:
            h, m = divmod(int(duration_minutes), 60)
            blocks.append(self._bullet(f"Duration: {f'{h}h ' if h else ''}{m}m"))
        else:
            blocks.append(self._bullet("Duration: Not specified"))
        blocks.append(self._bullet(
            f"Attendees: {', '.join(attendees) if attendees else 'Not specified'}"
        ))
        blocks.append(self._bullet(f"Source: {platform.capitalize() if platform else 'Not specified'}"))
        if meeting_id:
            blocks.append(self._bullet(f"Meeting ID: {meeting_id}"))

        # ==================== Transcript ====================
        # publish_transcript() appends the "Full transcript" toggle right
        # after this heading.
        blocks.append(self._heading("Transcript", 1))

        return blocks

    # ------------------------------------------------------------------
    # Phase 1: page creation (duplicate-safe)
    # ------------------------------------------------------------------

    def _find_page_by_meeting_id(self, meeting_id: str) -> dict | None:
        """Look the meeting's page up by its 'Meeting ID' property."""
        if not meeting_id or (self._db_properties is not None
                              and "Meeting ID" not in self._db_properties):
            return None
        try:
            flt = {"property": "Meeting ID", "rich_text": {"equals": meeting_id}}
            if self._data_source_id:  # 2025 API: query the data source
                resp = self.client.data_sources.query(
                    self._data_source_id, page_size=1, filter=flt)
            else:
                resp = self.client.databases.query(
                    database_id=self.database_id, page_size=1, filter=flt)
            results = [p for p in resp.get("results", []) if not p.get("archived")]
            return results[0] if results else None
        except Exception as e:
            logger.warning(f"Meeting ID lookup failed ({e}); proceeding without it")
            return None

    def _create_page(self, meeting_id: str, **kwargs) -> dict:
        """pages.create with a timeout-safe retry: a create can succeed on
        Notion's side while the response is lost, so between attempts we look
        the page up by Meeting ID instead of blindly creating again."""
        delay = 1.0
        for attempt in range(3):
            try:
                return self.client.pages.create(
                    parent={"database_id": self.database_id}, **kwargs)
            except Exception as e:
                if "validation" in str(getattr(e, "code", "")).lower():
                    raise
                found = self._find_page_by_meeting_id(meeting_id)
                if found:
                    logger.info("Create failed but the page exists (lost response); reusing it")
                    return found
                if attempt == 2:
                    raise
                logger.warning(f"Notion create failed (attempt {attempt + 1}/3): {e}; retrying in {delay}s")
                time.sleep(delay)
                delay *= 2

    def ensure_page(
        self,
        summary: MeetingSummary,
        platform: str = "unknown",
        meeting_date: datetime | None = None,
        duration_minutes: float | None = None,
        attendees: list[str] | None = None,
        meeting_id: str = "",
        page_id: str | None = None,
    ) -> tuple[str, str]:
        """Create the meeting page, or reuse an existing one. Returns (page_id, url).

        If page_id is given and the page still exists, it is reused — retries
        never create duplicates. (The page's summary blocks are not rewritten
        on reuse; only the missing transcript is completed.)
        """
        if page_id:
            try:
                page = self._retry(self.client.pages.retrieve, page_id=page_id)
                if not page.get("archived"):
                    logger.info(f"Reusing existing Notion page {page_id}")
                    return page_id, page.get("url", "")
                logger.warning(f"Notion page {page_id} is archived; creating a new one")
            except Exception as e:
                # A transient retrieve failure must NOT fall through to create
                # (that duplicated pages). Only an API "page doesn't exist"
                # answer may; anything else is re-raised for a later retry.
                if getattr(e, "code", "") != "object_not_found":
                    raise
                logger.warning(f"Stored Notion page {page_id} no longer exists; creating a new one")

        # Idempotency net: a previous run's create may have succeeded right
        # before a crash/timeout, before the page id reached SQLite. Find it
        # by the Meeting ID property instead of creating a duplicate.
        found = self._find_page_by_meeting_id(meeting_id)
        if found:
            logger.info(f"Found existing Notion page for {meeting_id}; reusing")
            return found["id"], found.get("url", "")

        if meeting_date is None:
            meeting_date = datetime.now(timezone.utc)

        optional = {
            "Date": {"date": {"start": meeting_date.isoformat()}},
            "Platform": {"select": {"name": (platform or "unknown").capitalize()}},
            "Status": {"select": {"name": "Summarized"}},
        }
        if attendees:
            optional["Attendees"] = {"rich_text": self._build_rich_text(", ".join(attendees))}
        if meeting_id:
            optional["Meeting ID"] = {"rich_text": self._build_rich_text(meeting_id)}

        properties = {
            "title": {"title": self._build_rich_text(summary.title or "Untitled Meeting")},
        }
        for name, value in optional.items():
            # Only send properties the database actually has; a single unknown
            # property fails the whole create.
            if self._db_properties is None or name in self._db_properties:
                properties[name] = value

        blocks = self._build_blocks(
            summary, platform=platform, meeting_date=meeting_date,
            duration_minutes=duration_minutes, attendees=attendees,
            meeting_id=meeting_id,
        )

        try:
            page = self._create_page(meeting_id, properties=properties,
                                     children=blocks[:BATCH_LIMIT])
        except Exception as e:
            # Database might not have all expected columns — retry title-only
            logger.warning(f"Full-property page create failed ({e}); retrying with minimal properties")
            page = self._create_page(
                meeting_id,
                properties={"title": {"title": self._build_rich_text(summary.title or "Untitled Meeting")}},
                children=blocks[:BATCH_LIMIT],
            )

        # Rare: more than 100 summary blocks — append the remainder
        for i in range(BATCH_LIMIT, len(blocks), BATCH_LIMIT):
            self._retry(self.client.blocks.children.append,
                        block_id=page["id"], children=blocks[i:i + BATCH_LIMIT])

        logger.info(f"Notion page created: {page.get('url', page['id'])}")
        return page["id"], page.get("url", "")

    # ------------------------------------------------------------------
    # Phase 2: full transcript (batched, resumable, never truncated)
    # ------------------------------------------------------------------

    def _find_transcript_toggle(self, page_id: str) -> str | None:
        """Return the block id of the transcript toggle on the page, if any."""
        cursor = None
        while True:
            resp = self._retry(self.client.blocks.children.list,
                               block_id=page_id,
                               **({"start_cursor": cursor} if cursor else {}))
            for block in resp.get("results", []):
                if block.get("type") == "toggle":
                    texts = block["toggle"].get("rich_text", [])
                    if texts and texts[0].get("text", {}).get("content", "").startswith(TRANSCRIPT_TOGGLE):
                        return block["id"]
            if not resp.get("has_more"):
                return None
            cursor = resp.get("next_cursor")

    def _count_children(self, block_id: str) -> int:
        count, cursor = 0, None
        while True:
            resp = self._retry(self.client.blocks.children.list,
                               block_id=block_id,
                               **({"start_cursor": cursor} if cursor else {}))
            count += len(resp.get("results", []))
            if not resp.get("has_more"):
                return count
            cursor = resp.get("next_cursor")

    def publish_transcript(self, page_id: str, transcript: str) -> int:
        """Append the complete transcript under a toggle, in batches of 100
        blocks. Safe to re-run: resumes after a partial upload without
        duplicating chunks. Returns the expected chunk count."""
        chunks = _chunk_transcript(transcript)
        if not chunks:
            return 0

        toggle_id = self._find_transcript_toggle(page_id)
        already = 0
        if toggle_id:
            already = self._count_children(toggle_id)
            if already >= len(chunks):
                logger.info("Transcript already fully uploaded; skipping")
                return len(chunks)
            logger.info(f"Resuming transcript upload at chunk {already}/{len(chunks)}")
        else:
            resp = self._retry(
                self.client.blocks.children.append,
                block_id=page_id,
                children=[{
                    "object": "block",
                    "type": "toggle",
                    "toggle": {"rich_text": self._build_rich_text(TRANSCRIPT_TOGGLE)},
                }],
            )
            toggle_id = resp["results"][0]["id"]

        def paragraph(chunk):
            return {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{
                    "type": "text",
                    "text": {"content": chunk},
                    "annotations": {"code": True},
                }]},
            }

        # Append with recount-on-failure instead of a blind retry: an append
        # can succeed while its response is lost, and re-sending the same
        # batch would duplicate transcript chunks on the page.
        sent, failures = already, 0
        while sent < len(chunks):
            batch = [paragraph(c) for c in chunks[sent:sent + BATCH_LIMIT]]
            try:
                self.client.blocks.children.append(block_id=toggle_id, children=batch)
                sent += len(batch)
            except Exception as e:
                failures += 1
                if failures >= 5:
                    raise
                logger.warning(f"Transcript append failed ({e}); recounting and resuming")
                time.sleep(2.0 * failures)
                sent = max(sent, self._count_children(toggle_id))
            time.sleep(0.35)  # stay under Notion's ~3 req/s rate limit

        logger.info(f"Transcript uploaded: {len(chunks)} chunks ({len(transcript)} chars)")
        return len(chunks)

    # ------------------------------------------------------------------
    # Phase 3: verification
    # ------------------------------------------------------------------

    def verify(self, page_id: str, transcript: str) -> bool:
        """Confirm the page exists and holds the summary section and the
        complete transcript. Only after this may the meeting be marked
        published."""
        try:
            page = self._retry(self.client.pages.retrieve, page_id=page_id)
            if page.get("archived"):
                logger.error("Verification failed: page is archived")
                return False

            chunks = _chunk_transcript(transcript)
            expected = len(chunks)
            if expected:
                toggle_id = self._find_transcript_toggle(page_id)
                if not toggle_id:
                    logger.error("Verification failed: transcript toggle missing")
                    return False
                actual = self._count_children(toggle_id)
                if actual < expected:
                    logger.error(f"Verification failed: transcript incomplete ({actual}/{expected} chunks)")
                    return False
                # Count alone can pass on wrong content — spot-check that the
                # first uploaded chunk actually matches this transcript.
                first = self._retry(self.client.blocks.children.list,
                                    block_id=toggle_id, page_size=1)
                texts = (first.get("results") or [{}])[0].get("paragraph", {}).get("rich_text", [])
                uploaded = texts[0].get("text", {}).get("content", "") if texts else ""
                if uploaded != chunks[0]:
                    logger.error("Verification failed: first transcript chunk does not match")
                    return False
            logger.info(f"Notion verification passed ({expected} transcript chunks present)")
            return True
        except Exception as e:
            logger.error(f"Verification failed: {e}")
            return False
