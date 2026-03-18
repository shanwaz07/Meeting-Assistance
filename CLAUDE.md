# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Invisible Meeting Agent — a bot-free, local meeting recorder for Windows. It polls your calendar for active Teams/Zoom meetings, records system audio via Windows WASAPI loopback (no bot joins the call), transcribes with OpenAI Whisper, summarizes with GPT-4o, and pushes structured notes to a Notion database.

## Commands

```bash
pip install -r requirements.txt    # Install dependencies
python main.py                     # Run the agent (main loop)
python main.py --test-audio        # Test audio recording (10 seconds)
python main.py --test-notion       # Test Notion connection
python main.py --install-startup   # Add to Windows startup folder
```

No test suite or linter is configured. Logs go to both stdout and `meeting_agent.log`.

## Architecture

```
Calendar Watcher → Audio Recorder → Transcriber → Summarizer → Notion Pusher
```

**Pipeline flow** (orchestrated by `MeetingAgent` in `main.py`):
1. `calendar_watcher.py` — Polls Google Calendar or Microsoft Graph API every 60s for events with Teams/Zoom links happening now. Factory function `create_watcher()` returns the right provider based on `CALENDAR_PROVIDER` env var.
2. `audio_recorder.py` — Records system audio via `pyaudiowpatch` WASAPI loopback in a background thread. Saves WAV chunks (default 5 min). Detects 30s continuous silence to auto-stop. **Windows-only.**
3. `transcriber.py` — Two classes: `Transcriber` sends audio to Whisper API (auto-splits files >25MB), `Summarizer` sends transcript to GPT-4o with a structured JSON prompt and returns a `MeetingSummary` dataclass.
4. `notion_pusher.py` — Creates a Notion database page with summary, key decisions, action items (as to-do blocks), topics, and full transcript in a collapsed toggle. Falls back to minimal properties if the database schema doesn't match.
5. `config.py` — Singleton `Config` class that loads all settings from `.env` via `python-dotenv`. All configuration is environment-driven.

## Key Data Types

- `Meeting` dataclass (`calendar_watcher.py`) — calendar event with `is_active` property
- `MeetingSummary` dataclass (`transcriber.py`) — structured GPT output (title, summary, action_items, key_decisions, etc.)

## Important Constraints

- Audio capture uses `pyaudiowpatch` which only works on Windows (WASAPI loopback)
- Whisper API has a 25MB file size limit; `Transcriber._transcribe_large_file()` handles splitting via `_transcribe_single()` to avoid recursion
- Notion rich text blocks have a 2000-char limit; transcript is chunked accordingly
- Notion pages limited to 100 children blocks in a toggle
- GPT summarization truncates transcripts at 120,000 characters
- Microsoft Graph auth uses device flow (interactive on first run), then caches tokens via MSAL; `_refresh_token()` falls back to interactive re-auth if silent refresh fails
- Google Calendar auth uses OAuth2 with `credentials.json` / `token.json` files in the project root; `_refresh_credentials()` is called before every API request to handle token expiry during long sessions
- Google Calendar lookback window is 2 hours (catches meetings already in progress when agent starts)
- `MeetingAgent._processed_meetings` set prevents re-recording a meeting within the same session
- When silence auto-stop triggers, the main loop detects `active_meeting` set but `is_recording` false, then processes and marks the meeting as done (prevents re-recording loop)
- `AudioRecorder.is_recording` is a thread-safe property guarded by `threading.Lock`
- Notion push retries with minimal properties (title only) if the full property set fails due to schema mismatch

## Security

- `.gitignore` excludes `.env`, `credentials.json`, `token.json`, recordings, and logs
- Never commit secrets; all API keys are loaded from `.env` via `python-dotenv`
- Google OAuth `credentials.json` and `token.json` must stay in the project root but must not be shared or synced to public repos

## Required Environment Variables (`.env`)

| Variable | Required | Default | Notes |
|----------|----------|---------|-------|
| `OPENAI_API_KEY` | Yes | — | Whisper + GPT-4o |
| `NOTION_TOKEN` | Yes | — | Notion integration token |
| `NOTION_DATABASE_ID` | Yes | — | 32-char hex from database URL |
| `CALENDAR_PROVIDER` | No | `microsoft` | `google` or `microsoft` |
| `MS_CLIENT_ID` | If Microsoft | — | Azure app registration |
| `MS_CLIENT_SECRET` | If Microsoft | — | Azure app secret |
| `MS_TENANT_ID` | No | `common` | Azure tenant |
| `POLL_INTERVAL` | No | `60` | Calendar check interval (seconds) |
| `CHUNK_DURATION` | No | `300` | Audio chunk size (seconds) |
| `SILENCE_THRESHOLD` | No | `0.01` | RMS threshold for silence detection |
| `RECORDINGS_DIR` | No | `./recordings` | Where WAV files are saved |
| `GPT_MODEL` | No | `gpt-4o` | Summarization model |
| `WHISPER_MODEL` | No | `whisper-1` | Transcription model |
