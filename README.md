# Invisible Meeting Agent

A bot-free, local meeting recorder that automatically captures your MS Teams and Zoom
meetings, transcribes them with OpenAI Whisper, generates structured summaries + action
items with GPT, and pushes everything to Notion. Includes a local SQLite database with
full-text search and an MCP server so AI agents (like Claude) can query your meeting history.

**No bot joins your call.** It records system audio directly via Windows WASAPI loopback.

## Architecture

```
Calendar Watcher ──► System Audio Recorder ──► Whisper API ──► GPT ──► Notion API
  (polls every 60s)    (WASAPI loopback)       (transcribe)  (summarize) (create page)
                                                                   │
                                                              Local SQLite DB
                                                              (FTS5 search)
                                                                   │
                                                             MCP Server (stdio)
                                                         (AI agents query meetings)
```

## Features

- **Bot-free recording** — WASAPI loopback captures system audio; no bot joins the call
- **Auto-detection** — polls Google/Outlook calendar and starts recording when a meeting is active
- **Silence auto-stop** — stops recording after 30s of silence (configurable)
- **Structured summaries** — GPT extracts title, summary, key decisions, action items, attendees, topics, sentiment, and key quotes
- **Notion integration** — pushes full meeting notes as rich Notion pages
- **Local database** — SQLite with FTS5 full-text search across all transcripts and summaries
- **MCP server** — AI agents can search meetings, list action items, and query history
- **Speaker diarization** (optional) — WhisperX-based speaker labels (who said what)
- **Always-on service** — auto-starts on login, survives sleep/wake cycles

## Prerequisites

1. **Python 3.10+** — https://python.org
2. **OpenAI API key** — https://platform.openai.com/api-keys
3. **Notion Integration Token** — https://www.notion.so/my-integrations
4. **Google Calendar API credentials** (for Google Calendar)
   OR **Microsoft Graph API credentials** (for Outlook/Teams calendar)

## Quick Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

For speaker diarization (optional, ~2GB download):
```bash
pip install -r requirements-diarization.txt
```

### 2. Create your `.env` file

```bash
copy .env.example .env
```

Then edit `.env` with your API keys.

### 3. Set up Notion

1. Go to https://www.notion.so/my-integrations and create a new integration
2. Give it "Read content", "Insert content", and "Update content" permissions
3. Create a new database in Notion with these properties:
   - **Title** (title) — meeting name
   - **Date** (date) — meeting date/time
   - **Attendees** (rich text) — who was there
   - **Platform** (select) — Teams / Zoom / Other
   - **Status** (select) — Recorded / Transcribed / Summarized / Pushed
4. Share the database with your integration (click "..." → "Connect to" → your integration)
5. Copy the database ID from the URL (the 32-char hex string after your workspace name)

### 4. Set up Calendar Access

**Option A: Google Calendar**
1. Go to Google Cloud Console → APIs → Enable Google Calendar API
2. Create OAuth2 credentials (Desktop app)
3. Download `credentials.json` to the project folder
4. On first run, it will open a browser for auth

**Option B: Microsoft Graph (for Outlook/Teams)**
1. Register an app in Azure Portal → App registrations
2. Add `Calendars.Read` permission
3. Put client ID and secret in `.env`

### 5. Run the agent

```bash
python main.py
```

The agent will:
- Check your calendar every 60 seconds
- When a meeting starts, automatically begin recording system audio
- When the meeting ends (or 30s silence detected), stop recording and process
- Transcribe → Summarize → Push to Notion + save to local SQLite database

## Running as an Always-On Service

### Install (auto-start on every login)

```bash
python main.py --install-service
```

This creates a silent VBS launcher in your Windows Startup folder that:
- **Auto-starts on login** — no console window (runs minimized)
- **Prevents duplicates** — checks via WMI if already running before launching
- **Survives sleep/wake** — the polling loop naturally resumes when Windows wakes

### Uninstall

```bash
python main.py --uninstall-service
```

Removes the startup entry and launcher scripts. The agent will no longer auto-start.

### Alternative: basic startup only

```bash
python main.py --install-startup
```

Adds a `.bat` file to the Startup folder (shows a console window briefly on login).

## MCP Server (AI Agent Integration)

The MCP server lets AI agents (Claude Desktop, Claude Code, etc.) query your meeting history.

### Available Tools

| Tool | Description |
|------|-------------|
| `list_meetings` | List past meetings with date/platform filters |
| `get_meeting_details` | Full summary + transcript for a specific meeting |
| `search_meetings` | Full-text keyword search across all transcripts |
| `list_action_items` | Action items filtered by owner/status |
| `get_meetings_by_date` | All meetings on a specific date |
| `update_action_item` | Mark an action item completed or reopen it |

### Launch standalone

```bash
python mcp_server.py
```

Or via main entry point:
```bash
python main.py --mcp-server
```

### Claude Desktop configuration

Add to your Claude Desktop config (`%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "meeting-assistant": {
      "command": "python",
      "args": ["C:\\path\\to\\MeetingAssistance\\mcp_server.py"]
    }
  }
}
```

Then ask Claude things like:
- "What meetings did I have today?"
- "Search my meetings for anything about deployment"
- "Show me all open action items"

### Backfill from Notion

Import existing Notion meeting pages into the local database:
```bash
python main.py --backfill-db
```

## Speaker Diarization (Optional)

Adds speaker labels to transcripts (e.g., `[02:15] SPEAKER_00: Let's discuss the roadmap`).

### Setup

1. Install diarization dependencies:
   ```bash
   pip install -r requirements-diarization.txt
   ```
2. Get a HuggingFace token (pyannote models are gated): https://huggingface.co/settings/tokens
3. Accept the pyannote model license on HuggingFace
4. Add to `.env`:
   ```
   ENABLE_DIARIZATION=true
   HF_AUTH_TOKEN=hf_your_token_here
   ```

Requires a GPU for reasonable performance. Falls back to CPU (slower).

## CLI Reference

```bash
python main.py                    # Run the agent (main loop)
python main.py --test-audio       # Test audio recording (10 seconds)
python main.py --test-notion      # Test Notion connection
python main.py --install-service  # Auto-start on login (silent, always-on)
python main.py --uninstall-service # Remove auto-start
python main.py --install-startup  # Basic startup folder entry
python main.py --mcp-server       # Launch MCP server (stdio mode)
python main.py --backfill-db      # Import Notion pages into local SQLite
```

## How It Works

### Audio Capture (No Bot!)
Uses Windows WASAPI loopback to capture whatever audio is playing through your
speakers/headphones. This means:
- No bot joins the meeting
- No one knows you're recording
- Works with ANY meeting platform
- Captures both sides of the conversation
- You must use speakers or headphones (not just the mic)

### Meeting Detection
The agent checks your calendar for events happening NOW (with a 2-hour lookback window)
that contain meeting links (Teams/Zoom URLs). When found, it starts recording. When the
event ends, the meeting app closes, or 30 seconds of silence is detected, it stops.

### Processing Pipeline
1. Audio saved as WAV chunks (5-min segments for reliability)
2. Chunks sent to Whisper API for transcription (auto-splits files >25MB)
3. Full transcript sent to GPT with a structured prompt
4. GPT returns: title, summary, key decisions, action items, attendees, topics, sentiment, key quotes
5. Everything pushed to Notion as a rich page with toggles and to-do blocks
6. Meeting saved to local SQLite database (FTS5-indexed for search)

## Configuration

All settings are in `.env`. See `config.py` for defaults.

| Setting | Default | Description |
|---------|---------|-------------|
| `OPENAI_API_KEY` | — | Required. Whisper + GPT |
| `NOTION_TOKEN` | — | Required. Notion integration token |
| `NOTION_DATABASE_ID` | — | Required. 32-char hex from database URL |
| `CALENDAR_PROVIDER` | `microsoft` | `google` or `microsoft` |
| `GPT_MODEL` | `gpt-4o` | Model for summarization |
| `WHISPER_MODEL` | `whisper-1` | OpenAI Whisper model |
| `POLL_INTERVAL` | `60` | Calendar check interval (seconds) |
| `CHUNK_DURATION` | `300` | Audio chunk size (seconds) |
| `SILENCE_THRESHOLD` | `0.01` | RMS threshold for silence auto-stop |
| `DB_PATH` | `./meetings.db` | Local SQLite database path |
| `ENABLE_DIARIZATION` | `false` | Enable speaker diarization (WhisperX) |
| `HF_AUTH_TOKEN` | — | HuggingFace token (for pyannote diarization models) |
| `RECORDINGS_DIR` | `./recordings` | Where WAV files are saved |

## Project Structure

```
MeetingAssistance/
├── main.py              # Entry point + MeetingAgent orchestrator
├── config.py            # Environment-driven configuration
├── calendar_watcher.py  # Google/Microsoft calendar polling
├── audio_recorder.py    # WASAPI loopback recording
├── transcriber.py       # Whisper transcription + GPT summarization + diarization
├── notion_pusher.py     # Notion page creation
├── meeting_store.py     # SQLite database with FTS5 search
├── mcp_server.py        # MCP stdio server (6 tools)
├── requirements.txt     # Core dependencies
├── requirements-diarization.txt  # Optional WhisperX/torch deps
└── .env                 # API keys and configuration (not committed)
```

## What's Gitignored

Secrets, generated files, and runtime artifacts are excluded from version control:
- `.env`, `credentials.json`, `token.json` — secrets and OAuth tokens
- `*.db` — SQLite databases (meetings.db)
- `recordings/` — audio WAV files
- `*.log` — log files
- `meeting_agent_launcher.vbs`, `meeting_agent_launcher.bat` — auto-generated startup scripts
- `__pycache__/`, `*.pyc` — Python bytecode
- `.vscode/`, `.idea/` — IDE config

## Legal Note

**Recording meetings may be subject to consent laws in your jurisdiction.**
Many regions require all-party or one-party consent for recording conversations.
Please ensure you comply with applicable laws and your organization's policies.
