"""
macOS System Audio Recorder — Core Audio capture via sounddevice.

Device selection, best first:
  1. MAC_AUDIO_DEVICE from .env (substring match on input device names)
  2. A loopback-style device: "Microsoft Teams Audio" (Teams' own virtual
     device, carries both sides of a Teams call), BlackHole, or an
     aggregate/loopback device
  3. The default microphone (fallback — on headphone calls this captures
     only your side; install BlackHole for full Zoom capture)

Same public interface as the Windows AudioRecorder (start / stop /
is_recording / recorded_files / merge_chunks), plus pause() / resume().
macOS asks for microphone permission on first use (TCC prompt).
"""

import logging
import threading
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from audio_recorder import AudioRecorder

logger = logging.getLogger(__name__)

# Devices that carry both call sides, in preference order
LOOPBACK_HINTS = ("microsoft teams audio", "blackhole", "loopback", "aggregate")


def find_input_device(preferred: str = "") -> tuple[int, dict]:
    """Pick the best input device. Returns (index, device_info)."""
    import sounddevice as sd

    devices = sd.query_devices()
    inputs = [(i, d) for i, d in enumerate(devices) if d["max_input_channels"] > 0]
    if not inputs:
        raise RuntimeError("No audio input devices found")

    if preferred:
        for i, d in inputs:
            if preferred.lower() in d["name"].lower():
                return i, d
        logger.warning(f"MAC_AUDIO_DEVICE '{preferred}' not found; falling back")

    for hint in LOOPBACK_HINTS:
        for i, d in inputs:
            if hint in d["name"].lower():
                return i, d

    default_in = sd.default.device[0]
    if default_in is not None and default_in >= 0:
        d = sd.query_devices(default_in)
        if d["max_input_channels"] > 0:
            logger.warning(
                "No loopback device found — recording from the microphone "
                f"('{d['name']}'). Only your side of a headphone call is "
                "captured; install BlackHole for full system audio."
            )
            return default_in, d
    return inputs[0]


class MacAudioRecorder(AudioRecorder):
    """Records meeting audio on macOS. Reuses the base class's thread
    management, chunk bookkeeping, and merge_chunks."""

    def __init__(self, output_dir: Path, chunk_duration: int = 300,
                 device_name: str = ""):
        super().__init__(output_dir=output_dir, chunk_duration=chunk_duration)
        self.device_name = device_name
        self._pause_event = threading.Event()

    # -- pause / resume -------------------------------------------------

    @property
    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def pause(self):
        if self.is_recording and not self.is_paused:
            self._pause_event.set()
            logger.info("Recording paused")

    def resume(self):
        if self.is_paused:
            self._pause_event.clear()
            logger.info("Recording resumed")

    def start(self, meeting_id: str):
        self._pause_event.clear()
        super().start(meeting_id)

    # -- capture --------------------------------------------------------

    def _recording_loop(self):
        import sounddevice as sd
        from config import config

        try:
            device_index, device_info = find_input_device(self.device_name)
            channels = min(2, int(device_info["max_input_channels"]))
            sample_rate = int(device_info["default_sample_rate"]) \
                if "default_sample_rate" in device_info else int(device_info["default_samplerate"])
            logger.info(f"Recording from: {device_info['name']} "
                        f"({channels}ch @ {sample_rate}Hz)")
        except Exception as e:
            logger.error(f"Cannot start recording: {e}")
            self.is_recording = False
            return

        blocksize = 1024
        silence_threshold = config.SILENCE_THRESHOLD
        max_silence_blocks = int((sample_rate / blocksize) * 30)  # 30s
        chunk_index = 0

        try:
            with sd.InputStream(device=device_index, channels=channels,
                                samplerate=sample_rate, dtype="int16",
                                blocksize=blocksize) as stream:
                while not self._stop_event.is_set():
                    filepath = self._record_one_chunk(
                        stream, chunk_index, channels, sample_rate,
                        blocksize, silence_threshold, max_silence_blocks)
                    if filepath:
                        self.recorded_files.append(filepath)
                    chunk_index += 1
        except Exception as e:
            logger.error(f"Recording failed: {e}")
        finally:
            self.is_recording = False
            logger.info(f"Recording complete. {len(self.recorded_files)} chunks saved.")

    def _record_one_chunk(self, stream, chunk_index, channels, sample_rate,
                          blocksize, silence_threshold, max_silence_blocks):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = self.output_dir / f"meeting_{self.meeting_id}_{timestamp}_chunk{chunk_index:03d}.wav"

        frames = []
        silence_blocks = 0
        blocks_needed = int(sample_rate / blocksize * self.chunk_duration)

        logger.info(f"Recording chunk {chunk_index} → {filename.name}")

        try:
            for _ in range(blocks_needed):
                if self._stop_event.is_set():
                    break

                data, _overflowed = stream.read(blocksize)

                if self._pause_event.is_set():
                    continue  # keep the stream warm, drop the audio

                frames.append(data.tobytes())

                rms = np.sqrt(np.mean(data.astype(np.float32) ** 2)) / 32768.0
                if rms < silence_threshold:
                    silence_blocks += 1
                else:
                    silence_blocks = 0
                if silence_blocks >= max_silence_blocks:
                    logger.info("Extended silence detected — meeting may have ended")
                    self._stop_event.set()
                    break
        except Exception as e:
            # Device vanished mid-chunk (Bluetooth headset off at call end,
            # aggregate device reconfigured). Save what was captured instead
            # of discarding up to a whole chunk of audio.
            logger.error(f"Audio stream failed mid-chunk: {e}; saving partial chunk")
            self._stop_event.set()

        if not frames:
            return None

        try:
            with wave.open(str(filename), "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(2)  # int16
                wf.setframerate(sample_rate)
                wf.writeframes(b"".join(frames))
            logger.info(f"Saved chunk: {filename.name} ({len(frames)} blocks)")
            return filename
        except Exception as e:
            logger.error(f"Error saving WAV file: {e}")
            return None
