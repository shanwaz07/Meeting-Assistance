"""
Meeting Store — local SQLite database for meeting history and search.

Stores meeting metadata, transcripts, summaries, and action items
with full-text search support via FTS5.

Processing states (status column):
  recorded → transcribing → transcribed → summarizing → summarized
  → publishing → published | failed
Each pipeline stage persists its output before the next stage runs, so a
failure can be retried from the last good stage (see MeetingAgent.process_stored_meeting).
"""

import json
import logging
import sqlite3

logger = logging.getLogger(__name__)

# Columns added after the initial release; applied via ALTER TABLE for old DBs
_MIGRATIONS = [
    "ALTER TABLE meetings ADD COLUMN status TEXT DEFAULT ''",
    "ALTER TABLE meetings ADD COLUMN error TEXT DEFAULT ''",
    "ALTER TABLE meetings ADD COLUMN audio_files TEXT DEFAULT '[]'",
    "ALTER TABLE meetings ADD COLUMN transcript_path TEXT DEFAULT ''",
    "ALTER TABLE meetings ADD COLUMN summary_json TEXT DEFAULT ''",
    "ALTER TABLE meetings ADD COLUMN unresolved_questions TEXT DEFAULT '[]'",
    "ALTER TABLE meetings ADD COLUMN risks_blockers TEXT DEFAULT '[]'",
    "ALTER TABLE meetings ADD COLUMN notion_page_id TEXT DEFAULT ''",
]


class MeetingStore:
    """SQLite-backed storage for meeting history with full-text search."""

    def __init__(self, db_path: str = "meetings.db"):
        self.db_path = db_path
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._create_tables()
        logger.info(f"Meeting store ready: {db_path}")

    def _create_tables(self):
        """Create tables if they don't exist."""
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS meetings (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                summary TEXT DEFAULT '',
                platform TEXT DEFAULT 'unknown',
                meeting_url TEXT DEFAULT '',
                organizer TEXT DEFAULT '',
                attendees TEXT DEFAULT '[]',
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                topics TEXT DEFAULT '[]',
                key_decisions TEXT DEFAULT '[]',
                follow_up_date TEXT DEFAULT '',
                transcript TEXT DEFAULT '',
                notion_url TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS action_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_id TEXT NOT NULL,
                task TEXT NOT NULL,
                owner TEXT DEFAULT '',
                deadline TEXT DEFAULT '',
                status TEXT DEFAULT 'open',
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (meeting_id) REFERENCES meetings(id)
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS meetings_fts USING fts5(
                title, summary, transcript, key_decisions, topics,
                content='meetings', content_rowid='rowid'
            );
        """)

        for migration in _MIGRATIONS:
            try:
                self._conn.execute(migration)
            except sqlite3.OperationalError:
                pass  # column already exists

        # External-content FTS5 must be synced via triggers, not manual
        # INSERT OR REPLACE (which leaves stale index entries behind).
        self._conn.executescript("""
            CREATE TRIGGER IF NOT EXISTS meetings_fts_ai AFTER INSERT ON meetings BEGIN
                INSERT INTO meetings_fts(rowid, title, summary, transcript, key_decisions, topics)
                VALUES (new.rowid, new.title, new.summary, new.transcript, new.key_decisions, new.topics);
            END;
            CREATE TRIGGER IF NOT EXISTS meetings_fts_ad AFTER DELETE ON meetings BEGIN
                INSERT INTO meetings_fts(meetings_fts, rowid, title, summary, transcript, key_decisions, topics)
                VALUES ('delete', old.rowid, old.title, old.summary, old.transcript, old.key_decisions, old.topics);
            END;
            CREATE TRIGGER IF NOT EXISTS meetings_fts_au AFTER UPDATE ON meetings BEGIN
                INSERT INTO meetings_fts(meetings_fts, rowid, title, summary, transcript, key_decisions, topics)
                VALUES ('delete', old.rowid, old.title, old.summary, old.transcript, old.key_decisions, old.topics);
                INSERT INTO meetings_fts(rowid, title, summary, transcript, key_decisions, topics)
                VALUES (new.rowid, new.title, new.summary, new.transcript, new.key_decisions, new.topics);
            END;
        """)
        self._conn.commit()

    # ------------------------------------------------------------------
    # Pipeline stage persistence
    # ------------------------------------------------------------------

    def upsert_meeting(self, meeting, status: str = "recorded",
                       audio_files: list | None = None) -> None:
        """Create or update the meeting row with calendar metadata.

        Uses UPSERT (not INSERT OR REPLACE) so the rowid is stable and the
        FTS index stays consistent; re-running a stage never duplicates rows.
        """
        self._conn.execute("""
            INSERT INTO meetings (id, title, platform, meeting_url, organizer,
                                  attendees, start_time, end_time, status, audio_files)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, platform=excluded.platform,
                meeting_url=excluded.meeting_url, organizer=excluded.organizer,
                attendees=excluded.attendees, start_time=excluded.start_time,
                end_time=excluded.end_time, status=excluded.status,
                audio_files=excluded.audio_files, error=''
        """, (
            meeting.id, meeting.title, meeting.platform, meeting.meeting_url,
            meeting.organizer, json.dumps(meeting.attendees),
            meeting.start.isoformat(), meeting.end.isoformat(),
            status, json.dumps([str(f) for f in (audio_files or [])]),
        ))
        self._conn.commit()

    def set_status(self, meeting_id: str, status: str, error: str = "") -> None:
        self._conn.execute(
            "UPDATE meetings SET status = ?, error = ? WHERE id = ?",
            (status, error, meeting_id),
        )
        self._conn.commit()
        if error:
            logger.warning(f"Meeting {meeting_id} → {status}: {error}")

    def set_transcript(self, meeting_id: str, transcript: str,
                       transcript_path: str = "") -> None:
        self._conn.execute(
            "UPDATE meetings SET transcript = ?, transcript_path = ?, "
            "status = 'transcribed', error = '' WHERE id = ?",
            (transcript, transcript_path, meeting_id),
        )
        self._conn.commit()

    def save_summary(self, meeting_id: str, summary) -> None:
        """Persist a MeetingSummary (structured fields + raw JSON) and action items."""
        from dataclasses import asdict

        raw = asdict(summary)
        raw.pop("transcript", None)  # stored in its own column

        self._conn.execute("""
            UPDATE meetings SET
                title = COALESCE(NULLIF(?, ''), title),
                summary = ?, topics = ?, key_decisions = ?,
                follow_up_date = ?, summary_json = ?,
                unresolved_questions = ?, risks_blockers = ?,
                status = 'summarized', error = ''
            WHERE id = ?
        """, (
            summary.title,
            summary.summary,
            json.dumps(summary.topics_discussed),
            json.dumps(summary.key_decisions),
            summary.follow_up_date,
            json.dumps(raw),
            json.dumps(summary.unresolved_questions),
            json.dumps(summary.risks_and_blockers),
            meeting_id,
        ))

        # Re-insert action items (idempotent on re-processing)
        self._conn.execute("DELETE FROM action_items WHERE meeting_id = ?", (meeting_id,))
        for item in summary.action_items:
            if not isinstance(item, dict):
                continue
            self._conn.execute("""
                INSERT INTO action_items (meeting_id, task, owner, deadline, status)
                VALUES (?, ?, ?, ?, ?)
            """, (
                meeting_id,
                str(item.get("task") or ""),
                str(item.get("owner") or ""),
                str(item.get("due") or item.get("deadline") or ""),
                str(item.get("status") or "open"),
            ))
        self._conn.commit()
        logger.info(f"Summary saved to local DB for meeting {meeting_id}")

    def set_notion_page(self, meeting_id: str, page_id: str, url: str) -> None:
        """Record the Notion page as soon as it exists (BEFORE the transcript
        upload), so a crash mid-publish can never create a duplicate page.
        Does not mark the meeting published."""
        self._conn.execute(
            "UPDATE meetings SET notion_page_id = ?, notion_url = ? WHERE id = ?",
            (page_id, url, meeting_id),
        )
        self._conn.commit()

    def set_notion_url(self, meeting_id: str, url: str) -> None:
        """Mark the meeting published (call only after verification)."""
        self._conn.execute(
            "UPDATE meetings SET notion_url = ?, status = 'published', error = '' WHERE id = ?",
            (url, meeting_id),
        )
        self._conn.commit()

    def get_incomplete(self) -> list[dict]:
        """Meetings whose pipeline didn't reach 'published' (for retry)."""
        rows = self._conn.execute("""
            SELECT * FROM meetings
            WHERE status != '' AND status != 'published'
            ORDER BY start_time DESC
        """).fetchall()
        return [self._hydrate(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    @staticmethod
    def _hydrate(meeting: dict) -> dict:
        for key in ("attendees", "topics", "key_decisions", "audio_files",
                    "unresolved_questions", "risks_blockers"):
            if key in meeting:
                try:
                    meeting[key] = json.loads(meeting[key] or "[]")
                except (json.JSONDecodeError, TypeError):
                    meeting[key] = []
        return meeting

    def get_meeting(self, meeting_id: str) -> dict | None:
        """Get full meeting record with action items."""
        row = self._conn.execute(
            "SELECT * FROM meetings WHERE id = ?", (meeting_id,)
        ).fetchone()

        if not row:
            return None

        meeting = self._hydrate(dict(row))
        items = self._conn.execute(
            "SELECT * FROM action_items WHERE meeting_id = ?", (meeting_id,)
        ).fetchall()
        meeting["action_items"] = [dict(item) for item in items]
        return meeting

    def list_meetings(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List meetings with optional filters. Returns metadata only (no transcript)."""
        query = """
            SELECT id, title, summary, platform, organizer, attendees,
                   start_time, end_time, topics, notion_url, status, error, created_at
            FROM meetings WHERE 1=1
        """
        params = []

        if start_date:
            query += " AND start_time >= ?"
            params.append(start_date)
        if end_date:
            query += " AND start_time <= ?"
            params.append(end_date + "T23:59:59")
        if platform:
            query += " AND platform = ?"
            params.append(platform)

        query += " ORDER BY start_time DESC LIMIT ?"
        params.append(limit)

        rows = self._conn.execute(query, params).fetchall()
        return [self._hydrate(dict(row)) for row in rows]

    def search_meetings(self, query: str, limit: int = 20) -> list[dict]:
        """Full-text search across meeting transcripts and summaries."""
        rows = self._conn.execute("""
            SELECT m.id, m.title, m.summary, m.platform, m.start_time,
                   m.notion_url, snippet(meetings_fts, 2, '<b>', '</b>', '...', 40) as match_snippet
            FROM meetings_fts
            JOIN meetings m ON m.rowid = meetings_fts.rowid
            WHERE meetings_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (query, limit)).fetchall()

        return [dict(row) for row in rows]

    def get_action_items(
        self,
        owner: str | None = None,
        status: str | None = None,
        meeting_id: str | None = None,
    ) -> list[dict]:
        """Get action items with optional filters."""
        query = """
            SELECT a.*, m.title as meeting_title, m.start_time as meeting_date
            FROM action_items a
            JOIN meetings m ON a.meeting_id = m.id
            WHERE 1=1
        """
        params = []

        if owner:
            query += " AND a.owner LIKE ?"
            params.append(f"%{owner}%")
        if status:
            query += " AND a.status = ?"
            params.append(status)
        if meeting_id:
            query += " AND a.meeting_id = ?"
            params.append(meeting_id)

        query += " ORDER BY a.created_at DESC"
        rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def update_action_item_status(self, item_id: int, status: str) -> bool:
        """Update the status of an action item."""
        cursor = self._conn.execute(
            "UPDATE action_items SET status = ? WHERE id = ?", (status, item_id)
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def get_unresolved_questions(self, limit: int = 50) -> list[dict]:
        """Meetings with open questions, newest first."""
        rows = self._conn.execute("""
            SELECT id, title, start_time, unresolved_questions, notion_url
            FROM meetings
            WHERE unresolved_questions != '[]' AND unresolved_questions != ''
            ORDER BY start_time DESC LIMIT ?
        """, (limit,)).fetchall()
        return [self._hydrate(dict(r)) for r in rows]

    def get_meetings_by_date(self, date: str) -> list[dict]:
        """Get all meetings on a specific date (YYYY-MM-DD)."""
        return self.list_meetings(start_date=date, end_date=date)

    def close(self):
        """Close the database connection."""
        self._conn.close()
