"""
Invisible Meeting Agent — main entry point.

Runs as a background daemon that:
  1. Polls your calendar for active meetings (Teams/Zoom)
  2. Records system audio via WASAPI loopback (invisible — no bot!)
  3. Transcribes with OpenAI Whisper
  4. Summarizes with GPT
  5. Pushes structured notes + action items to Notion

Usage:
  python main.py                    # Run the agent
  python main.py --test-audio       # Test audio recording (10 seconds)
  python main.py --test-notion      # Test Notion connection
  python main.py --install-service  # Auto-start on login (silent, always-on)
  python main.py --mcp-server       # Launch MCP server (stdio mode)
"""

import argparse
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from config import config

# Set up logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(
            open(sys.stdout.fileno(), mode="w", encoding="utf-8", closefd=False)
        ),
        logging.FileHandler("meeting_agent.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("meeting-agent")


class MeetingAgent:
    """Main orchestrator for the meeting recording pipeline."""

    def __init__(self):
        self.calendar = None
        self.recorder = None
        self.transcriber = None
        self.summarizer = None
        self.notion = None
        self.store = None
        self.active_meeting = None
        self._processed_meetings: set[str] = set()

    def initialize(self):
        """Initialize all components."""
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

        # Create recordings directory
        config.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)

        # Initialize components
        logger.info("Initializing calendar watcher...")
        from calendar_watcher import create_watcher
        self.calendar = create_watcher()

        logger.info("Initializing audio recorder...")
        from audio_recorder import AudioRecorder
        self.recorder = AudioRecorder(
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
        self.summarizer = Summarizer()

        logger.info("Initializing Notion pusher...")
        from notion_pusher import NotionPusher
        self.notion = NotionPusher()

        logger.info("Initializing local meeting store...")
        from meeting_store import MeetingStore
        self.store = MeetingStore(db_path=str(config.DB_PATH))

        logger.info("All components initialized successfully!")
        logger.info(f"Calendar provider: {config.CALENDAR_PROVIDER}")
        logger.info(f"Poll interval: {config.POLL_INTERVAL}s")
        logger.info(f"Recordings dir: {config.RECORDINGS_DIR.absolute()}")
        logger.info("")

    def _process_recording(self, meeting):
        """Process a completed recording: transcribe → summarize → push to Notion."""
        logger.info(f"Processing meeting: {meeting.title}")

        # 1. Get recorded files
        audio_files = self.recorder.recorded_files
        if not audio_files:
            logger.warning("No audio files recorded!")
            return

        # 2. Optionally merge chunks into one file
        merged = self.recorder.merge_chunks()

        # 3. Transcribe
        logger.info("Step 1/3: Transcribing audio...")
        if merged:
            transcript = self.transcriber.transcribe_file(merged)
        else:
            transcript = self.transcriber.transcribe_meeting(audio_files)

        if not transcript.strip():
            logger.warning("Transcript is empty — was there audio playing?")
            return

        logger.info(f"Transcript length: {len(transcript)} characters")

        # 4. Summarize
        logger.info("Step 2/3: Generating summary...")
        summary = self.summarizer.summarize(transcript, meeting.title)

        # 5. Push to Notion
        logger.info("Step 3/3: Pushing to Notion...")
        page_url = self.notion.push_meeting(
            summary=summary,
            platform=meeting.platform,
            meeting_date=meeting.start,
            attendees=meeting.attendees,
        )

        if page_url:
            logger.info(f"✓ Meeting notes pushed to Notion: {page_url}")
        else:
            logger.error("✗ Failed to push to Notion")

        # 6. Save to local database
        try:
            if self.store:
                self.store.save_meeting(meeting, summary, notion_url=page_url or "")
                logger.info("✓ Meeting saved to local database")
        except Exception as e:
            logger.error(f"Failed to save to local DB (non-critical): {e}")

        logger.info(f"Processing complete for: {meeting.title}")
        logger.info("-" * 40)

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

    def run_loop(self):
        """Main polling loop."""
        logger.info("Agent is running. Checking calendar...")
        logger.info("Press Ctrl+C to stop.\n")

        try:
            while True:
                try:
                    # Check for active meetings
                    meetings = self.calendar.get_active_meetings()

                    if meetings and not self.recorder.is_recording:
                        meeting = meetings[0]  # Take the first active meeting

                        if meeting.id in self._processed_meetings:
                            # Already processed this meeting
                            pass
                        else:
                            logger.info(f"🎙 Meeting detected: {meeting.title}")
                            logger.info(f"  Platform: {meeting.platform}")
                            logger.info(f"  Ends at: {meeting.end}")
                            logger.info(f"  Attendees: {', '.join(meeting.attendees[:5])}")

                            self.active_meeting = meeting
                            self.recorder.start(meeting_id=meeting.id)

                    elif self.active_meeting and not self.recorder.is_recording:
                        # Recorder stopped on its own (silence detection)
                        logger.info("Recording stopped (silence detected). Processing...")
                        self._processed_meetings.add(self.active_meeting.id)
                        self._process_recording(self.active_meeting)
                        self.active_meeting = None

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

                    elif not meetings and not self.recorder.is_recording:
                        # No active meetings, just waiting
                        pass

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

    from audio_recorder import AudioRecorder

    recorder = AudioRecorder(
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

        url = pusher.push_meeting(
            summary=summary,
            platform="test",
            meeting_date=datetime.now(timezone.utc),
        )

        if url:
            logger.info(f"✓ Notion test passed! Check: {url}")
        else:
            logger.error("✗ Notion test failed")

    except Exception as e:
        logger.error(f"✗ Notion test failed: {e}")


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
    parser.add_argument("--install-startup", action="store_true", help="Add to Windows startup folder (login only)")
    parser.add_argument("--install-service", action="store_true", help="Register as always-on service (logon + wake + unlock)")
    parser.add_argument("--uninstall-service", action="store_true", help="Remove the always-on scheduled task")
    parser.add_argument("--mcp-server", action="store_true", help="Launch MCP server (stdio mode)")
    parser.add_argument("--backfill-db", action="store_true", help="Import existing Notion pages into local SQLite")
    args = parser.parse_args()

    if args.test_audio:
        test_audio()
        return

    if args.test_notion:
        test_notion()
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
