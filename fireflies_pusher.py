"""
Fireflies.ai pusher — uploads the finished meeting recording to the user's
Fireflies account so Fireflies produces its own transcript + AI notes there.
No bot joins the call: this is the direct-upload API flow.

Flow (docs.fireflies.ai):
  createUploadUrl (GraphQL)  ->  HTTP POST file to pre-signed URL  ->  confirmUpload

Notes:
  - Requires a PAID Fireflies plan (Pro+). Free plan returns `paid_required`.
  - Fireflies re-transcribes the audio itself; our Whisper transcript cannot
    be imported (the API has no transcript-text upload).
  - Audio limit 400 MB; WAV chunks are merged and compressed to AAC (.m4a)
    via the built-in `afconvert` when available.
"""

import logging
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import requests

from config import config

logger = logging.getLogger("fireflies-pusher")

API_URL = "https://api.fireflies.ai/graphql"
MAX_UPLOAD_BYTES = 400 * 1024 * 1024  # Fireflies audio cap (all plans)

CREATE_UPLOAD_URL = """
mutation createUploadUrl($input: CreateUploadUrlInput!) {
  createUploadUrl(input: $input) {
    upload_url
    upload_method
    upload_fields { name value }
    meeting_id
    expires_at
  }
}
"""

CONFIRM_UPLOAD = """
mutation confirmUpload($input: ConfirmUploadInput!) {
  confirmUpload(input: $input) {
    success
    meeting_id
    message
    url
  }
}
"""

FETCH_TRANSCRIPT = """
query Transcript($transcriptId: String!) {
  transcript(id: $transcriptId) {
    id
    title
    sentences { text speaker_name start_time }
  }
}
"""

# Deterministic API errors — retrying cannot help, surface them immediately.
FATAL_CODES = {"paid_required", "feature_disabled", "invalid_arguments",
               "too_many_requests", "UNAUTHENTICATED", "FORBIDDEN"}


class FirefliesError(Exception):
    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


class FirefliesPusher:
    """Uploads one recording per meeting. Stateless; idempotency lives in the
    caller (MeetingAgent skips meetings that already have a fireflies id)."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or config.FIREFLIES_API_KEY
        if not self.api_key:
            raise ValueError("FIREFLIES_API_KEY is not set")

    # ------------------------------------------------------------------
    # GraphQL
    # ------------------------------------------------------------------

    def _graphql(self, query: str, variables: dict) -> dict:
        """POST a GraphQL request with backoff; fatal API errors raise at once."""
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = requests.post(
                    API_URL,
                    json={"query": query, "variables": variables},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=120,
                )
                body = resp.json()
            except (requests.RequestException, ValueError) as e:
                last = e
            else:
                errors = body.get("errors") or []
                if errors:
                    err = errors[0]
                    code = str((err.get("extensions") or {}).get("code", ""))
                    msg = err.get("message", "unknown Fireflies API error")
                    if code in FATAL_CODES:
                        raise FirefliesError(f"{msg} [{code}]", code=code)
                    last = FirefliesError(f"{msg} [{code}]", code=code)
                elif resp.status_code >= 500:
                    last = FirefliesError(f"Fireflies API HTTP {resp.status_code}")
                else:
                    return body.get("data") or {}
            delay = 2 ** attempt
            logger.warning(f"Fireflies call failed (attempt {attempt + 1}/3): "
                           f"{last}; retrying in {delay}s")
            time.sleep(delay)
        if isinstance(last, FirefliesError):
            raise last  # real API error: keep its message and code
        raise FirefliesError(f"Fireflies API unreachable: {last}")

    # ------------------------------------------------------------------
    # Audio preparation
    # ------------------------------------------------------------------

    @staticmethod
    def _merge_wavs(files: list[Path], out: Path) -> Path:
        """Concatenate WAV chunks (same session => same params)."""
        if len(files) == 1:
            return files[0]
        with wave.open(str(files[0]), "rb") as first:
            params = first.getparams()
        with wave.open(str(out), "wb") as dst:
            dst.setparams(params)
            for f in files:
                with wave.open(str(f), "rb") as src:
                    dst.writeframes(src.readframes(src.getnframes()))
        return out

    @staticmethod
    def _compress(wav: Path, out: Path) -> tuple[Path, str]:
        """WAV -> AAC .m4a via macOS afconvert (~28 MB/hour at 64 kbps).
        Without afconvert (Windows), the raw WAV is uploaded as-is."""
        if not shutil.which("afconvert"):
            return wav, "audio/wav"
        res = subprocess.run(
            ["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000",
             str(wav), str(out)],
            capture_output=True, text=True,
        )
        if res.returncode != 0 or not out.exists():
            logger.warning(f"afconvert failed ({res.stderr.strip()}); uploading WAV")
            return wav, "audio/wav"
        return out, "audio/mp4"

    # ------------------------------------------------------------------
    # Upload flow
    # ------------------------------------------------------------------

    def push(self, meeting_id: str, title: str, audio_files: list[Path]) -> tuple[str, str]:
        """Upload the meeting audio. Returns (fireflies_meeting_id, url)."""
        files = [Path(f) for f in audio_files if Path(f).exists()]
        if not files:
            raise FirefliesError("no audio files on disk", code="no_audio")

        tmpdir = Path(tempfile.mkdtemp(prefix="fireflies_"))
        try:
            merged = self._merge_wavs(files, tmpdir / "merged.wav")
            upload_file, content_type = self._compress(merged, tmpdir / "upload.m4a")
            size = upload_file.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                raise FirefliesError(
                    f"audio is {size // (1024 * 1024)} MB — over the Fireflies "
                    "400 MB limit", code="too_large")
            logger.info(f"Fireflies: uploading {upload_file.name} "
                        f"({size // 1024} KB, {content_type})")

            data = self._graphql(CREATE_UPLOAD_URL, {"input": {
                "content_type": content_type,
                "file_size": size,
                "title": title[:256] or "Meeting",
                "upload_method": "POST",
            }})["createUploadUrl"]

            self._upload_file(data, upload_file, content_type)

            confirm = self._graphql(CONFIRM_UPLOAD, {"input": {
                "meeting_id": data["meeting_id"],
            }})["confirmUpload"]
            if not confirm.get("success"):
                raise FirefliesError(
                    f"confirmUpload refused: {confirm.get('message')}")
            return data["meeting_id"], confirm.get("url") or ""
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @staticmethod
    def _upload_file(upload: dict, path: Path, content_type: str) -> None:
        """Send the file to the pre-signed storage URL (POST multipart with
        the returned fields first and the file LAST, or raw PUT)."""
        with open(path, "rb") as fh:
            if upload.get("upload_method") == "PUT":
                resp = requests.put(upload["upload_url"], data=fh,
                                    headers={"Content-Type": content_type},
                                    timeout=1800)
            else:
                parts = [(f["name"], (None, f["value"]))
                         for f in upload.get("upload_fields") or []]
                parts.append(("file", (path.name, fh, content_type)))
                resp = requests.post(upload["upload_url"], files=parts,
                                     timeout=1800)
        if not (200 <= resp.status_code < 300):
            raise FirefliesError(
                f"storage upload failed: HTTP {resp.status_code} "
                f"{resp.text[:200]}")

    # ------------------------------------------------------------------
    # Transcript fetch (Fireflies re-transcribes uploads; we pull the result
    # back as a second summarization source)
    # ------------------------------------------------------------------

    def fetch_transcript(self, fireflies_meeting_id: str) -> str | None:
        """Return the processed transcript as "[MM:SS] Speaker: text" lines,
        or None while Fireflies is still processing the upload."""
        try:
            data = self._graphql(FETCH_TRANSCRIPT,
                                 {"transcriptId": fireflies_meeting_id})
        except FirefliesError as e:
            if e.code == "object_not_found":
                return None  # still processing — the id isn't queryable yet
            raise
        sentences = (data.get("transcript") or {}).get("sentences")
        if not sentences:
            return None
        lines = []
        for s in sentences:
            sec = int(s.get("start_time") or 0)
            speaker = s.get("speaker_name") or "Speaker"
            lines.append(f"[{sec // 60:02d}:{sec % 60:02d}] {speaker}: {s.get('text') or ''}")
        return "\n".join(lines)

    def wait_for_transcript(self, fireflies_meeting_id: str, timeout: float,
                            poll_interval: float = 30, abort=None) -> str | None:
        """Poll fetch_transcript until text or timeout; timeout <= 0 means a
        single immediate attempt. abort() True between polls gives up early
        (e.g. a new meeting needs the recorder)."""
        deadline = time.monotonic() + timeout
        while True:
            text = self.fetch_transcript(fireflies_meeting_id)
            if text is not None or time.monotonic() >= deadline:
                return text
            if abort is not None and abort():
                return None
            time.sleep(poll_interval)

    # ------------------------------------------------------------------
    # Connectivity / plan test
    # ------------------------------------------------------------------

    def test_connection(self) -> str:
        """Verify the API key AND that the plan allows direct uploads, without
        uploading anything: createUploadUrl alone surfaces `paid_required` /
        `feature_disabled`. The unconfirmed URL simply expires after 1 hour."""
        data = self._graphql(CREATE_UPLOAD_URL, {"input": {
            "content_type": "audio/mp4",
            "file_size": 1024 * 1024,
            "title": "[TEST] Meeting Agent plan check — nothing was uploaded",
            "upload_method": "POST",
        }})["createUploadUrl"]
        return data["meeting_id"]
