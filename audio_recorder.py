"""
System Audio Recorder — captures audio from Windows WASAPI loopback.

This records whatever audio is playing through your speakers/headphones,
which means it captures both sides of a Teams/Zoom call without joining
the meeting as a bot.

Key features:
  - Records in chunks (default 5 min) for reliability
  - Detects silence to auto-stop when meeting ends
  - Saves as WAV files for Whisper API compatibility
  - Runs in a background thread
"""

import logging
import threading
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class AudioRecorder:
    """Records system audio via WASAPI loopback (Windows only)."""

    def __init__(self, output_dir: Path, chunk_duration: int = 300):
        self.output_dir = output_dir
        self.chunk_duration = chunk_duration  # seconds per chunk
        self._is_recording = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.recorded_files: list[Path] = []
        self.meeting_id: str = ""

        # Ensure output directory exists
        self.output_dir.mkdir(parents=True, exist_ok=True)

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._is_recording

    @is_recording.setter
    def is_recording(self, value: bool):
        with self._lock:
            self._is_recording = value

    def _find_loopback_device(self):
        """Find the WASAPI loopback device for system audio capture."""
        import pyaudiowpatch as pyaudio

        p = pyaudio.PyAudio()

        try:
            # Get default WASAPI output device info
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = p.get_device_info_by_index(
                wasapi_info["defaultOutputDevice"]
            )

            # Find the loopback version of the default output device
            for i in range(p.get_device_count()):
                device = p.get_device_info_by_index(i)
                if (
                    device.get("isLoopbackDevice", False)
                    and device["name"].startswith(default_speakers["name"][:30])
                ):
                    logger.info(f"Found loopback device: {device['name']}")
                    return device, p

            # Fallback: find any loopback device
            for i in range(p.get_device_count()):
                device = p.get_device_info_by_index(i)
                if device.get("isLoopbackDevice", False):
                    logger.info(f"Using fallback loopback device: {device['name']}")
                    return device, p

            raise RuntimeError(
                "No WASAPI loopback device found. Make sure you have audio output enabled."
            )
        except Exception:
            p.terminate()
            raise

    def _record_chunk(self, chunk_index: int, device_info: dict, pa_instance) -> Path | None:
        """Record a single chunk of audio."""
        import pyaudiowpatch as pyaudio
        from config import config

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = self.output_dir / f"meeting_{self.meeting_id}_{timestamp}_chunk{chunk_index:03d}.wav"

        channels = int(device_info["maxInputChannels"])
        sample_rate = int(device_info["defaultSampleRate"])
        sample_size = pyaudio.get_sample_size(pyaudio.paInt16)
        chunk_size = 1024
        silence_threshold = config.SILENCE_THRESHOLD

        frames = []
        silence_frames = 0
        max_silence_frames = int((sample_rate / chunk_size) * 30)  # 30 seconds of silence

        try:
            stream = pa_instance.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=sample_rate,
                input=True,
                input_device_index=device_info["index"],
                frames_per_buffer=chunk_size,
            )

            logger.info(f"Recording chunk {chunk_index} → {filename.name}")

            total_frames_needed = int(sample_rate / chunk_size * self.chunk_duration)

            for frame_idx in range(total_frames_needed):
                if self._stop_event.is_set():
                    logger.info("Stop signal received, finishing chunk")
                    break

                data = stream.read(chunk_size, exception_on_overflow=False)
                frames.append(data)

                # Check for silence (auto-stop detection)
                audio_data = np.frombuffer(data, dtype=np.int16).astype(np.float32)
                rms = np.sqrt(np.mean(audio_data**2)) / 32768.0

                if rms < silence_threshold:
                    silence_frames += 1
                else:
                    silence_frames = 0

                # If 30 seconds of continuous silence, the meeting likely ended
                if silence_frames >= max_silence_frames:
                    logger.info("Extended silence detected — meeting may have ended")
                    self._stop_event.set()
                    break

            stream.stop_stream()
            stream.close()

        except Exception as e:
            logger.error(f"Error recording chunk {chunk_index}: {e}")
            return None

        if not frames:
            return None

        # Save to WAV
        try:
            with wave.open(str(filename), "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(sample_size)
                wf.setframerate(sample_rate)
                wf.writeframes(b"".join(frames))

            logger.info(f"Saved chunk: {filename.name} ({len(frames)} frames)")
            return filename

        except Exception as e:
            logger.error(f"Error saving WAV file: {e}")
            return None

    def _recording_loop(self):
        """Main recording loop — runs in a background thread."""
        try:
            device_info, pa_instance = self._find_loopback_device()
        except Exception as e:
            logger.error(f"Cannot start recording: {e}")
            self.is_recording = False
            return

        chunk_index = 0

        try:
            while not self._stop_event.is_set():
                filepath = self._record_chunk(chunk_index, device_info, pa_instance)
                if filepath:
                    self.recorded_files.append(filepath)
                chunk_index += 1

        finally:
            pa_instance.terminate()
            self.is_recording = False
            logger.info(
                f"Recording complete. {len(self.recorded_files)} chunks saved."
            )

    def start(self, meeting_id: str):
        """Start recording in a background thread."""
        if self.is_recording:
            logger.warning("Already recording!")
            return

        self.meeting_id = meeting_id
        self.recorded_files = []
        self._stop_event.clear()
        self.is_recording = True

        self._thread = threading.Thread(target=self._recording_loop, daemon=True)
        self._thread.start()
        logger.info(f"Recording started for meeting: {meeting_id}")

    def stop(self) -> list[Path]:
        """Stop recording and return list of recorded WAV files."""
        if not self.is_recording:
            logger.warning("Not currently recording")
            return self.recorded_files

        logger.info("Stopping recording...")
        self._stop_event.set()

        if self._thread:
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                logger.warning("Recording thread did not stop within timeout")

        self.is_recording = False
        logger.info(f"Recording stopped. Files: {len(self.recorded_files)}")
        return self.recorded_files

    def merge_chunks(self, output_filename: str | None = None) -> Path | None:
        """Merge all recorded chunks into a single WAV file."""
        if not self.recorded_files:
            return None

        if output_filename is None:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_filename = f"meeting_{self.meeting_id}_{timestamp}_full.wav"

        output_path = self.output_dir / output_filename

        try:
            # Read first file to get params
            with wave.open(str(self.recorded_files[0]), "rb") as first:
                params = first.getparams()

            with wave.open(str(output_path), "wb") as output:
                output.setparams(params)
                for filepath in self.recorded_files:
                    with wave.open(str(filepath), "rb") as chunk:
                        output.writeframes(chunk.readframes(chunk.getnframes()))

            logger.info(f"Merged {len(self.recorded_files)} chunks → {output_path.name}")
            return output_path

        except Exception as e:
            logger.error(f"Error merging chunks: {e}")
            return None
