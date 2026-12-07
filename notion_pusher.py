"""
Notion Pusher — creates structured meeting pages in your Notion database.

Creates a new page in your meetings database with:
  - Title, date, platform, attendees
  - Executive summary
  - Key decisions (bulleted list)
  - Action items (to-do list with owners)
  - Topics discussed (tags)
  - Full transcript (collapsed toggle)
"""

import logging
from datetime import datetime, timezone

from notion_client import Client

from config import config
from transcriber import MeetingSummary

logger = logging.getLogger(__name__)


class NotionPusher:
    """Pushes meeting summaries to a Notion database."""

    def __init__(self):
        self.client = Client(auth=config.NOTION_TOKEN)
        self.database_id = config.NOTION_DATABASE_ID
        self._verify_connection()

    def _verify_connection(self):
        """Verify we can access the Notion database."""
        try:
            db = self.client.databases.retrieve(self.database_id)
            logger.info(f"Connected to Notion database: {db.get('title', [{}])[0].get('plain_text', 'Unknown')}")
        except Exception as e:
            logger.error(f"Cannot access Notion database: {e}")
            logger.error(
                "Make sure you've shared the database with your integration "
                "(click '...' → 'Connect to' → your integration name)"
            )
            raise

    def _build_rich_text(self, text: str, bold: bool = False) -> list[dict]:
        """Create Notion rich text object."""
        return [
            {
                "type": "text",
                "text": {"content": text[:2000]},  # Notion limit per block
                "annotations": {"bold": bold},
            }
        ]

    def _build_blocks(self, summary: MeetingSummary) -> list[dict]:
        """Build the Notion page content blocks."""
        blocks = []

        # --- Executive Summary ---
        blocks.append({
            "object": "block",
            "type": "heading_2",
            "heading_2": {"rich_text": self._build_rich_text("Summary")},
        })

        # Split summary into paragraphs
        for paragraph in summary.summary.split("\n\n"):
            if paragraph.strip():
                blocks.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": self._build_rich_text(paragraph.strip())},
                })

        # --- Key Decisions ---
        if summary.key_decisions:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Key decisions")},
            })
            for decision in summary.key_decisions:
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {
                        "rich_text": self._build_rich_text(decision)
                    },
                })

        # --- Action Items ---
        if summary.action_items:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Action items")},
            })
            for item in summary.action_items:
                task_text = item.get("task", "")
                owner = item.get("owner", "")
                deadline = item.get("deadline", "")

                label = task_text
                if owner:
                    label += f" — @{owner}"
                if deadline:
                    label += f" (by {deadline})"

                blocks.append({
                    "object": "block",
                    "type": "to_do",
                    "to_do": {
                        "rich_text": self._build_rich_text(label),
                        "checked": False,
                    },
                })

        # --- Risks and Blockers ---
        if summary.risks_and_blockers:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Risks and blockers")},
            })
            for risk in summary.risks_and_blockers:
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": self._build_rich_text(risk)},
                })

        # --- Unresolved Questions ---
        if summary.unresolved_questions:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Unresolved questions")},
            })
            for q in summary.unresolved_questions:
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": self._build_rich_text(q)},
                })

        # --- Discussion Topics (detailed) ---
        if summary.discussion_topics:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Discussion topics")},
            })
            for t in summary.discussion_topics:
                topic = t.get("topic", "")
                details = t.get("details", "")
                label = f"{topic}: {details}" if details else topic
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": self._build_rich_text(label)},
                })

        # --- Follow-up steps ---
        if summary.follow_up:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Follow-up")},
            })
            for step in summary.follow_up:
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": self._build_rich_text(step)},
                })

        # --- Topics ---
        if summary.topics_discussed:
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": self._build_rich_text("Topics discussed")},
            })
            blocks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": self._build_rich_text(
                        " • ".join(summary.topics_discussed)
                    )
                },
            })

        # --- Follow-up ---
        if summary.follow_up_date:
            blocks.append({
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": self._build_rich_text(
                        f"Next meeting: {summary.follow_up_date}"
                    ),
                    "icon": {"type": "emoji", "emoji": "📅"},
                },
            })

        # --- Full Transcript (in a toggle for clean UX) ---
        if summary.transcript:
            # Notion has a 2000 char limit per rich text block,
            # so we chunk the transcript
            transcript_chunks = []
            remaining = summary.transcript
            while remaining:
                transcript_chunks.append(remaining[:2000])
                remaining = remaining[2000:]

            children = []
            for chunk in transcript_chunks:
                children.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "text": {"content": chunk},
                                "annotations": {"code": True},
                            }
                        ]
                    },
                })

            blocks.append({
                "object": "block",
                "type": "toggle",
                "toggle": {
                    "rich_text": self._build_rich_text("Full transcript"),
                    "children": children[:100],  # Notion limit: 100 children
                },
            })

        return blocks

    def push_meeting(
        self,
        summary: MeetingSummary,
        platform: str = "unknown",
        meeting_date: datetime | None = None,
        attendees: list[str] | None = None,
    ) -> str | None:
        """
        Create a new page in the Notion meetings database.

        Returns the URL of the created page, or None on failure.
        """
        if meeting_date is None:
            meeting_date = datetime.now(timezone.utc)

        # Build page properties (match your database schema)
        properties = {
            "title": {
                "title": self._build_rich_text(summary.title or "Untitled Meeting")
            },
        }

        # Optional properties — these may fail if the database
        # doesn't have matching columns; handled by the fallback below
        properties["Date"] = {
            "date": {"start": meeting_date.isoformat()}
        }
        properties["Platform"] = {
            "select": {"name": platform.capitalize()}
        }
        if attendees:
            properties["Attendees"] = {
                "rich_text": self._build_rich_text(", ".join(attendees))
            }
        properties["Status"] = {
            "select": {"name": "Summarized"}
        }

        # Build content blocks
        blocks = self._build_blocks(summary)

        try:
            page = self.client.pages.create(
                parent={"database_id": self.database_id},
                properties=properties,
                children=blocks,
            )

            page_url = page.get("url", "")
            logger.info(f"Meeting pushed to Notion: {page_url}")
            return page_url

        except Exception as e:
            logger.error(f"Failed to push to Notion: {e}")

            # Try with minimal properties if the full set fails
            # (database might not have all expected columns)
            try:
                logger.info("Retrying with minimal properties...")
                minimal_properties = {
                    "title": {
                        "title": self._build_rich_text(
                            summary.title or "Untitled Meeting"
                        )
                    }
                }
                page = self.client.pages.create(
                    parent={"database_id": self.database_id},
                    properties=minimal_properties,
                    children=blocks,
                )
                page_url = page.get("url", "")
                logger.info(f"Meeting pushed to Notion (minimal): {page_url}")
                return page_url

            except Exception as e2:
                logger.error(f"Minimal push also failed: {e2}")
                return None
