"""
Meeting Pet — floating desktop companion for the Meeting Intelligence Agent (macOS).

A small always-on-top tkinter character (navy + electric blue, neon headphones,
tiny MacBook) that fronts the existing pipeline in-process: recording via
MacAudioRecorder, near-live transcription (short chunks through Whisper as they
land), Orca Claude summarization, SQLite, and verified Notion publishing.
No sockets, no separate daemon: secure local communication is a function call.

Usage:
  python pet_app.py                   # run the pet
  python pet_app.py --install-app     # create ~/Applications/MeetingAssist.app
  python pet_app.py --install-login   # start at login (LaunchAgent)
  python pet_app.py --uninstall-login # remove login item
"""

import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import wave
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import config

logger = logging.getLogger("meeting-pet")

PROJECT_DIR = Path(__file__).absolute().parent
LOCK_FILE = PROJECT_DIR / ".pet.lock"
PREFS_FILE = PROJECT_DIR / ".pet_prefs.json"


def _load_prefs() -> dict:
    try:
        return json.loads(PREFS_FILE.read_text())
    except Exception:
        return {}


def _save_prefs(prefs: dict):
    try:
        PREFS_FILE.write_text(json.dumps(prefs))
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------
NAVY = "#0a1428"
BODY = "#15244a"
BODY_EDGE = "#1d3161"
BLUE = "#2f81f7"
NEON = "#00d4ff"
DIM = "#3a4a6b"
RED = "#ff4d5e"
GREEN = "#2ddf7d"
AMBER = "#ffc24d"
TEXT = "#cfe3ff"

STATE_LABEL = {
    "starting": "starting…", "idle": "idle", "listening": "listening",
    "recording": "recording", "transcribing": "transcribing",
    "processing": "processing", "completed": "done", "error": "error",
    "paused": "paused",
}


def restamp(text: str, offset_seconds: float) -> str:
    """Shift [MM:SS] timestamps in a chunk transcript by an offset."""
    def shift(m):
        total = int(m.group(1)) * 60 + int(m.group(2)) + int(offset_seconds)
        return f"[{total // 60:02d}:{total % 60:02d}]"
    return re.sub(r"\[(\d+):(\d+)\]", shift, text)


def wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path)) as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Pipeline (in-process reuse of the existing agent)
# ---------------------------------------------------------------------------
class PetPipeline:
    """Owns the MeetingAgent components and a recorder; reports state changes
    through a thread-safe queue the UI drains."""

    def __init__(self, events: "queue.Queue"):
        self.events = events
        self.agent = None
        self.recorder = None
        self.current_meeting_id = None
        self.current_title = ""
        self._chunk_texts: dict[int, str] = {}
        self._chunk_offsets: dict[int, float] = {}
        self._failed_chunks: dict[int, str] = {}  # chunk index -> wav path
        self._finishing = False
        self._watcher: threading.Thread | None = None
        self._monitor_stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self.monitoring = False
        self._detect_stop = threading.Event()
        self.local_detection = False
        self.agent_paused = False
        self.ready = False
        threading.Thread(target=self._init_agent, daemon=True).start()

    def _emit(self, kind, **data):
        self.events.put((kind, data))

    def _init_agent(self):
        self._emit("state", state="starting", detail="initializing agent…")
        try:
            from main import MeetingAgent, create_recorder
            self.agent = MeetingAgent()
            self.agent.initialize(processing_only=True)
            self.recorder = create_recorder(
                output_dir=config.RECORDINGS_DIR,
                chunk_duration=config.ASSIST_CHUNK_DURATION,
            )
            self.agent.recorder = self.recorder
            self.ready = True
            self._emit("state", state="idle", detail="ready")
        except SystemExit:
            self._emit("state", state="error", detail="config error — check .env (see meeting_agent.log)")
        except Exception as e:
            logger.exception("Agent init failed")
            self._emit("state", state="error", detail=f"init failed: {e}")

    # -- live transcript -------------------------------------------------

    @property
    def live_transcript(self) -> str:
        return "\n".join(self._chunk_texts[i] for i in sorted(self._chunk_texts))

    def _watch_chunks(self, meeting_id):
        """Transcribe chunks as the recorder finishes them (near-live)."""
        done = 0
        offset = 0.0
        while True:
            files = list(self.recorder.recorded_files)
            recording = self.recorder.is_recording
            while done < len(files):
                path = files[done]
                self._emit("state", state="transcribing",
                           detail=f"chunk {done + 1}")
                try:
                    text = self.agent.transcriber.transcribe_file(path)
                    self._chunk_texts[done] = restamp(text, offset)
                except Exception as e:
                    # Never store placeholder text: it would be published as
                    # the real transcript. _finish retries failed chunks and
                    # falls back to re-transcription from the saved audio.
                    logger.error(f"Live transcription of chunk {done} failed: {e}")
                    self._failed_chunks[done] = str(path)
                self._chunk_offsets[done] = offset
                offset += wav_duration(path)
                done += 1
                # Persist audio paths as they land so a crash or forced quit
                # leaves a recoverable row (recover_stale_recordings picks it up).
                try:
                    self.agent.store._conn.execute(
                        "UPDATE meetings SET audio_files = ? WHERE id = ?",
                        (json.dumps([str(f) for f in files[:done]]), meeting_id))
                    self.agent.store._conn.commit()
                except Exception:
                    logger.exception("Failed to persist chunk list")
                self._emit("transcript")
                if self.recorder.is_recording:
                    state = "paused" if getattr(self.recorder, "is_paused", False) else "recording"
                    self._emit("state", state=state, detail=self.current_title)
            if not recording and done >= len(self.recorder.recorded_files):
                return
            time.sleep(2)

    # -- controls ----------------------------------------------------------

    def start_assist(self, title_prefix="Assisted Call") -> str | None:
        """Start on-demand recording. Returns an error string or None."""
        if not self.ready:
            return "Agent is still starting up"
        if self.recorder.is_recording:
            return "Already recording"
        if self._finishing or (self._watcher and self._watcher.is_alive()):
            # The previous meeting's chunks/watcher are still in flight;
            # starting now would wipe them and contaminate transcripts.
            return "Previous recording is still being processed — try again shortly"
        from calendar_watcher import Meeting

        now = datetime.now(timezone.utc)
        mid = f"manual_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        self.current_meeting_id = mid
        self.current_title = f"{title_prefix} {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        self._chunk_texts, self._chunk_offsets, self._failed_chunks = {}, {}, {}

        meeting = Meeting(id=mid, title=self.current_title, start=now,
                          end=now + timedelta(hours=3), platform="manual")
        self.agent.store.upsert_meeting(meeting, status="recording")
        self.recorder.start(meeting_id=mid)
        self._watcher = threading.Thread(target=self._watch_chunks,
                                         args=(mid,), daemon=True)
        self._watcher.start()
        self._emit("state", state="recording", detail=self.current_title)
        return None

    def stop_assist(self):
        if not self.recorder:
            return
        # Claim the meeting id atomically so a second call is a no-op.
        mid, self.current_meeting_id = self.current_meeting_id, None
        if not mid:
            return
        self._finishing = True
        threading.Thread(target=self._finish, args=(mid,), daemon=True).start()

    def _finish(self, mid):
        try:
            self._finish_inner(mid)
        finally:
            self._finishing = False

    def _finish_inner(self, mid):
        self._emit("state", state="processing", detail="finishing recording…")
        files = self.recorder.stop()
        if self._watcher:
            self._watcher.join(timeout=600)

        store = self.agent.store
        row_update_files = [str(f) for f in files]
        store._conn.execute("UPDATE meetings SET audio_files = ? WHERE id = ?",
                            (json.dumps(row_update_files), mid))
        store._conn.commit()

        # Retry chunks whose live transcription failed, once.
        for idx, path in list(self._failed_chunks.items()):
            try:
                text = self.agent.transcriber.transcribe_file(path)
                self._chunk_texts[idx] = restamp(text, self._chunk_offsets.get(idx, 0.0))
                del self._failed_chunks[idx]
            except Exception as e:
                logger.error(f"Chunk {idx} retry failed: {e}")

        watcher_hung = self._watcher and self._watcher.is_alive()
        if self._failed_chunks or watcher_hung:
            # Never publish a partial transcript as complete. The audio is
            # persisted; set 'recorded' so retry re-transcribes from the WAVs.
            reason = ("live transcription timed out" if watcher_hung
                      else f"{len(self._failed_chunks)} chunk(s) failed transcription")
            store._conn.execute(
                "UPDATE meetings SET status='recorded', error=? WHERE id=?",
                (f"{reason}; audio saved — use Retry Failed Publishing", mid))
            store._conn.commit()
            self._emit("state", state="error", detail=f"{reason} — audio saved, use Retry")
            return

        transcript = self.live_transcript.strip()
        if not transcript:
            store.set_status(mid, "failed", "no audio captured")
            self._emit("state", state="error", detail="no audio captured")
            return

        tpath = self.agent._save_transcript_file(mid, transcript)
        store.set_transcript(mid, transcript, str(tpath))
        self._emit("state", state="processing", detail="summarizing + publishing…")
        ok = self.agent.process_stored_meeting(mid)
        row = store.get_meeting(mid)
        if ok:
            self._emit("state", state="completed", detail="published to Notion")
        else:
            self._emit("state", state="error",
                       detail=(row.get("error") or "processing failed")[:80])

    def pause(self):
        if self.recorder and getattr(self.recorder, "pause", None):
            self.recorder.pause()
            self._emit("state", state="paused", detail=self.current_title)

    def resume(self):
        if self.recorder and getattr(self.recorder, "resume", None):
            self.recorder.resume()
            self._emit("state", state="recording", detail=self.current_title)

    def retry_failed(self):
        def run():
            self._emit("state", state="processing", detail="retrying failed meetings…")
            incomplete = self.agent.store.get_incomplete()
            ok = sum(1 for row in incomplete
                     if self.agent.process_stored_meeting(row["id"]))
            state = "completed" if incomplete and ok == len(incomplete) else \
                    ("idle" if not incomplete else "error")
            self._emit("state", state=state,
                       detail=f"retried: {ok}/{len(incomplete)} published")
        threading.Thread(target=run, daemon=True).start()

    # -- calendar monitoring ----------------------------------------------

    def set_monitoring(self, on: bool) -> str | None:
        if on == self.monitoring:
            return None
        if not on:
            self._monitor_stop.set()
            self.monitoring = False
            return None
        if not self.ready:
            return "Agent is still starting up"
        # Calendar auth can block for minutes (interactive Google sign-in when
        # the refresh token has expired) — NEVER run it on the UI thread.
        threading.Thread(target=self._enable_monitoring, daemon=True).start()
        return None

    def _enable_monitoring(self):
        try:
            if not self.agent.calendar:
                self._emit("state", state="processing",
                           detail="connecting calendar — a sign-in may open")
                from calendar_watcher import create_watcher
                self.agent.calendar = create_watcher(
                    on_device_code=lambda uri, code: self._emit(
                        "device_code", uri=uri, code=code))
        except Exception as e:
            logger.exception("Calendar auth failed")
            self._emit("state", state="error", detail=f"calendar auth failed: {str(e)[:70]}")
            return
        self._monitor_stop.clear()
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor.start()
        self.monitoring = True
        self._emit("state", state="idle", detail="calendar monitoring on")

    def _monitor_loop(self):
        while not self._monitor_stop.is_set():
            try:
                # Guard on assist-mode ownership, not is_recording: _tick must keep
                # running during calendar recordings or it can never stop them at
                # meeting end (its branch ordering is regression-tested).
                if not self.agent_paused and self.current_meeting_id is None:
                    self.agent._tick(self.agent.calendar.get_active_meetings())
            except Exception as e:
                logger.error(f"Monitor loop error: {e}")
            self._monitor_stop.wait(config.POLL_INTERVAL)

    # -- local Teams-call detection (no calendar, no Graph API) -------------

    def set_local_detection(self, on: bool) -> str | None:
        if on == self.local_detection:
            return None
        if not on:
            self._detect_stop.set()
            self.local_detection = False
            self._emit("state", state="idle", detail="call detection off")
            return None
        if not self.ready:
            return "Agent is still starting up"
        try:
            from teams_call_watcher import find_device_id
            dev = find_device_id("Microsoft Teams Audio")
        except Exception as e:
            return f"CoreAudio unavailable: {e}"
        if dev is None:
            return ("No 'Microsoft Teams Audio' device found. Start Teams "
                    "once (it installs its audio device), then retry.")
        self._detect_stop.clear()
        threading.Thread(target=self._detect_loop, args=(dev,),
                         daemon=True).start()
        self.local_detection = True
        self._emit("state", state="listening", detail="watching for Teams calls")
        return None

    def _detect_loop(self, dev):
        from teams_call_watcher import device_is_running, find_device_id
        quiet = 0
        while not self._detect_stop.is_set():
            try:
                running = device_is_running(dev)
            except OSError:
                dev = find_device_id("Microsoft Teams Audio")
                if dev is None:
                    self.local_detection = False
                    self._emit("state", state="error",
                               detail="Teams audio device disappeared")
                    return
                continue
            in_flight = self.current_meeting_id is not None
            recording = self.recorder.is_recording
            if in_flight and not recording:
                # Recorder auto-stopped (silence) — finish processing so the
                # next call never clobbers this meeting's chunks.
                self.stop_assist()
            elif running and not in_flight and not self.agent_paused:
                logger.info("Teams call detected — starting assisted recording")
                self.start_assist(title_prefix="Teams Call")
            elif not running and in_flight and recording:
                quiet += 1
                if quiet >= 3:  # ~15s idle = call over
                    logger.info("Teams call ended — stopping recording")
                    self.stop_assist()
            if running:
                quiet = 0
            self._detect_stop.wait(5)

    # -- status -------------------------------------------------------------

    def status(self) -> dict:
        s = {
            "ready": self.ready,
            "recording": bool(self.recorder and self.recorder.is_recording),
            "paused": bool(self.recorder and getattr(self.recorder, "is_paused", False)),
            "meeting": self.current_title if self.current_meeting_id else "",
            "chunks": len(self.recorder.recorded_files) if self.recorder else 0,
            "transcript_chars": len(self.live_transcript),
            "monitoring": self.monitoring,
            "local_detection": self.local_detection,
            "agent_paused": self.agent_paused,
            "summarizer": type(self.agent.summarizer).__name__ if self.ready else "-",
        }
        if self.ready:
            incomplete = self.agent.store.get_incomplete()
            s["incomplete"] = len(incomplete)
            s["incomplete_titles"] = [r["title"] for r in incomplete[:5]]
        return s

    def latest_summarized(self) -> dict | None:
        if not self.ready:
            return None
        for m in self.agent.store.list_meetings(limit=15):
            full = self.agent.store.get_meeting(m["id"])
            if full and full.get("summary_json"):
                return full
        return None

    def shutdown(self):
        self._monitor_stop.set()
        self._detect_stop.set()
        if self.recorder and self.recorder.is_recording:
            files = self.recorder.stop()
            mid = self.current_meeting_id
            if mid:
                # Persist what was captured so the meeting is retryable after
                # quit instead of stranded forever at status 'recording'.
                try:
                    self.agent.store._conn.execute(
                        "UPDATE meetings SET status='recorded', audio_files=?, "
                        "error='pet quit mid-recording; retry to process' WHERE id=?",
                        (json.dumps([str(f) for f in files]), mid))
                    self.agent.store._conn.commit()
                except Exception:
                    logger.exception("Failed to persist recording on shutdown")


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
class PetApp:
    W, H = 150, 178

    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title("MeetingAssist")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.topmost = True
        # Tk 9 aqua accepts -transparent/systemTransparent but never clears the
        # window, so frames and labels smear. Solid background repaints cleanly.
        canvas_bg = NAVY
        # Video-derived mascot frames (assets/pet_frames). Preferred: a truly
        # transparent AppKit overlay panel (background-free, resizable, floats
        # over every Space). Fallbacks: Tk canvas frames, then the vector pet.
        self.frames = []
        self.overlay = None
        self._prefs = _load_prefs()
        frames_dir = PROJECT_DIR / "assets/pet_frames"
        paths = sorted(frames_dir.glob("frame_*.png")) if frames_dir.exists() else []
        self._detect_restored = False
        if paths:
            try:
                from pet_overlay import PetOverlay
                self.overlay = PetOverlay(paths, 150,
                                          scale=self._prefs.get("scale", 1.0))
            except Exception as e:
                logger.warning(f"AppKit overlay unavailable, using Tk canvas: {e}")
            else:
                logger.info(f"AppKit overlay active: {len(paths)} frames, "
                            f"scale {self._prefs.get('scale', 1.0)}")
            if self.overlay:
                n = len(paths)
            else:
                try:
                    self.frames = [tk.PhotoImage(file=str(p)) for p in paths]
                except tk.TclError:
                    self.frames = []
                n = len(self.frames)
            if n:
                self._seq = list(range(n)) + list(range(n - 2, 0, -1))  # ping-pong
                self._fidx = 0
        if self.frames:
            self.W = self.frames[0].width()
            self.H = self.frames[0].height() + 24

        self.root.update_idletasks()  # let Tk settle before measuring the screen
        screen_w = self.root.winfo_screenwidth()
        self.root.geometry(f"{self.W}x{self.H}+{max(40, screen_w - self.W - 40)}+80")

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H,
                                bg=canvas_bg, highlightthickness=0)
        self.canvas.pack()

        # macOS Tk can drop overrideredirect set before mapping (title bar
        # reappears, e.g. under launchd); re-assert it on the mapped window.
        self.root.update_idletasks()
        self.root.withdraw()
        self.root.overrideredirect(True)
        if self.overlay:
            # The AppKit panel is the pet; Tk root stays hidden and only hosts
            # the menu, dialogs and info windows.
            pass
        else:
            self.root.deiconify()
            # overrideredirect recreates the NSWindow: re-apply attributes
            self.root.attributes("-topmost", True)

        self.state = "starting"
        self.detail = ""
        self.tick = 0
        self._drag = None
        self._moved = False
        self._completed_at = 0.0
        self.transcript_win = None
        self.transcript_text = None

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._dragging)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-2>", self._popup)
        self.canvas.bind("<Button-3>", self._popup)

        self.events: queue.Queue = queue.Queue()
        self.pipeline = PetPipeline(self.events)
        self._build_menu()
        self.root.after(80, self._pump)

    # -- drag / click ----------------------------------------------------

    def _press(self, e):
        self._drag = (e.x, e.y)
        self._moved = False

    def _dragging(self, e):
        if self._drag:
            dx, dy = e.x - self._drag[0], e.y - self._drag[1]
            if abs(dx) + abs(dy) > 3:
                self._moved = True
            self.root.geometry(f"+{self.root.winfo_x() + dx}+{self.root.winfo_y() + dy}")

    def _release(self, e):
        if not self._moved:
            self._popup(e)
        self._drag = None

    def _popup(self, e):
        try:
            self.menu.tk_popup(self.root.winfo_x() + e.x, self.root.winfo_y() + e.y)
        finally:
            self.menu.grab_release()

    # -- menu --------------------------------------------------------------

    def _build_menu(self):
        tk = self.tk
        m = tk.Menu(self.root, tearoff=0)

        assist = tk.Menu(m, tearoff=0)
        assist.add_command(label="Assist My Current Call", command=self.cmd_assist)
        assist.add_command(label="Start Meeting Recording", command=self.cmd_assist)
        assist.add_command(label="Stop Recording", command=self.cmd_stop)
        assist.add_command(label="Pause Recording", command=self.pipeline.pause)
        assist.add_command(label="Resume Recording", command=self.pipeline.resume)
        assist.add_command(label="Show Recording Status", command=self.cmd_status)
        m.add_cascade(label="Meeting Assistance", menu=assist)

        intel = tk.Menu(m, tearoff=0)
        intel.add_command(label="View Live Transcript", command=self.cmd_transcript)
        intel.add_command(label="View Latest Meeting Summary", command=self.cmd_summary)
        intel.add_command(label="View Action Items", command=self.cmd_actions)
        intel.add_command(label="View Key Decisions", command=self.cmd_decisions)
        intel.add_command(label="Search Past Meetings / History", command=self.cmd_history)
        m.add_cascade(label="Meeting Intelligence", menu=intel)

        notion = tk.Menu(m, tearoff=0)
        notion.add_command(label="Open Latest Meeting in Notion", command=self.cmd_open_notion)
        notion.add_command(label="Publish / Retry Failed Publishing", command=self.pipeline.retry_failed)
        notion.add_command(label="Show Notion Sync Status", command=self.cmd_status)
        m.add_cascade(label="Notion", menu=notion)

        agent = tk.Menu(m, tearoff=0)
        agent.add_command(label="Enable Call Detection (no calendar)",
                          command=lambda: self.cmd_local_detect(True))
        agent.add_command(label="Disable Call Detection",
                          command=lambda: self.cmd_local_detect(False))
        agent.add_command(label="Enable Meeting Monitoring", command=lambda: self.cmd_monitor(True))
        agent.add_command(label="Disable Meeting Monitoring", command=lambda: self.cmd_monitor(False))
        agent.add_command(label="Pause Agent", command=lambda: self.cmd_pause_agent(True))
        agent.add_command(label="Resume Agent", command=lambda: self.cmd_pause_agent(False))
        agent.add_command(label="View Agent Status / Dashboard", command=self.cmd_status)
        agent.add_command(label="Open Project Folder",
                          command=lambda: subprocess.run(["open", str(PROJECT_DIR)]))
        agent.add_separator()
        agent.add_command(label="Start Pet at Login", command=lambda: self._login(True))
        agent.add_command(label="Don't Start at Login", command=lambda: self._login(False))
        m.add_cascade(label="Agent Controls", menu=agent)

        size = tk.Menu(m, tearoff=0)
        for pct in (60, 80, 100, 130, 160):
            size.add_command(label=f"{pct}%",
                             command=lambda p=pct: self.cmd_size(p / 100))
        m.add_separator()
        m.add_cascade(label="Pet Size", menu=size)
        m.add_command(label="Toggle Always-on-Top", command=self.cmd_topmost)
        m.add_command(label="Hide for 5 Minutes", command=self.cmd_hide)
        m.add_command(label="Quit Meeting Pet", command=self.cmd_quit)
        self.menu = m

    # -- commands ------------------------------------------------------------

    def _msg(self, title, text):
        from tkinter import messagebox
        messagebox.showinfo(title, text, parent=self.root)

    def cmd_assist(self):
        from tkinter import messagebox
        if not messagebox.askyesno(
                "Start meeting assistance?",
                "This records system/call audio on this Mac and processes it "
                "(Whisper transcription, Claude summary, Notion notes).\n\n"
                "Make sure recording this conversation is OK with everyone "
                "and allowed by your organization.\n\nStart recording?",
                parent=self.root):
            return
        err = self.pipeline.start_assist()
        if err:
            self._msg("Meeting Pet", err)
        else:
            self.cmd_transcript()

    def cmd_stop(self):
        self.pipeline.stop_assist()

    def cmd_local_detect(self, on):
        from tkinter import messagebox
        if on and not messagebox.askyesno(
                "Enable local call detection?",
                "The pet will watch the 'Microsoft Teams Audio' device and "
                "automatically record whenever a Teams call is active on this "
                "Mac — no calendar access needed.\n\n"
                "Recording may require the other participants' consent under "
                "your local law and organization policy.\n\nEnable?",
                parent=self.root):
            return
        err = self.pipeline.set_local_detection(on)
        if err:
            self._msg("Call detection", err)
            return
        # Persist so a pet restart (or crash) never silently disarms it.
        self._prefs["call_detection"] = on
        _save_prefs(self._prefs)
        if on:
            self._msg("Call detection",
                      "Watching for Teams calls. Recording starts when a call "
                      "becomes active and stops ~15s after it ends.\n"
                      "This stays on across pet restarts.")

    def cmd_monitor(self, on):
        err = self.pipeline.set_monitoring(on)
        if err:
            self._msg("Meeting monitoring", err)
        elif on:
            self._msg("Meeting monitoring",
                      "Connecting to your calendar in the background.\n"
                      "If your Google sign-in has expired, a browser page will "
                      "open — complete it there. The pet stays responsive.")
        else:
            self._msg("Meeting monitoring", "Calendar monitoring disabled")

    def cmd_pause_agent(self, paused):
        self.pipeline.agent_paused = paused
        if paused and self.pipeline.recorder and self.pipeline.recorder.is_recording:
            self.pipeline.pause()
        self._set_state("paused" if paused else "idle",
                        "agent paused" if paused else "ready")

    def cmd_topmost(self):
        self.topmost = not self.topmost
        if self.overlay:
            self.overlay.panel.setLevel_(25 if self.topmost else 0)
        else:
            self.root.attributes("-topmost", self.topmost)

    def cmd_hide(self):
        if self.overlay:
            self.overlay.hide()
            self.root.after(5 * 60 * 1000, self.overlay.show)
        else:
            self.root.withdraw()
            self.root.after(5 * 60 * 1000, self.root.deiconify)

    def cmd_quit(self):
        if self.overlay:
            self.overlay.close()
        self.pipeline.shutdown()
        try:
            LOCK_FILE.unlink(missing_ok=True)
        finally:
            self.root.destroy()

    def _login(self, enable):
        try:
            msg = install_login() if enable else uninstall_login()
            self._msg("Start at login", msg)
        except Exception as e:
            self._msg("Start at login", f"Failed: {e}")

    # -- info windows ----------------------------------------------------------

    def _text_window(self, title, content, live=False):
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=NAVY)
        win.geometry("560x420")
        win.attributes("-topmost", True)

        top = tk.Frame(win, bg=NAVY)
        top.pack(fill="x", padx=8, pady=6)
        search_var = tk.StringVar()
        entry = tk.Entry(top, textvariable=search_var, bg=BODY, fg=TEXT,
                         insertbackground=TEXT, width=28)
        entry.pack(side="left")

        text = tk.Text(win, bg=NAVY, fg=TEXT, wrap="word", insertbackground=TEXT,
                       font=("Menlo", 11), borderwidth=0, padx=10, pady=8)
        text.pack(fill="both", expand=True)
        text.insert("1.0", content)
        text.tag_configure("hit", background=BLUE, foreground="white")

        def find():
            text.tag_remove("hit", "1.0", "end")
            needle = search_var.get()
            if not needle:
                return
            idx = "1.0"
            while True:
                idx = text.search(needle, idx, nocase=True, stopindex="end")
                if not idx:
                    break
                end = f"{idx}+{len(needle)}c"
                text.tag_add("hit", idx, end)
                idx = end
            hits = text.tag_ranges("hit")
            if hits:
                text.see(hits[0])

        def copy_all():
            self.root.clipboard_clear()
            self.root.clipboard_append(text.get("1.0", "end-1c"))

        def export():
            from tkinter import filedialog
            path = filedialog.asksaveasfilename(
                defaultextension=".txt", initialfile=f"{title}.txt", parent=win)
            if path:
                Path(path).write_text(text.get("1.0", "end-1c"), encoding="utf-8")

        tk.Button(top, text="Find", command=find).pack(side="left", padx=4)
        tk.Button(top, text="Copy", command=copy_all).pack(side="left", padx=4)
        tk.Button(top, text="Export…", command=export).pack(side="left", padx=4)
        if live:
            self.transcript_win, self.transcript_text = win, text
            win.protocol("WM_DELETE_WINDOW",
                         lambda: (setattr(self, "transcript_win", None), win.destroy()))
        return win, text

    def cmd_transcript(self):
        status = self.pipeline.status()
        header = (f"Recording: {status['recording']}  Paused: {status['paused']}  "
                  f"Chunks: {status['chunks']}\n{'-' * 60}\n")
        content = header + (self.pipeline.live_transcript or "(no live transcript yet)")
        if self.transcript_win:
            self._refresh_transcript()
        else:
            self._text_window("Live Transcript", content, live=True)

    def _refresh_transcript(self):
        if not (self.transcript_win and self.transcript_text):
            return
        status = self.pipeline.status()
        header = (f"Recording: {status['recording']}  Paused: {status['paused']}  "
                  f"Chunks: {status['chunks']}\n{'-' * 60}\n")
        t = self.transcript_text
        t.delete("1.0", "end")
        t.insert("1.0", header + (self.pipeline.live_transcript or "(no live transcript yet)"))
        t.see("end")

    def cmd_open_notion(self):
        m = self.pipeline.latest_summarized()
        if m and m.get("notion_url"):
            webbrowser.open(m["notion_url"])
        else:
            self._msg("Notion", "No published meeting yet.")

    def cmd_summary(self):
        m = self.pipeline.latest_summarized()
        if not m:
            self._msg("Summary", "No summarized meetings yet.")
            return
        import json as _json
        s = _json.loads(m["summary_json"])
        lines = [f"# {m['title']}", f"{m['start_time']}  ·  {m.get('platform','')}", ""]
        lines += ["== Executive summary ==", s.get("summary", ""), ""]
        if s.get("discussion_topics"):
            lines.append("== Key discussion points ==")
            lines += [f"• {t.get('topic')}: {t.get('details','')}" for t in s["discussion_topics"]]
            lines.append("")
        if s.get("key_decisions"):
            lines.append("== Decisions ==")
            lines += [f"• {d}" for d in s["key_decisions"]]
            lines.append("")
        if s.get("action_items"):
            lines.append("== Action items ==")
            for a in s["action_items"]:
                lines.append(f"☐ {a.get('task')} — owner: {a.get('owner') or 'Not specified'}"
                             f" · due: {a.get('due') or 'Not specified'}")
            lines.append("")
        if s.get("risks_and_blockers"):
            lines.append("== Risks and blockers ==")
            lines += [f"• {r}" for r in s["risks_and_blockers"]]
            lines.append("")
        if s.get("unresolved_questions"):
            lines.append("== Unresolved questions ==")
            lines += [f"• {q}" for q in s["unresolved_questions"]]
        win, _ = self._text_window("Latest Meeting Summary", "\n".join(lines))
        if m.get("notion_url"):
            self.tk.Button(win, text="Open in Notion",
                           command=lambda: webbrowser.open(m["notion_url"])).pack(pady=4)

    def cmd_actions(self):
        items = self.pipeline.agent.store.get_action_items(status="open") if self.pipeline.ready else []
        lines = [f"☐ {i['task']} — owner: {i['owner'] or 'Not specified'} · "
                 f"due: {i['deadline'] or 'Not specified'}\n   ({i['meeting_title']}, {i['meeting_date'][:10]})"
                 for i in items]
        self._text_window("Open Action Items", "\n".join(lines) or "No open action items.")

    def cmd_decisions(self):
        lines = []
        if self.pipeline.ready:
            for m in self.pipeline.agent.store.list_meetings(limit=15):
                full = self.pipeline.agent.store.get_meeting(m["id"])
                if full and full.get("key_decisions"):
                    lines.append(f"# {m['title']} ({m['start_time'][:10]})")
                    lines += [f"• {d}" for d in full["key_decisions"]]
                    lines.append("")
        self._text_window("Key Decisions", "\n".join(lines) or "No decisions recorded.")

    def cmd_history(self):
        if not self.pipeline.ready:
            self._msg("Meeting Pet", "Agent is still starting up")
            return
        from tkinter import simpledialog
        q = simpledialog.askstring("Search meetings",
                                   "Keywords (empty = recent meetings):",
                                   parent=self.root)
        if q is None:
            return
        store = self.pipeline.agent.store
        if q.strip():
            rows = store.search_meetings(q.strip(), limit=20)
        else:
            rows = store.list_meetings(limit=20)
        lines = []
        for r in rows:
            lines.append(f"# {r['title']}  ({(r.get('start_time') or '')[:16]})")
            snippet = r.get("match_snippet") or (r.get("summary") or "")[:200]
            lines.append(f"  {snippet}")
            if r.get("notion_url"):
                lines.append(f"  {r['notion_url']}")
            lines.append(f"  id: {r['id']}")
            lines.append("")
        self._text_window("Meeting History", "\n".join(lines) or "No meetings found.")

    def cmd_status(self):
        s = self.pipeline.status()
        lines = [
            f"Agent ready:        {s['ready']}",
            f"State:              {self.state} — {self.detail}",
            f"Recording:          {s['recording']} (paused: {s['paused']})",
            f"Current meeting:    {s['meeting'] or '-'}",
            f"Chunks captured:    {s['chunks']}",
            f"Live transcript:    {s['transcript_chars']} chars",
            f"Calendar monitor:   {s['monitoring']}",
            f"Call detection:     {s['local_detection']}",
            f"Agent paused:       {s['agent_paused']}",
            f"Summarizer:         {s['summarizer']}",
        ]
        if s.get("incomplete") is not None:
            lines.append(f"Unpublished:        {s['incomplete']}")
            lines += [f"  · {t}" for t in s.get("incomplete_titles", [])]
        self._text_window("Agent Status", "\n".join(lines))

    # -- state + animation -------------------------------------------------

    def _set_state(self, state, detail=""):
        self.state = state
        self.detail = detail
        if state == "completed":
            self._completed_at = time.time()

    def _pump(self):
        try:
            self._pump_once()
        except Exception:
            logger.exception("pet pump error")
        self.root.after(120, self._pump)

    def _pump_once(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "state":
                    self._set_state(data["state"], data.get("detail", ""))
                elif kind == "transcript":
                    self._refresh_transcript()
                elif kind == "device_code":
                    webbrowser.open(data["uri"])
                    self._text_window(
                        "Microsoft sign-in",
                        f"A browser page opened: {data['uri']}\n\n"
                        f"Enter this code there:\n\n        {data['code']}\n\n"
                        "(Use the Copy button, then paste just the code.)\n"
                        "Monitoring starts automatically once you finish.")
        except queue.Empty:
            pass
        if self.state == "completed" and time.time() - self._completed_at > 4:
            self._set_state("idle", "ready")
        self.tick += 1
        if self.overlay:
            self._poll_overlay()
        self._draw()

    def _draw(self):
        if self.overlay:
            self._draw_overlay()
        elif self.frames:
            self._draw_frames()
        else:
            self._draw_vector()

    def _draw_overlay(self):
        st = self.state
        if st not in ("paused", "starting", "error"):
            self._fidx = (self._fidx + 1) % len(self._seq)
        rgb = {"error": (1.0, 0.30, 0.37), "recording": (1.0, 0.30, 0.37),
               "completed": (0.18, 0.87, 0.49),
               "paused": (1.0, 0.76, 0.30)}.get(st, (0.81, 0.89, 1.0))
        self.overlay.render(self._seq[self._fidx], STATE_LABEL.get(st, st),
                            rgb, st == "paused",
                            st == "recording" and (self.tick % 10) < 6)

    def _poll_overlay(self):
        """Runs inside the Tk timer: safe frame for Tk calls."""
        pt = self.overlay.take_click()
        if pt:
            x, y = self.overlay.tk_pointer_coords(*pt)
            try:
                self.menu.tk_popup(x, y)
            finally:
                self.menu.grab_release()
        # Re-arm call detection once the agent is up (persisted preference).
        if (not self._detect_restored and self.pipeline.ready
                and self._prefs.get("call_detection")):
            self._detect_restored = True
            err = self.pipeline.set_local_detection(True)
            if err:
                logger.warning(f"Could not restore call detection: {err}")

    def cmd_size(self, scale):
        if not self.overlay:
            self._msg("Pet size", "Resizing needs the transparent overlay "
                                  "(pyobjc + assets/pet_frames).")
            return
        self.overlay.set_scale(scale)
        self._prefs["scale"] = scale
        _save_prefs(self._prefs)

    def _draw_frames(self):
        c = self.canvas
        c.delete("all")
        st = self.state
        t = self.tick
        if st not in ("paused", "starting", "error"):
            self._fidx = (self._fidx + 1) % len(self._seq)
        img = self.frames[self._seq[self._fidx]]
        c.create_image(self.W // 2, 0, image=img, anchor="n")

        if st == "recording":
            r = 4 + ((t % 8) / 8) * 2
            c.create_oval(self.W - 20 - r, 12 - r + 6, self.W - 20 + r, 12 + r + 6,
                          fill=RED if (t % 10) < 6 else NAVY, outline=RED)
        elif st == "completed":
            c.create_line(self.W - 34, 18, self.W - 27, 25, self.W - 14, 8,
                          fill=GREEN, width=4)
        elif st == "error" and (t % 8) < 5:
            c.create_line(self.W - 32, 8, self.W - 14, 26, fill=RED, width=4)
            c.create_line(self.W - 14, 8, self.W - 32, 26, fill=RED, width=4)
        if st == "paused":
            c.create_rectangle(0, 0, self.W, self.H, fill=NAVY,
                               stipple="gray50", outline="")

        color = {"error": RED, "recording": RED, "completed": GREEN,
                 "paused": AMBER}.get(st, TEXT)
        c.create_text(self.W / 2, self.H - 11, text=STATE_LABEL.get(st, st),
                      fill=color, font=("Helvetica", 11, "bold"))

    def _draw_vector(self):
        import math
        c = self.canvas
        c.delete("all")
        t = self.tick
        st = self.state
        dim = st in ("paused", "starting")
        body = DIM if dim else BODY
        accent = DIM if dim else BLUE

        # Headphone glow per state
        if st in ("listening", "recording"):
            pulse = (math.sin(t / 3) + 1) / 2
            neon = NEON if pulse > 0.5 else BLUE
        elif dim:
            neon = DIM
        else:
            neon = NEON

        breathe = math.sin(t / 8) * 1.5 if st == "idle" else 0

        # Body
        x0, y0, x1, y1 = 35, 42 + breathe, 115, 118 + breathe
        c.create_oval(x0, y0, x1, y1, fill=body, outline=BODY_EDGE, width=2)

        # Eyes (blink every ~4s)
        blink = (t % 33) < 2
        for ex in (60, 90):
            if blink:
                c.create_line(ex - 6, 74 + breathe, ex + 6, 74 + breathe,
                              fill=NEON, width=2)
            else:
                c.create_oval(ex - 6, 68 + breathe, ex + 6, 80 + breathe,
                              fill=NAVY, outline=accent)
                c.create_oval(ex - 2.5, 71.5 + breathe, ex + 2.5, 76.5 + breathe,
                              fill=neon, outline="")

        # Neon headphones
        c.create_arc(38, 34 + breathe, 112, 100 + breathe, start=20, extent=140,
                     style="arc", outline=neon, width=4)
        for hx in (36, 100):
            c.create_oval(hx, 62 + breathe, hx + 14, 86 + breathe,
                          fill=BODY_EDGE, outline=neon, width=3)

        # Tiny MacBook
        c.create_polygon(52, 128, 98, 128, 104, 142, 46, 142,
                         fill="#8d93a5" if not dim else DIM, outline="#656b7d")
        screen = NEON if st in ("transcribing", "processing") and (t % 6) < 3 else BLUE
        c.create_rectangle(56, 106, 94, 128, fill=NAVY,
                           outline=screen if not dim else DIM, width=2)
        if st == "transcribing":
            dots = (t // 2) % 4
            c.create_text(75, 117, text="." * dots, fill=NEON, font=("Menlo", 12, "bold"))
        elif st == "processing":
            ang = (t * 25) % 360
            c.create_arc(66, 109, 84, 126, start=ang, extent=90, style="arc",
                         outline=NEON, width=2)
        elif st == "recording":
            r = 3 + ((t % 8) / 8) * 2
            c.create_oval(75 - r, 117 - r, 75 + r, 117 + r, fill=RED, outline="")
        elif st == "completed":
            c.create_line(66, 117, 73, 123, 86, 109, fill=GREEN, width=3)
        elif st == "error":
            if (t % 8) < 5:
                c.create_line(68, 110, 82, 124, fill=RED, width=3)
                c.create_line(82, 110, 68, 124, fill=RED, width=3)

        # Recording halo
        if st == "recording":
            c.create_oval(118, 46, 128, 56, fill=RED if (t % 10) < 6 else NAVY,
                          outline=RED)

        # Status label
        color = {"error": RED, "recording": RED, "completed": GREEN,
                 "paused": AMBER}.get(st, TEXT)
        c.create_text(self.W / 2, 158, text=STATE_LABEL.get(st, st),
                      fill=color, font=("Helvetica", 11, "bold"))

    def run(self):
        self.root.mainloop()


# ---------------------------------------------------------------------------
# Install helpers
# ---------------------------------------------------------------------------
PLIST_PATH = Path.home() / "Library/LaunchAgents/com.meetingassistance.pet.plist"
APP_NAME = "MeetingAssist"
APP_PATH = Path.home() / f"Applications/{APP_NAME}.app"
LAUNCHER = APP_PATH / "Contents/MacOS" / APP_NAME


def install_login() -> str:
    if not LAUNCHER.exists():
        install_app()
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.meetingassistance.pet</string>
  <key>ProgramArguments</key><array>
    <string>{LAUNCHER}</string>
  </array>
  <key>WorkingDirectory</key><string>{PROJECT_DIR}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key>
    <string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/Applications/Orca.app/Contents/Resources/bin</string>
  </dict>
  <key>StandardOutPath</key><string>{PROJECT_DIR / 'meeting_pet.log'}</string>
  <key>StandardErrorPath</key><string>{PROJECT_DIR / 'meeting_pet.log'}</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "unload", str(PLIST_PATH)], capture_output=True)
    subprocess.run(["launchctl", "load", str(PLIST_PATH)], capture_output=True)
    return f"Installed: pet starts at login ({PLIST_PATH.name})"


def uninstall_login() -> str:
    subprocess.run(["launchctl", "unload", str(PLIST_PATH)], capture_output=True)
    PLIST_PATH.unlink(missing_ok=True)
    return "Removed login item"


def install_app() -> str:
    macos = APP_PATH / "Contents/MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    (APP_PATH / "Contents/Info.plist").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>{APP_NAME}</string>
  <key>CFBundleIdentifier</key><string>com.meetingassistance.pet</string>
  <key>CFBundleExecutable</key><string>{APP_NAME}</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>{APP_NAME} records meeting audio you explicitly start recording.</string>
</dict></plist>
""")
    # A real copy of the python GUI stub named {APP_NAME}: the kernel takes the
    # process name from the executed file, so ps/Activity Monitor show
    # MeetingAssist instead of Python. Same dir as .venv/bin/python → venv applies.
    import shutil
    runtime = PROJECT_DIR / ".venv/bin" / APP_NAME
    if not runtime.exists():
        shutil.copy2(os.path.realpath(PROJECT_DIR / ".venv/bin/python"), runtime)
    LAUNCHER.write_text(f"""#!/bin/zsh
cd "{PROJECT_DIR}"
exec "{runtime}" pet_app.py
""")
    LAUNCHER.chmod(0o755)
    return f"Created {APP_PATH} — launch it from Finder or Spotlight"


def acquire_lock() -> bool:
    """One pet at a time."""
    try:
        import psutil
        if LOCK_FILE.exists():
            pid = int(LOCK_FILE.read_text().strip() or 0)
            if pid and psutil.pid_exists(pid):
                return False
    except Exception:
        pass
    LOCK_FILE.write_text(str(os.getpid()))
    return True


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    # Native-level fatals (e.g. GIL aborts) leave no Python traceback;
    # faulthandler writes the stacks of every thread to a crash file.
    import faulthandler
    try:
        crash_log = open(PROJECT_DIR / ".pet_crash.log", "a")
        faulthandler.enable(file=crash_log)
    except Exception:
        pass
    if "--install-login" in sys.argv:
        print(install_login())
        return
    if "--uninstall-login" in sys.argv:
        print(uninstall_login())
        return
    if "--install-app" in sys.argv:
        print(install_app())
        return
    if not acquire_lock():
        print("Meeting Pet is already running.")
        return
    try:
        PetApp().run()
    finally:
        LOCK_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
