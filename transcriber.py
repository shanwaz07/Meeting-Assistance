"""
Transcriber + Summarizer — processes recorded meeting audio.

Pipeline:
  1. Split audio into ≤25MB chunks (Whisper API limit)
  2. Send each chunk to OpenAI Whisper for transcription
  3. Combine transcripts
  4. Send full transcript to GPT for structured summary
  5. Return: summary, action items, key decisions, attendees
"""

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from openai import OpenAI

from config import config

logger = logging.getLogger(__name__)

# Whisper API file size limit
MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 MB


@dataclass
class MeetingSummary:
    """Structured meeting intelligence produced by the summarizer (Orca Claude or GPT)."""
    title: str = ""
    summary: str = ""
    key_decisions: list[str] = field(default_factory=list)
    action_items: list[dict] = field(default_factory=list)  # {task, owner, due, priority, status}
    attendees_mentioned: list[str] = field(default_factory=list)
    topics_discussed: list[str] = field(default_factory=list)
    discussion_topics: list[dict] = field(default_factory=list)  # {topic, details}
    risks_and_blockers: list[str] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    follow_up: list[str] = field(default_factory=list)
    follow_up_date: str = ""
    transcript_conflicts: list[str] = field(default_factory=list)  # cross-source disagreements
    transcript: str = ""
    sentiment: str = ""
    key_quotes: list[str] = field(default_factory=list)


class Transcriber:
    """Handles Whisper transcription of audio files."""

    def __init__(self):
        self.client = OpenAI(api_key=config.OPENAI_API_KEY)

    def transcribe_file(self, audio_path: Path) -> str:
        """Transcribe a single audio file using Whisper API. Splits if >25MB."""
        file_size = audio_path.stat().st_size

        if file_size > MAX_FILE_SIZE:
            logger.info(f"File too large ({file_size / 1e6:.1f}MB), splitting...")
            return self._transcribe_large_file(audio_path)

        return self._transcribe_single(audio_path)

    def _transcribe_single(self, audio_path: Path) -> str:
        """Transcribe a single audio file (must be <=25MB)."""
        file_size = audio_path.stat().st_size
        logger.info(f"Transcribing: {audio_path.name} ({file_size / 1e6:.1f}MB)")

        try:
            with open(audio_path, "rb") as f:
                kwargs = {}
                if config.WHISPER_LANGUAGE:
                    # Pin the language: on noisy/faint audio Whisper's
                    # auto-detect hallucinates random languages per chunk.
                    kwargs["language"] = config.WHISPER_LANGUAGE
                response = self.client.audio.transcriptions.create(
                    model=config.WHISPER_MODEL,
                    file=f,
                    response_format="verbose_json",
                    timestamp_granularities=["segment"],
                    **kwargs,
                )

            # Extract text with timestamps
            # Newer OpenAI SDK returns segment objects with attributes, not dicts
            segments = response.segments if hasattr(response, "segments") else []
            if segments:
                lines = []
                for seg in segments:
                    seg_start = seg.start if hasattr(seg, "start") else seg["start"]
                    seg_text = seg.text if hasattr(seg, "text") else seg["text"]
                    start_min = int(seg_start // 60)
                    start_sec = int(seg_start % 60)
                    lines.append(f"[{start_min:02d}:{start_sec:02d}] {seg_text.strip()}")
                return "\n".join(lines)
            else:
                return response.text

        except Exception as e:
            # A silent "" here published transcripts with invisible holes; fail the
            # stage instead so --retry-failed re-transcribes from the kept WAVs.
            logger.error(f"Transcription failed for {audio_path.name}: {e}")
            raise

    def _transcribe_large_file(self, audio_path: Path) -> str:
        """Split and transcribe files larger than 25MB."""
        import wave

        with wave.open(str(audio_path), "rb") as wf:
            params = wf.getparams()
            total_frames = wf.getnframes()
            frame_rate = wf.getframerate()
            sample_width = wf.getsampwidth()
            channels = wf.getnchannels()

        # Calculate frames per 20MB chunk (leaving room for WAV header)
        bytes_per_frame = sample_width * channels
        frames_per_chunk = int(20 * 1024 * 1024 / bytes_per_frame)

        transcripts = []
        chunk_idx = 0
        offset = 0

        while offset < total_frames:
            chunk_end = min(offset + frames_per_chunk, total_frames)
            chunk_path = audio_path.parent / f"_tmp_chunk_{chunk_idx}.wav"

            with wave.open(str(audio_path), "rb") as wf:
                wf.setpos(offset)
                chunk_data = wf.readframes(chunk_end - offset)

            with wave.open(str(chunk_path), "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(sample_width)
                wf.setframerate(frame_rate)
                wf.writeframes(chunk_data)

            # Transcribe this chunk (call _transcribe_single to avoid re-entering large file split)
            text = self._transcribe_single(chunk_path)
            if text:
                transcripts.append(text)

            # Clean up temp file
            chunk_path.unlink(missing_ok=True)

            offset = chunk_end
            chunk_idx += 1

        return "\n".join(transcripts)

    def transcribe_meeting(self, audio_files: list[Path]) -> str:
        """Transcribe all audio files from a meeting and combine."""
        all_text = []
        for filepath in sorted(audio_files):
            text = self.transcribe_file(filepath)
            if text:
                all_text.append(text)

        full_transcript = "\n\n".join(all_text)
        logger.info(f"Full transcript: {len(full_transcript)} characters")
        return full_transcript


class Summarizer:
    """Uses GPT to create structured meeting summaries."""

    def __init__(self):
        self.client = OpenAI(api_key=config.OPENAI_API_KEY)

    def summarize(self, transcript: str, meeting_title: str = "",
                  transcript_path=None,
                  extra_transcripts: dict[str, str] | None = None) -> MeetingSummary:
        """Generate a structured summary from a meeting transcript.
        (transcript_path is accepted for interface parity with OrcaSummarizer.)
        extra_transcripts maps a source name to another transcript of the
        same meeting; sources are cross-referenced, conflicts flagged."""
        if not transcript.strip():
            logger.warning("Empty transcript, skipping summarization")
            return MeetingSummary(title=meeting_title, transcript="(empty)")

        system_prompt = """You are a meeting assistant that creates concise, actionable meeting summaries.
Given a meeting transcript, extract and return a JSON object with these fields:

{
  "title": "A clear, descriptive meeting title (improve on the calendar title if needed)",
  "summary": "2-4 paragraph executive summary of the meeting. Focus on what was discussed, what was decided, and what's next.",
  "key_decisions": ["List of decisions that were made during the meeting"],
  "action_items": [
    {
      "task": "Description of the task",
      "owner": "Person responsible (if mentioned)",
      "deadline": "Deadline if mentioned, otherwise empty string"
    }
  ],
  "attendees_mentioned": ["Names of people who spoke or were mentioned"],
  "topics_discussed": ["Main topics/themes covered"],
  "follow_up_date": "Next meeting date if mentioned, otherwise empty string",
  "sentiment": "Overall meeting tone: positive, neutral, tense, or mixed",
  "key_quotes": ["Notable or important direct quotes from the meeting (max 5)"],
  "transcript_conflicts": ["Facts the transcript sources disagree on, naming each source and its version; empty when sources agree or there is one source"]
}

Rules:
- Be concise but thorough
- If someone's name isn't clear, use descriptions like "the project manager"
- If the transcript has speaker labels (e.g. SPEAKER_00), use them to attribute action items and quotes
- Action items should be specific and actionable
- Include ALL action items, even implied ones ("I'll send that over" = action item)
- If the transcript quality is poor, note this but do your best
- If several transcript sources are given, they cover the SAME meeting from
  different recorders: prefer facts confirmed by more than one source, never
  invent what no transcript contains, and when sources disagree on a fact add
  an entry to transcript_conflicts naming each source and its version instead
  of silently choosing. Produce ONE consolidated summary without duplicates.
- Return ONLY valid JSON, no markdown, no backticks"""

        # Bound the total prompt: extras capped per source, primary gets the rest.
        extras_text = "".join(
            f"\n\n--- {source} transcript ---\n{text[:40_000]}"
            for source, text in (extra_transcripts or {}).items() if text
        )
        primary_budget = max(20_000, 120_000 - len(extras_text))
        user_prompt = f"""Meeting title from calendar: {meeting_title or 'Unknown'}

--- primary transcript ---
{transcript[:primary_budget]}{extras_text}"""

        try:
            response = self.client.chat.completions.create(
                model=config.GPT_MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.3,
                response_format={"type": "json_object"},
            )

            result = json.loads(response.choices[0].message.content)

            conflicts = result.get("transcript_conflicts") or []
            if not isinstance(conflicts, list):
                conflicts = [conflicts]

            summary = MeetingSummary(
                title=result.get("title", meeting_title),
                summary=result.get("summary", ""),
                key_decisions=result.get("key_decisions", []),
                action_items=result.get("action_items", []),
                attendees_mentioned=result.get("attendees_mentioned", []),
                topics_discussed=result.get("topics_discussed", []),
                follow_up_date=result.get("follow_up_date", ""),
                transcript_conflicts=[str(c) for c in conflicts],
                transcript=transcript,
                sentiment=result.get("sentiment", ""),
                key_quotes=result.get("key_quotes", []),
            )

            logger.info(
                f"Summary generated: {len(summary.action_items)} action items, "
                f"{len(summary.key_decisions)} decisions"
            )
            return summary

        except Exception as e:
            # Raise like OrcaSummarizer: returning an error-text summary used to be
            # saved as 'summarized' and published, blocking every retry.
            logger.error(f"Summarization failed: {e}")
            raise


class DiarizingTranscriber:
    """Transcriber with speaker diarization using WhisperX.

    Produces output with speaker labels: [MM:SS] SPEAKER_00: text
    Requires: pip install -r requirements-diarization.txt
    And HF_AUTH_TOKEN set in .env (needed for pyannote speaker models).
    """

    def __init__(self):
        try:
            import whisperx
            import torch
        except ImportError:
            raise RuntimeError(
                "WhisperX not installed. Run: pip install -r requirements-diarization.txt"
            )

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.compute_type = "float16" if self.device == "cuda" else "int8"
        self.hf_token = config.HF_AUTH_TOKEN

        if not self.hf_token:
            raise RuntimeError("HF_AUTH_TOKEN required for speaker diarization (pyannote models are gated)")

        logger.info(f"DiarizingTranscriber ready (device={self.device})")

    def transcribe_file(self, audio_path: Path) -> str:
        """Transcribe with speaker diarization."""
        import whisperx

        logger.info(f"Transcribing with diarization: {audio_path.name}")

        # 1. Transcribe
        model = whisperx.load_model("large-v3", self.device, compute_type=self.compute_type)
        audio = whisperx.load_audio(str(audio_path))
        result = model.transcribe(audio, batch_size=16)

        # 2. Align timestamps
        align_model, metadata = whisperx.load_align_model(
            language_code=result["language"], device=self.device
        )
        result = whisperx.align(
            result["segments"], align_model, metadata, audio, self.device
        )

        # 3. Diarize (assign speakers)
        diarize_model = whisperx.DiarizationPipeline(
            use_auth_token=self.hf_token, device=self.device
        )
        diarize_segments = diarize_model(audio)
        result = whisperx.assign_word_speakers(diarize_segments, result)

        # 4. Format output with speaker labels
        lines = []
        for seg in result["segments"]:
            start = seg.get("start", 0)
            speaker = seg.get("speaker", "UNKNOWN")
            text = seg.get("text", "").strip()
            start_min = int(start // 60)
            start_sec = int(start % 60)
            lines.append(f"[{start_min:02d}:{start_sec:02d}] {speaker}: {text}")

        return "\n".join(lines)

    def transcribe_meeting(self, audio_files: list[Path]) -> str:
        """Transcribe all audio files with diarization and combine."""
        all_text = []
        for filepath in sorted(audio_files):
            text = self.transcribe_file(filepath)
            if text:
                all_text.append(text)

        full_transcript = "\n\n".join(all_text)
        logger.info(f"Full diarized transcript: {len(full_transcript)} characters")
        return full_transcript
