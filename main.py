"""
Invisible Meeting Agent — main entry point.

Runs as a background daemon that:
  1. Polls your calendar for active meetings (Teams/Zoom)
  2. Records system audio via WASAPI loopback (invisible — no bot!)
  3. Transcribes with OpenAI Whisper
  4. Summarizes with the Claude agent in the Orca harness (or GPT fallback)
  5. Saves everything to local SQLite, then pushes notes to Notion

Each stage persists its output before the next runs, so failures can be
retried from the last good stage without re-recording or re-transcribing.

Usage:
  python main.py                    # Run the agent
  python main.py --test-audio       # Test audio recording (10 seconds)
  python main.py --test-notion      # Test Notion connection
  python main.py --status           # Show recent meetings + pipeline states
  python main.py --retry-failed     # Resume incomplete/failed meetings
  python main.py --install-service  # Auto-start on login (silent, always-on)
  python main.py --mcp-server       # Launch MCP server (stdio mode)
"""

import argparse
import io
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from config import config

# Set up logging — stdout may be absent when launched hidden (pythonw/VBS).
# Anchor the log to the project dir and open it lazily: an MCP host can launch
# this module with an unwritable cwd (e.g. /), and an eager relative
# FileHandler would die with PermissionError before argparse even runs.
_handlers: list[logging.Handler] = [
    logging.FileHandler(Path(__file__).absolute().parent / "meeting_agent.log",
                        encoding="utf-8", delay=True)
]
try:
    _handlers.insert(
        0,
        logging.StreamHandler(
            open(sys.stdout.fileno(), mode="w", encoding="utf-8", closefd=False)
        ),
    )
except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
    pass  # no usable console; file logging only

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_handlers,
)
logger = logging.getLogger("meeting-agent")


def _safe_id(meeting_id: str) -> str:
    """Meeting id as a safe filename stem (shared by transcript + drop files)."""
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in meeting_id)[:80]


def _read_transcript_text(path: Path) -> str:
    """Read an externally exported transcript leniently: Chorus/Windows
    exports show up as UTF-16 or cp1252, and a bad byte must never crash
    the pipeline."""
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def create_recorder(output_dir, chunk_duration):
    """Platform factory: WASAPI loopback on Windows, Core Audio on macOS."""
    if sys.platform == "darwin":
        from audio_recorder_mac import MacAudioRecorder
        return MacAudioRecorder(output_dir=output_dir, chunk_duration=chunk_duration,
                                device_name=config.MAC_AUDIO_DEVICE)
    from audio_recorder import AudioRecorder
    return AudioRecorder(output_dir=output_dir, chunk_duration=chunk_duration)


class MeetingAgent:
    """Main orchestrator for the meeting recording pipeline."""

    def __init__(self):
        self.calendar = None
        self.recorder = None
        self.transcriber = None
        self.summarizer = None
        self.notion = None
        self.fireflies = None
        self.store = None
        self.active_meeting = None
        self._processed_meetings: set[str] = set()
        # Per-meeting locks: the pet's retry menu, _finish thread and monitor
        # loop may all reach process_stored_meeting concurrently; without this
        # two racers would each create a Notion page for the same meeting.
        import threading
        self._processing_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def initialize(self, processing_only: bool = False):
        """Initialize components. processing_only skips calendar + recorder
        (used by --retry-failed, which only needs the processing pipeline)."""
        logger.info("=" * 60)
        logger.info("  Invisible Meeting Agent — Starting Up")
        logger.info("=" * 60)

        # Validate config
        errors = config.validate()
        if errors:
            for err in errors:
                logger.error(f"Config error: {err}")
            logger.error("Please check your .env file. See .env.example for reference.")
            sys.exit(1)

        config.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        config.TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)

        if not processing_only:
            logger.info("Initializing calendar watcher...")
            from calendar_watcher import create_watcher
            try:
                self.calendar = create_watcher()
            except Exception:
                # Previously this failed silently (traceback went to a hidden
                # console); log it so startup failures are diagnosable.
                logger.exception(
                    "Calendar watcher failed to initialize. If this is an expired/"
                    "revoked Google token, delete token.json and re-run interactively."
                )
                sys.exit(1)

            logger.info("Initializing audio recorder...")
            self.recorder = create_recorder(
                output_dir=config.RECORDINGS_DIR,
                chunk_duration=config.CHUNK_DURATION,
            )

        logger.info("Initializing transcriber + summarizer...")
        from transcriber import Transcriber, Summarizer
        if config.ENABLE_DIARIZATION:
            from transcriber import DiarizingTranscriber
            logger.info("Speaker diarization ENABLED (WhisperX)")
            self.transcriber = DiarizingTranscriber()
        else:
            self.transcriber = Transcriber()

        if config.SUMMARIZER == "orca":
            try:
                from orca_summarizer import OrcaSummarizer
                self.summarizer = OrcaSummarizer()
                logger.info("Summarizer: Claude via Orca harness (no API key)")
            except Exception as e:
                logger.warning(f"Orca summarizer unavailable ({e}); falling back to OpenAI GPT")
                self.summarizer = Summarizer()
        else:
            self.summarizer = Summarizer()
            logger.info(f"Summarizer: OpenAI {config.GPT_MODEL}")

        logger.info("Initializing Notion pusher...")
        from notion_pusher import NotionPusher
        self.notion = NotionPusher()

        if config.FIREFLIES_API_KEY:
            from fireflies_pusher import FirefliesPusher
            self.fireflies = FirefliesPusher()
            logger.info("Fireflies pusher enabled (recordings will be uploaded)")

        logger.info("Initializing local meeting store...")
        from meeting_store import MeetingStore
        self.store = MeetingStore(db_path=str(config.DB_PATH))
        self.store.recover_stale_recordings(config.RECORDINGS_DIR)

        logger.info("All components initialized successfully!")
        if not processing_only:
            logger.info(f"Calendar provider: {config.CALENDAR_PROVIDER}")
            logger.info(f"Poll interval: {config.POLL_INTERVAL}s")
            logger.info(f"Recordings dir: {config.RECORDINGS_DIR.absolute()}")
        logger.info("")

    def _process_recording(self, meeting):
        """Process a completed recording. Audio → transcript is done here;
        summarize + publish run from stored state so they are retryable."""
        logger.info(f"Processing meeting: {meeting.title}")

        audio_files = self.recorder.recorded_files
        if not audio_files:
            logger.warning("No audio files recorded!")
            return

        # Persist the meeting row first: from here on, every stage output is
        # stored before the next stage runs.
        self.store.upsert_meeting(meeting, status="recorded", audio_files=audio_files)

        merged = self.recorder.merge_chunks()

        logger.info("Step 1/3: Transcribing audio...")
        self.store.set_status(meeting.id, "transcribing")
        try:
            if merged:
                transcript = self.transcriber.transcribe_file(merged)
            else:
                transcript = self.transcriber.transcribe_meeting(audio_files)
        except Exception as e:
            self.store.set_status(meeting.id, "failed", f"transcription: {e}")
            return

        if not transcript.strip():
            self.store.set_status(meeting.id, "failed",
                                  "empty transcript — was there audio playing?")
            return

        logger.info(f"Transcript length: {len(transcript)} characters")
        transcript_path = self._save_transcript_file(meeting.id, transcript)
        self.store.set_transcript(meeting.id, transcript, str(transcript_path))

        self.process_stored_meeting(meeting.id)
        self._cleanup_old_audio()

    def process_stored_meeting(self, meeting_id: str) -> bool:
        """Summarize + publish a meeting from its stored state. Idempotent:
        completed stages are skipped, so this is safe to call for retries.
        Returns True when the meeting reached 'published'."""
        import threading
        with self._locks_guard:
            lock = self._processing_locks.setdefault(meeting_id, threading.Lock())
        if not lock.acquire(blocking=False):
            logger.info(f"Meeting {meeting_id} is already being processed; skipping")
            return False
        try:
            return self._process_stored_meeting_locked(meeting_id)
        finally:
            lock.release()

    def _process_stored_meeting_locked(self, meeting_id: str) -> bool:
        import json as _json
        from datetime import datetime as _dt
        from orca_summarizer import summary_from_dict

        row = self.store.get_meeting(meeting_id)
        if not row:
            logger.error(f"No stored meeting with id {meeting_id}")
            return False

        transcript = row.get("transcript") or ""
        if not transcript.strip():
            # Try to recover from the saved transcript file or audio files
            tpath = row.get("transcript_path") or ""
            if tpath and Path(tpath).exists():
                transcript = Path(tpath).read_text(encoding="utf-8")
                self.store.set_transcript(meeting_id, transcript, tpath)
            else:
                files = [Path(f) for f in row.get("audio_files", []) if Path(f).exists()]
                if not files:
                    self.store.set_status(meeting_id, "failed",
                                          "no transcript and no audio files on disk")
                    return False
                self.store.set_status(meeting_id, "transcribing")
                try:
                    transcript = self.transcriber.transcribe_meeting(files)
                except Exception as e:
                    self.store.set_status(meeting_id, "failed", f"transcription: {e}")
                    return False
                if not transcript.strip():
                    self.store.set_status(meeting_id, "failed", "empty transcript")
                    return False
                tpath = self._save_transcript_file(meeting_id, transcript)
                self.store.set_transcript(meeting_id, transcript, str(tpath))

        # Summarize (skip if already done)
        if row.get("summary_json"):
            summary = summary_from_dict(_json.loads(row["summary_json"]), transcript=transcript)
        else:
            # Gather secondary transcripts first (Fireflies upload + fetch,
            # Chorus drop-file) so the summary cross-references all sources.
            extras = self._collect_aux_transcripts(meeting_id)
            if extras is None:
                return False  # Fireflies upload failed; row already 'failed'
            logger.info("Step 2/3: Generating summary"
                        + (f" (sources: local + {', '.join(extras)})" if extras else "..."))
            self.store.set_status(meeting_id, "summarizing")
            try:
                summary = self.summarizer.summarize(
                    transcript, row["title"],
                    transcript_path=row.get("transcript_path") or None,
                    extra_transcripts=extras,
                )
            except Exception as e:
                self.store.set_status(meeting_id, "failed", f"summarization: {e}")
                return False
            self.store.save_summary(meeting_id, summary)

        # Publish to Notion (skip if already verified-published). A Notion
        # failure never loses data: everything is already in SQLite. A meeting
        # is only marked published after BOTH summary and full transcript are
        # on the page and verified via the API.
        if row.get("status") != "published":
            logger.info("Step 3/3: Pushing to Notion...")
            self.store.set_status(meeting_id, "publishing")
            try:
                meeting_date = _dt.fromisoformat(row["start_time"])
            except (ValueError, KeyError):
                meeting_date = None
            duration_minutes = None
            try:
                duration_minutes = (
                    _dt.fromisoformat(row["end_time"]) - _dt.fromisoformat(row["start_time"])
                ).total_seconds() / 60
            except (ValueError, KeyError, TypeError):
                pass

            try:
                page_id, page_url = self.notion.ensure_page(
                    summary=summary,
                    platform=row.get("platform", "unknown"),
                    meeting_date=meeting_date,
                    duration_minutes=duration_minutes,
                    attendees=row.get("attendees") or [],
                    meeting_id=meeting_id,
                    page_id=row.get("notion_page_id") or None,
                )
                # Record the page immediately: a crash during the transcript
                # upload must not create a second page on retry.
                self.store.set_notion_page(meeting_id, page_id, page_url)

                self.notion.publish_transcript(page_id, transcript)

                if not self.notion.verify(page_id, transcript):
                    self.store.set_status(meeting_id, "failed",
                                          "notion verification failed (page exists but "
                                          "content incomplete; run --retry-failed)")
                    return False
            except Exception as e:
                self.store.set_status(meeting_id, "failed",
                                      f"notion publish failed: {e} (summary saved "
                                      "locally; run --retry-failed)")
                return False

            # Fireflies upload runs BEFORE the meeting is marked published, so
            # a failure here keeps the row retryable; Notion re-verification on
            # retry is idempotent and cheap.
            if not self._push_fireflies(meeting_id):
                return False

            self.store.set_notion_url(meeting_id, page_url)
            logger.info(f"✓ Meeting notes pushed to Notion: {page_url}")

        logger.info(f"Processing complete for: {row['title']}")
        logger.info("-" * 40)
        return True

    def _push_fireflies(self, meeting_id: str) -> bool:
        """Upload the recording to Fireflies (when enabled). Returns False only
        on a real upload failure — disabled, already-uploaded, or audio already
        deleted by retention all return True so publishing proceeds."""
        if not self.fireflies:
            return True
        row = self.store.get_meeting(meeting_id)
        if not row or row.get("fireflies_meeting_id"):
            return True  # already uploaded on a previous attempt
        audio = [Path(f) for f in row.get("audio_files", []) if Path(f).exists()]
        if not audio:
            logger.warning("Fireflies: no audio files on disk for "
                           f"{meeting_id}; skipping upload")
            return True
        try:
            ff_id, ff_url = self.fireflies.push(meeting_id, row["title"], audio)
        except Exception as e:
            self.store.set_status(meeting_id, "failed",
                                  f"fireflies upload failed: {e} "
                                  "(run --retry-failed)")
            return False
        self.store.set_fireflies(meeting_id, ff_id, ff_url)
        logger.info(f"✓ Recording uploaded to Fireflies: {ff_url}")
        return True

    def _aux_wait_abort(self) -> bool:
        """True when a new recordable meeting is active: bail out of the
        Fireflies transcript wait so _tick can start the recorder —
        back-to-back meetings must never lose audio to a transcript poll."""
        try:
            if self.recorder is not None and self.recorder.is_recording:
                return False
            if self.calendar is None:
                return False
            return any(self._should_record(m)
                       for m in self.calendar.get_active_meetings())
        except Exception:
            return False

    def _collect_aux_transcripts(self, meeting_id: str) -> dict[str, str] | None:
        """Gather secondary transcripts before summarization: upload to
        Fireflies and poll its transcript back, and pick up a manually
        exported Chorus transcript (TRANSCRIPTS_DIR/<safe_id>.chorus.txt).
        Returns {source: text}; None when the Fireflies upload failed (the
        row is already marked 'failed' and retryable)."""
        row = self.store.get_meeting(meeting_id)
        if not row:
            return {}

        if self.fireflies and not (row.get("fireflies_transcript") or "").strip():
            if not self._push_fireflies(meeting_id):
                return None
            ff_id = (self.store.get_meeting(meeting_id) or {}).get("fireflies_meeting_id")
            if ff_id:
                try:
                    text = self.fireflies.wait_for_transcript(
                        ff_id, timeout=config.FIREFLIES_TRANSCRIPT_WAIT,
                        abort=self._aux_wait_abort)
                except Exception as e:
                    logger.warning(f"Fireflies transcript fetch failed: {e}")
                    text = None
                if isinstance(text, str) and text.strip():
                    self.store.set_aux_transcript(meeting_id, "fireflies", text)
                else:
                    logger.info("Fireflies transcript not ready; summarizing without it")

        if not (row.get("chorus_transcript") or "").strip():
            drop = config.TRANSCRIPTS_DIR / f"{_safe_id(meeting_id)}.chorus.txt"
            if drop.exists():
                self.store.set_aux_transcript(
                    meeting_id, "chorus", _read_transcript_text(drop))
                logger.info(f"Chorus transcript attached from {drop.name}")

        row = self.store.get_meeting(meeting_id)
        return {s: row[f"{s}_transcript"] for s in ("fireflies", "chorus")
                if (row.get(f"{s}_transcript") or "").strip()}

    @staticmethod
    def _save_transcript_file(meeting_id: str, transcript: str) -> Path:
        config.TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        path = config.TRANSCRIPTS_DIR / f"{_safe_id(meeting_id)}.txt"
        path.write_text(transcript, encoding="utf-8")
        return path

    def _cleanup_old_audio(self):
        """Delete recordings older than AUDIO_RETENTION_DAYS (0 = keep forever).

        WAVs whose meeting has not reached 'transcribed' are kept: they are the
        only recoverable copy for --retry-failed."""
        days = config.AUDIO_RETENTION_DAYS
        if days <= 0:
            return
        done = ("transcribed", "summarizing", "summarized", "publishing", "published")
        unfinished_prefixes = tuple(
            f"meeting_{row['id']}_" for row in self.store._conn.execute(
                "SELECT id FROM meetings WHERE status NOT IN (?,?,?,?,?)", done
            ).fetchall()
        )
        cutoff = time.time() - days * 86400
        for wav in config.RECORDINGS_DIR.glob("*.wav"):
            if wav.name.startswith(unfinished_prefixes):
                continue
            try:
                if wav.stat().st_mtime < cutoff:
                    wav.unlink()
                    logger.info(f"Retention: deleted old recording {wav.name}")
            except OSError:
                pass

    def _check_meeting_app_running(self) -> bool:
        """Check if Teams or Zoom is actively in a call (process-level check)."""
        try:
            import psutil

            meeting_processes = {
                "teams.exe", "teams",
                "zoom.exe", "zoom", "cpthost.exe",
            }

            for proc in psutil.process_iter(["name"]):
                name = (proc.info["name"] or "").lower()
                if name in meeting_processes:
                    return True
        except Exception:
            pass
        return True  # Default to True if we can't check

    def _should_record(self, meeting) -> bool:
        """False when this meeting was already recorded/processed.

        The DB check makes this survive restarts: _processed_meetings is
        memory-only, and re-recording a meeting that already holds a
        transcript/summary would overwrite it with stale state ('failed'
        rows are fair game — their first recording produced nothing).
        Also used by the pet to decide whether to show a join prompt.
        """
        if meeting.id in self._processed_meetings:
            return False
        row = self.store.get_meeting(meeting.id) if self.store else None
        return not (row and row.get("status") not in ("", None, "failed"))

    def _tick(self, meetings):
        """One iteration of the polling loop (factored out for testability).

        IMPORTANT: the "process finished recording" check must come before
        the "start recording" branch. If the recorder auto-stopped (silence)
        while the meeting is still on the calendar, starting a new recording
        would reset recorded_files and orphan the captured audio.
        """
        if self.active_meeting and not self.recorder.is_recording:
            # Recorder stopped on its own (silence detection)
            logger.info("Recording stopped (silence detected). Processing...")
            self._processed_meetings.add(self.active_meeting.id)
            self._process_recording(self.active_meeting)
            self.active_meeting = None

        elif meetings and not self.recorder.is_recording:
            meeting = meetings[0]  # Take the first active meeting

            if self._should_record(meeting):
                logger.info(f"🎙 Meeting detected: {meeting.title}")
                logger.info(f"  Platform: {meeting.platform}")
                logger.info(f"  Ends at: {meeting.end}")
                logger.info(f"  Attendees: {', '.join(meeting.attendees[:5])}")

                self.active_meeting = meeting
                self.recorder.start(meeting_id=meeting.id)

        elif self.recorder.is_recording and self.active_meeting:
            # Check if meeting should end
            meeting_over = not self.active_meeting.is_active
            app_closed = not self._check_meeting_app_running()

            if meeting_over or app_closed:
                reason = "calendar end time" if meeting_over else "app closed"
                logger.info(f"Meeting ended ({reason}). Stopping recording...")

                self.recorder.stop()
                self._processed_meetings.add(self.active_meeting.id)

                # Process the recording
                self._process_recording(self.active_meeting)
                self.active_meeting = None

    def run_loop(self):
        """Main polling loop."""
        logger.info("Agent is running. Checking calendar...")
        logger.info("Press Ctrl+C to stop.\n")

        try:
            while True:
                try:
                    self._tick(self.calendar.get_active_meetings())
                except Exception as e:
                    logger.error(f"Error in main loop: {e}", exc_info=True)

                time.sleep(config.POLL_INTERVAL)

        except KeyboardInterrupt:
            logger.info("\nShutting down...")
            if self.recorder and self.recorder.is_recording:
                logger.info("Stopping active recording...")
                self.recorder.stop()
                if self.active_meeting:
                    self._process_recording(self.active_meeting)


def test_audio():
    """Test audio recording for 10 seconds."""
    logger.info("Testing audio recording (10 seconds)...")

    recorder = create_recorder(
        output_dir=config.RECORDINGS_DIR,
        chunk_duration=10,
    )

    recorder.start(meeting_id="test")
    time.sleep(11)
    files = recorder.stop()

    if files:
        logger.info(f"✓ Audio test passed! Recorded: {files[0]}")
        logger.info(f"  Play it back to verify: {files[0].absolute()}")
    else:
        logger.error("✗ Audio test failed — no files recorded")


def test_notion():
    """Test Notion connection."""
    logger.info("Testing Notion connection...")

    from notion_pusher import NotionPusher
    from transcriber import MeetingSummary

    try:
        pusher = NotionPusher()
        summary = MeetingSummary(
            title="[TEST] Meeting Agent Connection Test",
            summary="This is a test page created by the Invisible Meeting Agent to verify Notion connectivity.",
            key_decisions=["Agent is working correctly"],
            action_items=[
                {"task": "Delete this test page", "owner": "You", "deadline": "Now"}
            ],
            topics_discussed=["Testing", "Connectivity"],
            transcript="This is a test transcript.",
        )

        page_id, url = pusher.ensure_page(
            summary=summary,
            platform="test",
            meeting_date=datetime.now(timezone.utc),
            meeting_id="notion-connection-test",
        )
        pusher.publish_transcript(page_id, summary.transcript)

        if pusher.verify(page_id, summary.transcript):
            logger.info(f"✓ Notion test passed (page + transcript verified)! Check: {url}")
        else:
            logger.error("✗ Notion test failed verification")

    except Exception as e:
        logger.error(f"✗ Notion test failed: {e}")


def test_fireflies():
    """Verify the Fireflies API key and that the plan allows direct uploads.
    Creates no meeting content: the unconfirmed upload URL expires in 1 hour."""
    from fireflies_pusher import FirefliesPusher, FirefliesError

    if not config.FIREFLIES_API_KEY:
        logger.error("✗ FIREFLIES_API_KEY is not set in .env")
        return
    try:
        FirefliesPusher().test_connection()
        logger.info("✓ Fireflies test passed — API key valid, plan allows uploads.")
    except FirefliesError as e:
        if e.code == "paid_required":
            logger.error("✗ Your Fireflies plan does not include API uploads "
                         "(Pro or higher required).")
        elif e.code == "feature_disabled":
            logger.error("✗ Uploads are disabled by your Fireflies workspace admin.")
        else:
            logger.error(f"✗ Fireflies test failed: {e}")


def install_startup():
    """Add the agent to Windows startup folder (basic — login only)."""
    import os

    startup_dir = Path(os.getenv("APPDATA")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    script_path = Path(__file__).absolute()
    python_path = sys.executable

    bat_content = f'@echo off\nstart /min "" "{python_path}" "{script_path}"\n'
    bat_path = startup_dir / "MeetingAgent.bat"

    bat_path.write_text(bat_content)
    logger.info(f"✓ Startup script created: {bat_path}")
    logger.info("  The agent will now start automatically when you log in.")
    logger.info("  For wake-from-sleep support, use --install-service instead.")


def install_service():
    """Register as a Windows Task Scheduler task that runs on logon.

    Combined with the built-in sleep/wake resilience in run_loop(),
    this ensures the agent is always running when the system is awake.
    Uses a wrapper script that prevents duplicate instances.
    """
    import subprocess

    script_path = Path(__file__).absolute()
    python_path = Path(sys.executable).absolute()
    work_dir = script_path.parent

    # Create a VBS launcher (runs hidden — no console window flash)
    vbs_path = work_dir / "meeting_agent_launcher.vbs"
    # VBS: chr(34) avoids quote escaping headaches
    vbs_content = (
        "' Meeting Agent — silent launcher with duplicate check\n"
        'Set objShell = CreateObject("WScript.Shell")\n'
        'Set objWMI = GetObject("winmgmts://./root/cimv2")\n'
        "\n"
        "' Check if already running\n"
        'Set colProcesses = objWMI.ExecQuery("SELECT ProcessId FROM Win32_Process WHERE CommandLine LIKE ' + "'" + '%main.py%' + "'" + ' AND Name=' + "'" + 'python.exe' + "'" + '")\n'
        "If colProcesses.Count > 0 Then\n"
        "    WScript.Quit 0\n"
        "End If\n"
        "\n"
        "' Start the agent minimized\n"
        f'objShell.CurrentDirectory = "{work_dir}"\n'
        f'objShell.Run chr(34) & "{python_path}" & chr(34) & " " & chr(34) & "{script_path}" & chr(34), 7, False\n'
    )
    vbs_path.write_text(vbs_content)
    logger.info(f"Launcher script created: {vbs_path}")

    task_name = "MeetingAgentAutoStart"

    # Remove existing task if any
    subprocess.run(
        ["schtasks", "/Delete", "/TN", task_name, "/F"],
        capture_output=True,
    )

    # Create a user-level logon task (no admin required)
    result = subprocess.run(
        [
            "schtasks", "/Create",
            "/TN", task_name,
            "/TR", f'wscript.exe "{vbs_path}"',
            "/SC", "ONLOGON",
            "/RL", "LIMITED",
            "/F",
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode == 0:
        logger.info(f"✓ Scheduled task '{task_name}' created!")
        logger.info("  Triggers:")
        logger.info("    - On user logon (Task Scheduler)")
        logger.info("    - On wake from sleep (built-in resilience in agent loop)")
        logger.info("  The agent runs silently in background — no console window.")
        logger.info("  Duplicate instances are automatically prevented.")
        logger.info(f"  To remove: python main.py --uninstall-service")
    else:
        # schtasks /SC ONLOGON sometimes needs admin; fall back to startup folder
        logger.warning(f"Task Scheduler failed: {result.stderr.strip()}")
        logger.info("Falling back to Startup folder method...")

        # Use startup folder with VBS (silent, no console flash)
        import os
        startup_dir = Path(os.getenv("APPDATA")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup_vbs = startup_dir / "MeetingAgent.vbs"

        # Copy VBS to startup folder
        startup_vbs.write_text(vbs_content)
        logger.info(f"✓ Startup entry created: {startup_vbs}")
        logger.info("  Agent will auto-start on login (silent, no console window).")
        logger.info("  Wake-from-sleep resilience is built into the agent loop.")


def uninstall_service():
    """Remove the scheduled task, startup entries, and launcher scripts."""
    import subprocess
    import os

    task_name = "MeetingAgentAutoStart"
    work_dir = Path(__file__).absolute().parent
    startup_dir = Path(os.getenv("APPDATA")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"

    # Remove scheduled task
    result = subprocess.run(
        ["schtasks", "/Delete", "/TN", task_name, "/F"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        logger.info(f"✓ Scheduled task '{task_name}' removed.")
    else:
        logger.info("No scheduled task found (may already be removed).")

    # Remove all launcher/startup files
    for path in [
        work_dir / "meeting_agent_launcher.vbs",
        work_dir / "meeting_agent_launcher.bat",
        startup_dir / "MeetingAgent.vbs",
        startup_dir / "MeetingAgent.bat",
    ]:
        if path.exists():
            path.unlink()
            logger.info(f"  Removed: {path}")

    logger.info("Meeting Agent will no longer auto-start.")


def attach_chorus(meeting_id: str, file: str, store=None) -> bool:
    """Attach a manually exported Chorus transcript to a stored meeting and
    queue it for re-summarization (--retry-failed). Refuses published
    meetings: the Notion page body is never rewritten on reuse, so a new
    summary would not reach the page."""
    from meeting_store import MeetingStore

    own_store = store is None
    store = store or MeetingStore(db_path=str(config.DB_PATH))
    try:
        row = store.get_meeting(meeting_id)
        if not row:
            logger.error(f"No stored meeting with id {meeting_id}")
            return False
        # A Notion page body is never rewritten on reuse, so any state where
        # the page may already exist (published, mid-publish, or a stored
        # page id from a failed publish) would silently drop the new summary.
        if row.get("status") == "recording":
            logger.error("Meeting is still recording; attach after it finishes.")
            return False
        if row.get("status") in ("published", "publishing") or row.get("notion_page_id"):
            logger.error(
                "A Notion page already exists for this meeting; its body would "
                "not be updated with the new summary. Attach the Chorus "
                "transcript before publishing, or handle the page manually.")
            return False
        text = _read_transcript_text(Path(file))
        store.set_aux_transcript(meeting_id, "chorus", text)
        store.reset_for_resummary(meeting_id)
        logger.info("Chorus transcript attached — regenerate the summary with: "
                    "python main.py --retry-failed")
        return True
    finally:
        if own_store:
            store.close()


def show_status():
    """Print recent meetings and their pipeline states."""
    from meeting_store import MeetingStore

    store = MeetingStore(db_path=str(config.DB_PATH))
    meetings = store.list_meetings(limit=15)
    if not meetings:
        print("No meetings recorded yet.")
        return

    print(f"{'When':<18} {'Status':<14} {'Title':<40} Notion/Error")
    print("-" * 100)
    for m in meetings:
        when = (m.get("start_time") or "")[:16]
        status = m.get("status") or "?"
        title = (m.get("title") or "")[:38]
        tail = m.get("notion_url") or m.get("error") or ""
        print(f"{when:<18} {status:<14} {title:<40} {tail[:60]}")

    incomplete = [m for m in meetings if m.get("status") not in ("published", "", None)]
    if incomplete:
        print(f"\n{len(incomplete)} meeting(s) incomplete — run: python main.py --retry-failed")
    store.close()


def retry_failed():
    """Resume all incomplete/failed meetings from their last good stage."""
    agent = MeetingAgent()
    agent.initialize(processing_only=True)

    incomplete = agent.store.get_incomplete()
    if not incomplete:
        logger.info("Nothing to retry — all meetings are published.")
        return

    logger.info(f"Retrying {len(incomplete)} incomplete meeting(s)...")
    ok = 0
    for row in incomplete:
        logger.info(f"Retrying: {row['title']} (status: {row['status']})")
        try:
            if agent.process_stored_meeting(row["id"]):
                ok += 1
        except Exception:
            # One broken meeting must not stop the rest of the retries.
            logger.exception(f"Retry failed for {row['id']}")
    logger.info(f"Retry finished: {ok}/{len(incomplete)} now published.")


def backfill_db():
    """Import existing Notion meeting pages into the local SQLite database."""
    from meeting_store import MeetingStore
    from notion_client import Client

    logger.info("Backfilling local database from Notion...")
    store = MeetingStore(db_path=str(config.DB_PATH))
    notion = Client(auth=config.NOTION_TOKEN)

    imported = 0
    has_more = True
    start_cursor = None

    while has_more:
        query_params = {
            "database_id": config.NOTION_DATABASE_ID,
            "page_size": 100,
        }
        if start_cursor:
            query_params["start_cursor"] = start_cursor

        results = notion.databases.query(**query_params)

        for page in results["results"]:
            props = page["properties"]
            page_id = page["id"]

            title = ""
            if "Meeting" in props and props["Meeting"]["title"]:
                title = props["Meeting"]["title"][0]["plain_text"]
            elif "Name" in props and props["Name"]["title"]:
                title = props["Name"]["title"][0]["plain_text"]

            if not title:
                continue

            # Extract what we can from Notion properties
            summary = ""
            if "Summary" in props and props["Summary"].get("rich_text"):
                summary = props["Summary"]["rich_text"][0]["plain_text"]

            platform = ""
            if "Platform" in props and props["Platform"].get("select"):
                platform = props["Platform"]["select"]["name"]

            start_time = ""
            end_time = ""
            if "Date" in props and props["Date"].get("date"):
                start_time = props["Date"]["date"].get("start", "")
                end_time = props["Date"]["date"].get("end", start_time)

            notion_url = page.get("url", "")

            store._conn.execute("""
                INSERT OR IGNORE INTO meetings
                    (id, title, summary, platform, start_time, end_time, notion_url)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (page_id, title, summary, platform, start_time, end_time or start_time, notion_url))
            imported += 1

        has_more = results.get("has_more", False)
        start_cursor = results.get("next_cursor")

    store._conn.commit()
    logger.info(f"✓ Backfill complete: {imported} meetings imported")
    store.close()


def main():
    parser = argparse.ArgumentParser(description="Invisible Meeting Agent")
    parser.add_argument("--test-audio", action="store_true", help="Test audio recording")
    parser.add_argument("--test-notion", action="store_true", help="Test Notion connection")
    parser.add_argument("--test-fireflies", action="store_true", help="Test Fireflies API key + plan")
    parser.add_argument("--install-startup", action="store_true", help="Add to Windows startup folder (login only)")
    parser.add_argument("--install-service", action="store_true", help="Register as always-on service (logon + wake + unlock)")
    parser.add_argument("--uninstall-service", action="store_true", help="Remove the always-on scheduled task")
    parser.add_argument("--mcp-server", action="store_true", help="Launch MCP server (stdio mode)")
    parser.add_argument("--backfill-db", action="store_true", help="Import existing Notion pages into local SQLite")
    parser.add_argument("--status", action="store_true", help="Show recent meetings and pipeline states")
    parser.add_argument("--retry-failed", action="store_true", help="Resume incomplete/failed meetings")
    parser.add_argument("--attach-chorus", nargs=2, metavar=("MEETING_ID", "FILE"),
                        help="Attach an exported Chorus transcript to a meeting "
                             "and queue it for re-summarization")
    args = parser.parse_args()

    if args.attach_chorus:
        ok = attach_chorus(*args.attach_chorus)
        sys.exit(0 if ok else 1)

    if args.status:
        show_status()
        return

    if args.retry_failed:
        retry_failed()
        return

    if args.test_audio:
        test_audio()
        return

    if args.test_notion:
        test_notion()
        return

    if args.test_fireflies:
        test_fireflies()
        return

    if args.install_startup:
        install_startup()
        return

    if args.install_service:
        install_service()
        return

    if args.uninstall_service:
        uninstall_service()
        return

    if args.mcp_server:
        from mcp_server import run_server
        run_server()
        return

    if args.backfill_db:
        backfill_db()
        return

    # Normal operation
    agent = MeetingAgent()
    agent.initialize()
    agent.run_loop()


if __name__ == "__main__":
    main()
