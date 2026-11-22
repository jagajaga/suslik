# SPDX-License-Identifier: AGPL-3.0-only
from pathlib import Path

from app.config import Settings
from app.pipeline import Deps

TOKEN = "t" * 32

SCRIBE = {
    "language_code": "rus",
    "text": "Привет, Саша. Привет. Обсудим бюджет.",
    "words": [
        {"text": "Привет,", "speaker_id": "speaker_0", "start": 0.0, "end": 0.4, "type": "word"},
        {"text": " ", "speaker_id": "speaker_0", "start": 0.4, "end": 0.5, "type": "spacing"},
        {"text": "Саша.", "speaker_id": "speaker_0", "start": 0.5, "end": 0.9, "type": "word"},
        {"text": " ", "speaker_id": "speaker_1", "start": 0.9, "end": 1.0, "type": "spacing"},
        {"text": "Привет.", "speaker_id": "speaker_1", "start": 1.0, "end": 1.4, "type": "word"},
        {"text": " ", "speaker_id": "speaker_0", "start": 1.4, "end": 1.5, "type": "spacing"},
        {"text": "Обсудим", "speaker_id": "speaker_0", "start": 1.5, "end": 1.9, "type": "word"},
        {"text": " ", "speaker_id": "speaker_0", "start": 1.9, "end": 2.0, "type": "spacing"},
        {"text": "бюджет.", "speaker_id": "speaker_0", "start": 2.0, "end": 2.4, "type": "word"},
    ],
}

SUMMARY = {
    "title": "Бюджет на квартал",
    "description": "Обсудили бюджет.",
    "key_points": ["Бюджет <важен>"],
    "decisions": ["Утвердить бюджет"],
    "action_items": [{"task": "Подготовить таблицу", "owner": "Саша", "due": "пятница"}],
    "speakers": [{"speaker": 2, "name": "Саша", "role": "финансы", "evidence": "«Привет, Саша»"}],
    "language": "ru",
}


def settings(tmp: Path, **kw) -> Settings:
    base = dict(upload_token=TOKEN, data_dir=tmp / "data", meetings_dir=tmp / "vault" / "Real Meetings",
                elevenlabs_api_key="x", telegram_bot_token="tg", telegram_chat_id="1",
                telegram_max_age_days=0)  # fixtures date meetings in 2026; age-gating is tested on its own
    base.update(kw)
    return Settings(**base)


class FakeTelegram:
    def __init__(self, fail_pdf_times=0):
        self.calls = []
        self.fail_pdf_times = fail_pdf_times

    def send_audio(self, path, *, caption, title, duration_s):
        self.calls.append(("audio", Path(path).name, Path(path).stat().st_size, title))

    def send_document(self, path, *, caption):
        if self.fail_pdf_times:
            self.fail_pdf_times -= 1
            raise RuntimeError("telegram down")
        self.calls.append(("pdf", Path(path).name, caption))

    def send_message(self, text):
        self.calls.append(("message", text))


class Counter:
    def __init__(self, result=None, fail=0):
        self.n, self.result, self.fail, self.kwargs = 0, result, fail, []

    def __call__(self, *args, **kwargs):
        self.n += 1
        self.kwargs.append((args, kwargs))
        if self.fail:
            self.fail -= 1
            raise RuntimeError("boom")
        return self.result


def fake_pdf(meeting, dest):
    Path(dest).write_bytes(b"%PDF-1.7 fake " + meeting.summary["title"].encode())


def deps(telegram=None, transcribe=None, summarize=None, shrink=None) -> Deps:
    return Deps(
        transcribe=transcribe or Counter(SCRIBE),
        summarize=summarize or Counter(SUMMARY),
        telegram=telegram if telegram is not None else FakeTelegram(),
        write_pdf=fake_pdf,
        shrink=shrink or (lambda src, dst, dur, mx: (Path(dst).write_bytes(b"small" * 300), Path(dst))[1]),
        sleep=lambda s: None,
    )
