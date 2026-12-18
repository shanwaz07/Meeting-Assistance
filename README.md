# Meeting Intelligence Agent (Orca Bot)

A bot-free, local meeting recorder that automatically captures your MS Teams and Zoom
meetings, transcribes them with OpenAI Whisper, generates structured meeting intelligence
with the **Claude agent running inside the Orca IDE harness** (no Anthropic/OpenAI key
needed for summarization), and pushes everything to Notion. Includes a local SQLite
database with full-text search and an MCP server so AI agents can query your meeting history.

**No bot joins your call.** It records system audio directly via Windows WASAPI loopback.

## Architecture

```
Calendar Watcher ──► System Audio Recorder ──► Whisper API ──► Orca Claude Agent ──► Notion API
  (polls every 60s)    (WASAPI loopback)       (transcribe)     (summarize, no       (create page)
                                                │                API key)                 ▲
                                                ▼                     │                   │
                                        transcripts/*.txt            ▼                   │
                                                              Local SQLite DB ───────────┘
                                                              (FTS5, pipeline states, retry)
                                                                     │
                                                              MCP Server (stdio)
                                                          (AI agents query meetings)
```

Every pipeline stage persists its output to SQLite before the next stage runs
(`recorded → transcribing → transcribed → summarizing → summarized → publishing →
published | failed`), so a failure at any stage is retryable with
`python main.py --retry-failed` — without re-recording or re-transcribing.

## Features

- **Bot-free recording** — WASAPI loopback captures system audio; no bot joins the call
- **Auto-detection** — polls Google/Outlook calendar and starts recording when a meeting is active
- **Silence auto-stop** — stops recording after 30s of silence (configurable)
- **Structured meeting intelligence** — the Orca Claude agent extracts title, executive summary, discussion topics, key decisions, action items (owner/due/priority/status), risks & blockers, unresolved questions, follow-up steps, attendees, sentiment, and key quotes
- **No summarization API key** — summarization reuses the Claude agent already authenticated in your Orca IDE (`SUMMARIZER=openai` falls back to GPT if you prefer)
- **Crash-safe pipeline** — every stage persisted to SQLite; `--retry-failed` resumes from the last good stage; no duplicate Notion pages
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
| `list_action_items` | Action items filtered by owner/status (find tasks assigned to a person) |
| `get_meetings_by_date` | All meetings on a specific date |
| `update_action_item` | Mark an action item completed or reopen it |
| `get_transcript` | Full transcript of a specific meeting |
| `get_summary` | Structured summary of a meeting (no transcript) |
| `find_decisions` | Search decisions across meetings by keyword |
| `list_unresolved_questions` | Open questions from recent meetings |
| `get_pipeline_status` | Recent meetings with processing status + errors |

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
python main.py --status           # Recent meetings + pipeline states + failures
python main.py --retry-failed     # Resume incomplete/failed meetings
python main.py --attach-chorus MEETING_ID FILE  # Add an exported Chorus transcript
```

### Multi-Source Summaries

When `FIREFLIES_API_KEY` is set, the recording is uploaded to Fireflies **before**
summarization and its transcript is polled back (up to `FIREFLIES_TRANSCRIPT_WAIT`
seconds, default 15 min) as a second source. A Chorus transcript can be added as a
third source for client meetings: export it from Chorus and either drop it at
`transcripts/<meeting_id>.chorus.txt` before processing or attach it with
`--attach-chorus` (then run `--retry-failed`). The summarizer cross-references all
sources into ONE summary; facts the sources disagree on are listed under
"Transcript Conflicts" instead of silently picking a version.

## Desktop Pet (macOS)

A floating desktop companion (navy + neon-blue character with headphones and a
tiny MacBook) that fronts the whole pipeline:

```bash
python pet_app.py                   # run the pet
python pet_app.py --install-app     # create ~/Applications/MeetingPet.app
python pet_app.py --install-login   # start at login (LaunchAgent)
python pet_app.py --uninstall-login # remove login item
```

- **Small pet, prominent UI**: the mascot defaults to 40% of its former size
  (Pet Size menu rescales, 75–300% of that default); all interaction happens
  through HUD-style capsule pills — dark translucent, white bold text, faint
  light border — readable over any wallpaper, light or dark.
- **Hover the pet** → stacked quick-action pills: Join Call / Stop Recording
  (contextual, accent blue), Recent Meetings, Live Transcript, Meeting
  History, Settings. They hide when the pointer leaves.
- **Call confirmation**: when a Teams call (local detection) or an active
  calendar meeting is detected, a speech-bubble notification appears —
  "Call detected — join?" with the meeting title and an ✕ chip — above
  stacked **Join call** / **Not now** pills. Recording starts **only** after
  Join; ✕/Not now dismisses, and the same call never re-prompts (the next
  call does). The bubble withdraws itself if the call ends unanswered.
  Accepted calendar meetings record under the meeting's own identity with
  the live-transcript pipeline, and stop at meeting end or on silence.
- **Toasts**: recording start, publish success, and errors each flash a
  transient capsule notification above the pet for ~4s.
- **Click the pet** (or hover → Settings) → full menu: start/stop/pause
  recording, Meetings (live transcript, recent, summary, action items,
  decisions, history search, open in Notion), toggles for Call Detection /
  Calendar Monitoring / Pause Agent / Always on Top / Start at Login, retry
  failed publishing, status, pet size, quit.
- **Drag** to move; hide for 5 minutes.
- **States**: idle (clean — no label, just the animated mascot), listening
  (small cyan dot), call detected (amber dot + label), recording (pulsing red
  dot + label), transcribing/processing/done/error/paused (labels on a dark
  translucent pill, readable on any wallpaper).
- **Live transcript**: assisted calls record in short chunks (default 60s);
  each chunk is Whisper-transcribed the moment it's saved, so the transcript
  window fills during the call. Stopping reuses those chunk transcripts — no
  re-transcription — then summarizes (Orca Claude) and publishes to Notion.
- **Audio on macOS** (`audio_recorder_mac.py`): records from the best input —
  the "Meeting Capture" aggregate when audio is routed into BlackHole
  (ch0 = your mic, ch1 = system/remote audio — full both-sides capture), then
  Teams' own "Microsoft Teams Audio" loopback, then BlackHole/aggregate, else
  the microphone (headphone calls then capture only your side). Set
  `MAC_AUDIO_DEVICE` to force a device. macOS asks for mic permission once.
- **Headphone-call capture setup** (one-time): install BlackHole
  (`brew install blackhole-2ch`), then `swift setup_audio_capture.swift "JBL"`
  (your headphones' name) with the headphones connected. This creates
  "Meeting Capture" (aggregate input) and "Meeting Output" (multi-output:
  headphones + BlackHole). During a headphone call, pick **Meeting Output** as
  the speaker in Teams (or as the Mac's output) — you hear the call normally
  and BlackHole carries the remote side to the recorder. Note: macOS volume
  keys don't adjust multi-output devices; use the app's or headphones' volume.
  Re-run the script any time (it replaces, never duplicates). Whisper language
  is pinned with `WHISPER_LANGUAGE` (default `en`; empty = auto-detect) —
  auto-detect hallucinates random languages on faint or noisy audio.
- One pet at a time (lockfile); works after restart (pipeline state in SQLite,
  `--retry-failed` semantics built into the Notion menu).
- Limitations: the Tk-canvas fallback (no pyobjc) keeps the click menu instead
  of hover and floats only above normal windows; the hover menu has no
  keyboard navigation (it is a non-activating panel so it never steals focus);
  decline/approve choices are per-session — restarting the pet mid-call asks
  once more.

## Testing

```bash
python -m unittest test_agent -v
```

14 tests cover: meeting detection, the SQLite pipeline states, FTS search (including
the update-staleness regression), action items, Orca agent invocation (subprocess
mocked), JSON schema validation, pipeline idempotency (no duplicate Notion pages),
Notion-failure recovery, and the silence-auto-stop data-loss regression.
External services are mocked; no audio hardware needed (tests run on macOS/Linux too —
only live recording requires Windows).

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
1. Audio saved as WAV chunks (5-min segments for reliability); meeting row persisted (`recorded`)
2. Chunks sent to Whisper API for transcription (auto-splits files >25MB); transcript saved to SQLite + `transcripts/` (`transcribed`)
3. The Claude agent in the Orca harness reads the transcript file and returns validated structured JSON (`summarized`)
4. Intelligence extracted: executive summary, discussion topics, decisions, action items (owner/due/priority/status), risks & blockers, unresolved questions, follow-up, quotes
5. Notion publishing in three verified steps (`publishing`): create/reuse the page
   (meeting info, summary, discussion points, decisions, action items with
   "Not specified" for unknown owners/deadlines, risks, unresolved questions),
   append the **complete transcript** in batched calls (never truncated, resumes
   partial uploads), then verify via the API that summary and every transcript
   chunk are on the page — only then is the meeting marked `published`
6. Any stage failure marks the row `failed` with the error; `--retry-failed` resumes
   from the last good stage and reuses the same Notion page (no duplicates)

### Orca Claude Summarization (how it works)
The app shells out to the Orca CLI — the same supported interface the Orca IDE uses:

1. `orca agent launch --agent claude --prompt <instructions> --json` starts a background
   Claude chat in this project's workspace. The prompt points at the transcript file
   (file-based because Windows caps argv at ~32KB).
2. The app polls `orca agent read orca_session_id:<id> --json` until `state == "done"`.
3. The agent's reply is parsed and schema-validated before anything is saved.

Requirements: the Orca desktop app running on this machine with the `claude` agent
installed (`orca agent installed --json` to check). No Anthropic or OpenAI key is used
for summarization. If Orca is unavailable at startup, the app logs a warning and falls
back to OpenAI GPT (`OPENAI_API_KEY`).

## Configuration

All settings are in `.env`. See `config.py` for defaults.

| Setting | Default | Description |
|---------|---------|-------------|
| `OPENAI_API_KEY` | — | Required. Whisper + GPT |
| `NOTION_TOKEN` | — | Required. Notion integration token |
| `NOTION_DATABASE_ID` | — | Required. 32-char hex from database URL |
| `CALENDAR_PROVIDER` | `microsoft` | `google` or `microsoft` |
| `SUMMARIZER` | `orca` | `orca` (Claude via Orca harness) or `openai` (GPT) |
| `ORCA_CLI` | `orca` | Path/name of the Orca CLI executable |
| `ORCA_AGENT` | `claude` | Orca agent id used for summarization |
| `ORCA_TIMEOUT` | `600` | Seconds to wait for the Orca agent's summary |
| `AUDIO_RETENTION_DAYS` | `7` | Delete recordings older than N days (0 = keep) |
| `TRANSCRIPTS_DIR` | `./transcripts` | Transcript files (read by the Orca agent) |
| `GPT_MODEL` | `gpt-4o` | Model for summarization (openai mode/fallback) |
| `WHISPER_MODEL` | `whisper-1` | OpenAI Whisper model |
| `POLL_INTERVAL` | `60` | Calendar check interval (seconds) |
| `CHUNK_DURATION` | `300` | Audio chunk size (seconds) |
| `SILENCE_THRESHOLD` | `0.01` | RMS threshold for silence auto-stop |
| `DB_PATH` | per-machine app-data dir | SQLite DB path. Defaults to `~/Library/Application Support/MeetingAssistance/meetings.db` (macOS) / `%LOCALAPPDATA%\MeetingAssistance\meetings.db` (Windows) so the WAL database never sits in a cloud-synced folder. A legacy `./meetings.db` is migrated automatically on first run. |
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
├── transcriber.py       # Whisper transcription + GPT summarization (fallback) + diarization
├── orca_summarizer.py   # Claude summarization via the Orca IDE harness (no API key)
├── notion_pusher.py     # Notion page creation
├── meeting_store.py     # SQLite database with FTS5 search + pipeline states
├── mcp_server.py        # MCP stdio server (11 tools)
├── test_agent.py        # Test suite (python -m unittest test_agent)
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
