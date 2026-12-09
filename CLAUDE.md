# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Meeting Intelligence Agent (Orca Bot) — a bot-free, local meeting recorder for Windows. It polls your calendar for active Teams/Zoom meetings, records system audio via Windows WASAPI loopback (no bot joins the call), transcribes with OpenAI Whisper, summarizes with the Claude agent inside the Orca IDE harness (no API key for summarization; GPT fallback), stores everything in SQLite (FTS5), pushes structured notes to Notion, and exposes meeting history to AI agents through an MCP server.

## Commands

```bash
pip install -r requirements.txt     # Install dependencies (pyaudiowpatch is Windows-only, gated by marker)
python main.py                      # Run the agent (main loop)
python main.py --test-audio         # Test audio recording (10 seconds; Windows only)
python main.py --test-notion        # Test Notion connection (creates a real [TEST] page)
python main.py --status             # Recent meetings + pipeline states + errors
python main.py --retry-failed      # Resume incomplete/failed meetings from last good stage
python main.py --mcp-server        # Launch MCP server (stdio)
python main.py --backfill-db       # Import Notion pages into local SQLite
python main.py --install-service   # Windows auto-start (Task Scheduler / Startup VBS)
python -m unittest test_agent test_pet -v   # Run tests (external services mocked, run anywhere; needs Python 3.10+)
```

Logs go to stdout (when a console exists) and `meeting_agent.log`.

## Architecture

```
calendar_watcher → audio_recorder → transcriber (Whisper) → orca_summarizer (Claude) → meeting_store (SQLite) + notion_pusher
                                                                                              ↑
                                                                                    mcp_server (reads DB only)
```

**Pipeline flow** (orchestrated by `MeetingAgent` in `main.py`):
1. `calendar_watcher.py` — Polls Google Calendar or Microsoft Graph every 60s for events with Teams/Zoom links happening now (both providers use a 2-hour lookback). Factory `create_watcher()` picks the provider from `CALENDAR_PROVIDER`.
2. `audio_recorder.py` — Records system audio via `pyaudiowpatch` WASAPI loopback in a background thread. WAV chunks (default 5 min); 30s continuous silence auto-stops. **Windows-only.**
3. `transcriber.py` — `Transcriber` (Whisper API, auto-splits >25MB files), `DiarizingTranscriber` (optional WhisperX), and `Summarizer` (OpenAI GPT fallback). `MeetingSummary` dataclass is the shared summary type.
4. `orca_summarizer.py` — Default summarizer. Shells out to the Orca CLI: `orca agent launch --agent claude --prompt … --json` (prompt points at the transcript file), polls `orca agent read orca_session_id:<id> --json` until `state == "done"`, then parses + schema-validates the JSON reply (`validate_summary_dict`). Requires the Orca app running; `main.initialize()` falls back to GPT if unavailable.
5. `meeting_store.py` — SQLite + FTS5. Pipeline states persisted per stage: `recorded → transcribing → transcribed → summarizing → summarized → publishing → published | failed` (+ `error` text). FTS index is maintained by triggers (never write `meetings_fts` manually). All writes use UPSERT, not `INSERT OR REPLACE` (stable rowids for FTS).
6. `notion_pusher.py` — Two-phase, retry-safe publishing: `ensure_page()` (creates or reuses the page by stored `notion_page_id`; meeting info + summary + decisions + action items + risks + unresolved questions sections; unknown owner/deadline/attendees marked "Not specified"), `publish_transcript()` (FULL transcript under a toggle, batched ≤100 blocks per append, resumes a partial upload without duplicating), `verify()` (API-checks page + all transcript chunks; only then is the meeting marked `published`). All calls retry with backoff. Falls back to minimal properties on schema mismatch.
7. `mcp_server.py` — FastMCP stdio server, 11 tools, reads only the local DB (no LLM calls). Import shim supports both `mcp` 1.x (`fastmcp`) and 2.x (`mcpserver`).
8. `config.py` — Singleton `Config` from `.env` via `python-dotenv`.

**Retry/recovery**: `MeetingAgent.process_stored_meeting(meeting_id)` is idempotent — each stage is skipped if its output is already stored, so `--retry-failed` resumes without re-transcribing or duplicating Notion pages. Transcripts are also written to `TRANSCRIPTS_DIR` files (the Orca agent reads them from there; argv is size-limited on Windows).

**macOS desktop pet** (`pet_app.py`, tkinter/stdlib): floating always-on-top companion that runs the whole pipeline in-process (no sockets). Menu: assist/record/pause, live transcript window (short `ASSIST_CHUNK_DURATION` chunks transcribed as they land, timestamps re-stamped), summaries, action items, history search, Notion retry, calendar-monitor toggle. `audio_recorder_mac.py` (`MacAudioRecorder`, subclass of `AudioRecorder`) captures via sounddevice — prefers the "Microsoft Teams Audio" / BlackHole loopback device, falls back to the mic. `main.create_recorder()` is the platform factory. `pet_app.py --install-app` makes ~/Applications/MeetingPet.app; `--install-login` adds a LaunchAgent. Tests: `test_pet.py`. Pet shows on normal Spaces; it does not float over fullscreen apps.

## Key Data Types

- `Meeting` dataclass (`calendar_watcher.py`) — calendar event with `is_active` property
- `MeetingSummary` dataclass (`transcriber.py`) — structured output: title, summary, key_decisions, action_items ({task, owner, due, priority, status}), discussion_topics, risks_and_blockers, unresolved_questions, follow_up, attendees_mentioned, topics_discussed, sentiment, key_quotes

## Important Constraints

- Audio capture (`pyaudiowpatch`) only works on Windows; the dependency has a `platform_system == "Windows"` marker so installs/tests work on macOS/Linux
- In `MeetingAgent._tick`, the "active_meeting and not recording → process" branch MUST stay before the "start recording" branch: silence auto-stop with the meeting still on the calendar would otherwise restart recording and wipe `recorded_files` (this caused real data loss; regression test in `test_agent.py`)
- Whisper API has a 25MB limit; `Transcriber._transcribe_large_file()` splits via `_transcribe_single()` to avoid recursion
- Orca summarization transcripts are passed by file path, never argv (Windows ~32KB argv cap)
- Validate Orca agent output with `validate_summary_dict` before saving; reject on schema violations
- Notion rich text blocks: 2000-char limit (transcript chunked); max 100 children per API call — long transcripts are appended to the toggle in multiple batched calls, never truncated
- `main.process_stored_meeting` records `notion_page_id` via `store.set_notion_page` immediately after page creation and BEFORE the transcript upload: a crash mid-publish must reuse that page on retry, never create a duplicate
- GPT fallback truncates transcripts at 120,000 characters
- Orca agent runs from the empty sandbox `~/.meetingassist/summarize/` with a transcript COPY: meeting speech is untrusted input; never launch the summarizing agent from the project dir (prompt injection could reach `.env`/token caches)
- `get_incomplete()` excludes live `recording` rows (retry must never settle an in-flight recording); crashed recordings are settled by `recover_stale_recordings()` at startup
- Notion writes are idempotent under lost responses: `_create_page` re-finds the page by its `Meeting ID` property between attempts, transcript appends recount-and-resume instead of blind retry, and `verify()` spot-checks the first chunk's content (not just the count)
- `process_stored_meeting` holds a per-meeting `threading.Lock`: concurrent callers (pet retry menu + `_finish` + monitor) skip instead of double-publishing
- Microsoft Graph auth: MSAL device flow, cached tokens; Google: OAuth2 `credentials.json`/`token.json`, refresh failures fall back to interactive re-auth (never crash silently — startup used to die unlogged here)
- Logging must not assume a console exists (`--install-service` runs hidden; stdout handler is optional)
- `AudioRecorder.is_recording` is a thread-safe property guarded by `threading.Lock`
- `AUDIO_RETENTION_DAYS` (default 7) deletes old WAVs after processing; 0 disables

## Security

- `.gitignore` excludes `.env`, `credentials.json`, `token.json`, recordings, transcripts, DBs, and logs — all contain secrets or sensitive meeting content
- Never commit secrets; all API keys load from `.env`
- Only transcripts go to external services (OpenAI for transcription); summarization stays on-machine via Orca; audio never leaves except to Whisper
- Recording may require consent under local law/org policy (see README "Legal Note")

## Required Environment Variables (`.env`)

| Variable | Required | Default | Notes |
|----------|----------|---------|-------|
| `OPENAI_API_KEY` | Yes | — | Whisper (+ GPT fallback) |
| `NOTION_TOKEN` | Yes | — | Notion integration token |
| `NOTION_DATABASE_ID` | Yes | — | 32-char hex from database URL |
| `SUMMARIZER` | No | `orca` | `orca` (Claude via Orca harness) or `openai` |
| `ORCA_CLI` | No | `orca` | Orca CLI executable |
| `ORCA_AGENT` | No | `claude` | Orca agent id |
| `ORCA_TIMEOUT` | No | `600` | Seconds to wait for the agent summary |
| `CALENDAR_PROVIDER` | No | `microsoft` | `google` or `microsoft` |
| `MS_CLIENT_ID` | If Microsoft | — | Azure app registration |
| `MS_CLIENT_SECRET` | If Microsoft | — | Azure app secret |
| `MS_TENANT_ID` | No | `common` | Azure tenant |
| `POLL_INTERVAL` | No | `60` | Calendar check interval (seconds) |
| `CHUNK_DURATION` | No | `300` | Audio chunk size (seconds) |
| `SILENCE_THRESHOLD` | No | `0.01` | RMS threshold for silence detection |
| `RECORDINGS_DIR` | No | `./recordings` | Where WAV files are saved |
| `TRANSCRIPTS_DIR` | No | `./transcripts` | Transcript files (read by Orca agent) |
| `DB_PATH` | No | per-machine app-data dir | SQLite DB. Default: `~/Library/Application Support/MeetingAssistance/meetings.db` (mac) / `%LOCALAPPDATA%\MeetingAssistance` (win) — NEVER inside the Drive-synced project (WAL + cloud sync corrupts). Relative values anchor to the project dir; a legacy `./meetings.db` migrates automatically |
| `AUDIO_RETENTION_DAYS` | No | `7` | Delete WAVs older than N days (0 = keep) |
| `GPT_MODEL` | No | `gpt-4o` | Fallback summarization model |
| `WHISPER_MODEL` | No | `whisper-1` | Transcription model |
| `ENABLE_DIARIZATION` | No | `false` | WhisperX speaker labels (needs `HF_AUTH_TOKEN`) |
