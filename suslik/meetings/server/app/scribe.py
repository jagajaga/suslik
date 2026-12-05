# SPDX-License-Identifier: AGPL-3.0-only
"""ElevenLabs Scribe v2 speech-to-text with speaker diarization."""

from __future__ import annotations

from pathlib import Path

import httpx

SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"


class ScribeError(RuntimeError):
    """Scribe refused or answered nonsense; `status` its HTTP status (None: it answered, but not a transcript)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def transcribe(audio: Path, api_key: str, model: str = "scribe_v2", *, diarization_threshold: float | None = None,
               client: httpx.Client | None = None, url: str = SCRIBE_URL) -> dict:
    """Return Scribe's JSON response (text, language_code, words[] with speaker_id).

    diarization_threshold: lower = more speakers (Scribe's default is ~0.22). We over-segment on
    purpose and let the voice models merge fragments of one person back (voices.merge_speakers).
    """
    data = {
        "model_id": model,
        "diarize": "true",
        "tag_audio_events": "true",
        "timestamps_granularity": "word",
    }
    if diarization_threshold is not None:
        data["diarization_threshold"] = f"{diarization_threshold:g}"
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(3600.0, connect=30.0))
    try:
        with audio.open("rb") as fh:
            resp = client.post(
                url,
                headers={"xi-api-key": api_key},
                data=data,
                files={"file": (audio.name, fh, "application/octet-stream")},
            )
    finally:
        if own:
            client.close()
    if resp.status_code >= 400:
        raise ScribeError(f"scribe HTTP {resp.status_code}: {resp.text[:300]}", status=resp.status_code)
    out = resp.json()
    if not isinstance(out, dict) or ("words" not in out and "text" not in out):
        raise ScribeError(f"unexpected scribe payload: {str(out)[:300]}")
    if diarization_threshold is not None:
        out["diarization_threshold"] = diarization_threshold  # remembered with the checkpoint
    return out
