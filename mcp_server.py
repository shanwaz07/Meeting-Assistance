"""
MCP Server — exposes meeting history to AI agents via Model Context Protocol.

Runs as a stdio server. Launch with:
  python main.py --mcp-server
  OR
  python mcp_server.py

Claude Desktop config:
  {
    "mcpServers": {
      "meeting-assistant": {
        "command": "python",
        "args": ["C:\\My Drive\\AI\\Personal_Agents\\MeetingAssistance\\mcp_server.py"]
      }
    }
  }
"""

import json

try:  # mcp >= 2.0 renamed FastMCP to MCPServer (same decorator API)
    from mcp.server.mcpserver import MCPServer as FastMCP
except ModuleNotFoundError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

from config import config
from meeting_store import MeetingStore

mcp = FastMCP("meeting-assistant", instructions="Search and query meeting history, transcripts, and action items.")
store = MeetingStore(db_path=str(config.DB_PATH))


@mcp.tool()
def list_meetings(
    start_date: str = "",
    end_date: str = "",
    platform: str = "",
    limit: int = 20,
) -> str:
    """List past meetings with optional date/platform filters.

    Args:
        start_date: Filter meetings starting from this date (YYYY-MM-DD). Optional.
        end_date: Filter meetings up to this date (YYYY-MM-DD). Optional.
        platform: Filter by platform (e.g. 'zoom', 'teams'). Optional.
        limit: Maximum number of meetings to return (default 20).
    """
    meetings = store.list_meetings(
        start_date=start_date or None,
        end_date=end_date or None,
        platform=platform or None,
        limit=limit,
    )
    if not meetings:
        return "No meetings found matching the given filters."
    return json.dumps(meetings, indent=2, default=str)


@mcp.tool()
def get_meeting_details(meeting_id: str) -> str:
    """Get full details for a specific meeting including summary, transcript, and action items.

    Args:
        meeting_id: The unique meeting identifier.
    """
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return f"No meeting found with ID: {meeting_id}"
    return json.dumps(meeting, indent=2, default=str)


@mcp.tool()
def search_meetings(query: str, limit: int = 10) -> str:
    """Full-text search across all meeting transcripts, summaries, and topics.

    Args:
        query: Search keywords (supports FTS5 syntax like AND, OR, NOT, "exact phrase").
        limit: Maximum number of results (default 10).
    """
    results = store.search_meetings(query, limit=limit)
    if not results:
        return f"No meetings found matching '{query}'."
    return json.dumps(results, indent=2, default=str)


@mcp.tool()
def list_action_items(
    owner: str = "",
    status: str = "",
    meeting_id: str = "",
) -> str:
    """List action items from meetings with optional filters.

    Args:
        owner: Filter by person responsible (partial match). Optional.
        status: Filter by status ('open' or 'completed'). Optional.
        meeting_id: Filter to a specific meeting. Optional.
    """
    items = store.get_action_items(
        owner=owner or None,
        status=status or None,
        meeting_id=meeting_id or None,
    )
    if not items:
        return "No action items found matching the given filters."
    return json.dumps(items, indent=2, default=str)


@mcp.tool()
def get_meetings_by_date(date: str) -> str:
    """Get all meetings on a specific date.

    Args:
        date: The date to look up (YYYY-MM-DD format).
    """
    meetings = store.get_meetings_by_date(date)
    if not meetings:
        return f"No meetings found on {date}."
    return json.dumps(meetings, indent=2, default=str)


@mcp.tool()
def update_action_item(item_id: int, status: str) -> str:
    """Update the status of an action item.

    Args:
        item_id: The action item ID number.
        status: New status — 'open' or 'completed'.
    """
    if status not in ("open", "completed"):
        return "Status must be 'open' or 'completed'."
    success = store.update_action_item_status(item_id, status)
    if success:
        return f"Action item {item_id} updated to '{status}'."
    return f"Action item {item_id} not found."


@mcp.tool()
def get_transcript(meeting_id: str) -> str:
    """Get the full transcript of a specific meeting.

    Args:
        meeting_id: The unique meeting identifier.
    """
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return f"No meeting found with ID: {meeting_id}"
    return meeting.get("transcript") or "No transcript stored for this meeting."


@mcp.tool()
def get_summary(meeting_id: str) -> str:
    """Get the structured summary of a specific meeting (no transcript).

    Args:
        meeting_id: The unique meeting identifier.
    """
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return f"No meeting found with ID: {meeting_id}"
    meeting.pop("transcript", None)
    return json.dumps(meeting, indent=2, default=str)


@mcp.tool()
def find_decisions(query: str, limit: int = 10) -> str:
    """Search for decisions made in past meetings.

    Args:
        query: Keywords to search for within recorded decisions.
        limit: Maximum number of meetings to return (default 10).
    """
    results = store.search_meetings(query, limit=limit, column="key_decisions")
    if not results:
        return f"No decisions found matching '{query}'."
    out = []
    for r in results:
        meeting = store.get_meeting(r["id"]) or {}
        out.append({
            "meeting_id": r["id"],
            "title": r["title"],
            "date": r["start_time"],
            "key_decisions": meeting.get("key_decisions", []),
        })
    return json.dumps(out, indent=2, default=str)


@mcp.tool()
def list_unresolved_questions(limit: int = 20) -> str:
    """List open/unresolved questions from recent meetings, newest first.

    Args:
        limit: Maximum number of meetings to include (default 20).
    """
    rows = store.get_unresolved_questions(limit=limit)
    if not rows:
        return "No unresolved questions recorded."
    return json.dumps(rows, indent=2, default=str)


@mcp.tool()
def get_pipeline_status(limit: int = 15) -> str:
    """Show recent meetings with their processing status (recorded, transcribed,
    summarized, published, failed) and any errors.

    Args:
        limit: Maximum number of meetings to return (default 15).
    """
    meetings = store.list_meetings(limit=limit)
    out = [{
        "meeting_id": m["id"], "title": m["title"], "start_time": m["start_time"],
        "status": m.get("status", ""), "error": m.get("error", ""),
        "notion_url": m.get("notion_url", ""),
    } for m in meetings]
    return json.dumps(out, indent=2, default=str)


def run_server():
    """Run the MCP server in stdio mode."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run_server()
