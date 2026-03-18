"""
Meeting Store — local SQLite database for meeting history and search.

Stores meeting metadata, transcripts, summaries, and action items
with full-text search support via FTS5.
"""

import json
import logging
import sqlite3

logger = logging.getLogger(__name__)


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
        self._conn.commit()

    def save_meeting(self, meeting, summary, notion_url: str = "") -> None:
        """Save a meeting and its action items to the database."""
        attendees = json.dumps(meeting.attendees)
        topics = json.dumps(summary.topics_discussed)
        decisions = json.dumps(summary.key_decisions)

        self._conn.execute("""
            INSERT OR REPLACE INTO meetings
                (id, title, summary, platform, meeting_url, organizer, attendees,
                 start_time, end_time, topics, key_decisions, follow_up_date,
                 transcript, notion_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            meeting.id,
            summary.title or meeting.title,
            summary.summary,
            meeting.platform,
            meeting.meeting_url,
            meeting.organizer,
            attendees,
            meeting.start.isoformat(),
            meeting.end.isoformat(),
            topics,
            decisions,
            summary.follow_up_date,
            summary.transcript,
            notion_url,
        ))

        # Delete old action items for this meeting (in case of re-processing)
        self._conn.execute("DELETE FROM action_items WHERE meeting_id = ?", (meeting.id,))

        # Insert action items
        for item in summary.action_items:
            self._conn.execute("""
                INSERT INTO action_items (meeting_id, task, owner, deadline)
                VALUES (?, ?, ?, ?)
            """, (
                meeting.id,
                item.get("task", ""),
                item.get("owner", ""),
                item.get("deadline", ""),
            ))

        # Sync FTS index
        self._conn.execute("""
            INSERT OR REPLACE INTO meetings_fts(rowid, title, summary, transcript, key_decisions, topics)
            SELECT rowid, title, summary, transcript, key_decisions, topics
            FROM meetings WHERE id = ?
        """, (meeting.id,))

        self._conn.commit()
        logger.info(f"Meeting saved to local DB: {summary.title or meeting.title}")

    def get_meeting(self, meeting_id: str) -> dict | None:
        """Get full meeting record with action items."""
        row = self._conn.execute(
            "SELECT * FROM meetings WHERE id = ?", (meeting_id,)
        ).fetchone()

        if not row:
            return None

        meeting = dict(row)
        meeting["attendees"] = json.loads(meeting["attendees"])
        meeting["topics"] = json.loads(meeting["topics"])
        meeting["key_decisions"] = json.loads(meeting["key_decisions"])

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
                   start_time, end_time, topics, notion_url, created_at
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
        results = []
        for row in rows:
            m = dict(row)
            m["attendees"] = json.loads(m["attendees"])
            m["topics"] = json.loads(m["topics"])
            results.append(m)
        return results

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

    def get_meetings_by_date(self, date: str) -> list[dict]:
        """Get all meetings on a specific date (YYYY-MM-DD)."""
        return self.list_meetings(start_date=date, end_date=date)

    def close(self):
        """Close the database connection."""
        self._conn.close()
