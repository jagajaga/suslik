# SPDX-License-Identifier: AGPL-3.0-only
"""Deliver results through the Telegram Bot API."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx


class TelegramError(RuntimeError):
    pass


def voice_forbidden(exc: Exception) -> bool:
    """The recipient's privacy settings refuse voice messages from this bot (sendAudio still works)."""
    return "VOICE_MESSAGES_FORBIDDEN" in str(exc)


def shrink_audio(src: Path, dst: Path, duration_s: float, max_bytes: int) -> Path:
    """Re-encode to mono AAC at a bitrate that fits under max_bytes."""
    budget_bps = int(max_bytes * 8 * 0.92 / max(duration_s, 1.0))
    bitrate = max(12_000, min(64_000, budget_bps))
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1",
         "-c:a", "aac", "-b:a", str(bitrate), str(dst)],
        check=True, timeout=1800,
    )
    return dst


class Telegram:
    def __init__(self, token: str, chat_id: str, *, api_base: str = "https://api.telegram.org",
                 client: httpx.Client | None = None):
        self.base = f"{api_base.rstrip('/')}/bot{token}"
        self.chat_id = chat_id
        self.client = client or httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0))

    def _call(self, method: str, data: dict, files: dict | None = None) -> dict:
        resp = self.client.post(f"{self.base}/{method}", data=data, files=files)
        try:
            body = resp.json()
        except ValueError:
            body = {"ok": False, "description": resp.text[:300]}
        if resp.status_code >= 400 or not body.get("ok"):
            raise TelegramError(f"{method}: {resp.status_code} {body.get('description')}")
        return body["result"]

    def send_message(self, text: str, thread_id: int | None = None) -> dict:
        data = {"chat_id": self.chat_id, "text": text[:4096]}
        if thread_id is not None:
            data["message_thread_id"] = str(thread_id)
        return self._call("sendMessage", data)

    def create_forum_topic(self, name: str) -> dict:
        """A new topic in the chat; in a private chat it needs the bot's threaded mode (Bot API 9.4)."""
        return self._call("createForumTopic", {"chat_id": self.chat_id, "name": name[:128]})

    def delete_forum_topic(self, thread_id: int) -> dict:
        return self._call("deleteForumTopic", {"chat_id": self.chat_id, "message_thread_id": str(thread_id)})

    def send_audio(self, path: Path, *, caption: str, title: str, duration_s: float,
                   performer: str = "Meeting", mime: str | None = None) -> dict:
        with path.open("rb") as fh:
            return self._call(
                "sendAudio",
                {"chat_id": self.chat_id, "caption": caption[:1024], "title": title[:64],
                 "performer": performer, "duration": str(int(duration_s))},
                {"audio": (path.name, fh) if mime is None else (path.name, fh, mime)},
            )

    def send_voice(self, path: Path, *, caption: str) -> dict:
        with path.open("rb") as fh:
            return self._call("sendVoice", {"chat_id": self.chat_id, "caption": caption[:1024]},
                              {"voice": (path.name, fh, "audio/ogg")})

    def send_document(self, path: Path, *, caption: str, mime: str = "application/pdf") -> dict:
        with path.open("rb") as fh:
            return self._call(
                "sendDocument",
                {"chat_id": self.chat_id, "caption": caption[:1024]},
                {"document": (path.name, fh, mime)},
            )

    def get_me(self) -> dict:
        """The bot's own account (its @username makes t.me links)."""
        return self._call("getMe", {})
