# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
from pathlib import Path

from app.jobs import JobStore
from app.pipeline import run_once

from helpers import SCRIBE, SUMMARY, Counter, FakeTelegram, deps, settings


def enqueue(store: JobStore, tmp: Path, name="Voice_261005_152926.m4a", data=b"\x00" * 4096):
    staged = tmp / "staged.part"
    staged.write_bytes(data)
    meta, created = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged,
                                 filename=name, size=len(data), recorded_at=None)
    assert created
    return meta["id"]


def test_full_run_lands_in_vault_and_telegram(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    tg = FakeTelegram()
    d = deps(telegram=tg)

    assert run_once(store, s, d) is True
    meta = store.read(job)
    assert meta["status"] == "done", meta.get("error")

    folder = s.meetings_dir / "2026-10-05"
    base = "15-29 Бюджет на квартал"
    assert sorted(p.name for p in folder.iterdir()) == sorted([f"{base}.m4a", f"{base}.md", f"{base}.pdf"])
    note = (folder / f"{base}.md").read_text()
    assert "\nlanguage: ru\n" in note  # summary's ISO 639-1, not Scribe's "rus"
    assert "date: 2026-10-05" in note and 'time: "15:29"' in note and "speakers: 2" in note
    assert f"![[{base}.m4a]]" in note and f"[[{base}.pdf]]" in note
    assert "- [ ] Подготовить таблицу (Саша, пятница)" in note
    assert "**[00:00:00] Speaker 1:** Привет, Саша." in note
    assert "**[00:00:01] Speaker 2 (Саша?):** Привет." in note
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]
    assert "Бюджет на квартал" in tg.calls[1][2] and "Обсудили бюджет." in tg.calls[1][2]
    # working copy removed once the vault has it
    assert not list(store.dir(job).glob("audio*"))
    # summarizer saw the speaker-labelled transcript and the meeting time
    args, kwargs = d.summarize.kwargs[0]
    assert args[0].startswith("[00:00:00] Speaker 1: Привет, Саша.")
    assert kwargs["meeting_start"] == "2026-10-05 15:29"
    assert run_once(store, s, d) is False


def test_retry_resumes_without_repaying_or_resending(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    tg = FakeTelegram(fail_pdf_times=1)
    d = deps(telegram=tg)

    run_once(store, s, d)
    meta = store.read(job)
    assert meta["status"] == "retry" and "telegram down" in meta["error"]
    store.update(job, next_attempt_at=0)
    run_once(store, s, d)

    assert store.read(job)["status"] == "done"
    assert d.transcribe.n == 1 and d.summarize.n == 1
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]
    assert len(list((s.meetings_dir / "2026-10-05").iterdir())) == 3


def test_same_title_same_minute_gets_suffix(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    enqueue(store, tmp_path, data=b"\x01" * 4096)
    run_once(store, s, deps())
    enqueue(store, tmp_path, data=b"\x02" * 4096)
    run_once(store, s, deps())
    names = sorted(p.name for p in (s.meetings_dir / "2026-10-05").iterdir())
    assert "15-29 Бюджет на квартал (2).md" in names and "15-29 Бюджет на квартал.md" in names


def test_oversized_audio_is_shrunk_for_telegram_but_vault_keeps_original(tmp_path):
    s = settings(tmp_path, telegram_max_bytes=2048)
    store = JobStore(s.data_dir)
    enqueue(store, tmp_path, data=b"\x03" * 8192)
    tg = FakeTelegram()
    shrunk = []

    def shrink(src, dst, dur, mx):
        shrunk.append(mx)
        Path(dst).write_bytes(b"s" * 1000)
        return Path(dst)

    run_once(store, s, deps(telegram=tg, shrink=shrink))
    assert shrunk == [2048]
    assert tg.calls[0][0] == "audio" and tg.calls[0][2] == 1000
    assert (s.meetings_dir / "2026-10-05" / "15-29 Бюджет на квартал.m4a").stat().st_size == 8192


def test_summary_outage_still_delivers_with_placeholder(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    summ = Counter(SUMMARY, fail=3)
    run_once(store, s, deps(summarize=summ))
    assert summ.n == 3
    assert store.read(job)["status"] == "done"
    assert (s.meetings_dir / "2026-10-05" / "15-29 Meeting.md").exists()


def test_final_failure_notifies_on_telegram(tmp_path):
    s = settings(tmp_path, max_attempts=2)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    tg = FakeTelegram()
    d = deps(telegram=tg, transcribe=Counter(SCRIBE, fail=5))
    run_once(store, s, d)
    assert store.read(job)["status"] == "retry"
    assert not tg.calls
    store.update(job, next_attempt_at=0)
    run_once(store, s, d)
    meta = store.read(job)
    assert meta["status"] == "failed"
    assert tg.calls and tg.calls[0][0] == "message" and "Voice_261005_152926.m4a" in tg.calls[0][1]


def test_restart_requeues_interrupted_job(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    store.update(job, status="processing")
    JobStore(s.data_dir).recover()
    assert store.read(job)["status"] == "queued"


def test_backlog_recordings_go_to_vault_but_not_telegram(tmp_path):
    s = settings(tmp_path, telegram_max_age_days=3)
    store = JobStore(s.data_dir)
    old = enqueue(store, tmp_path, name="Memo 001_W_20191105_080254.m4a", data=b"\x21" * 4096)
    tg = FakeTelegram()
    run_once(store, s, deps(telegram=tg))
    assert store.read(old)["status"] == "done"
    assert (s.meetings_dir / "2019-11-05").is_dir() and tg.calls == []

    from datetime import datetime, timedelta
    recent = (datetime.now() - timedelta(hours=5)).strftime("Voice_%y%m%d_%H%M%S.m4a")
    enqueue(store, tmp_path, name=recent, data=b"\x22" * 4096)
    run_once(store, s, deps(telegram=tg))
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]


def test_out_of_credits_waits_without_failing_and_notifies_once(tmp_path):
    s = settings(tmp_path, max_attempts=2)
    store = JobStore(s.data_dir)
    jobs = [enqueue(store, tmp_path, data=bytes([i]) * 4096) for i in (41, 42)]
    tg = FakeTelegram()
    quota = Counter(SCRIBE, fail=10)
    quota.__class__ = type("Q", (Counter,), {"__call__": lambda self, *a, **k: (_ for _ in ()).throw(
        RuntimeError('scribe HTTP 401: {"detail":{"code":"quota_exceeded"}}'))})
    d = deps(telegram=tg, transcribe=quota)
    for _ in range(2):
        for j in jobs:
            store.update(j, next_attempt_at=0)
        run_once(store, s, d)
        run_once(store, s, d)
    for j in jobs:
        m = store.read(j)
        assert m["status"] == "retry" and m["attempts"] == 0 and "quota_exceeded" in m["error"]
    assert [c[0] for c in tg.calls] == ["message"] and "out of credits" in tg.calls[0][1]
    # credits are back
    for j in jobs:
        store.update(j, next_attempt_at=0)
    d.transcribe = Counter(SCRIBE)
    run_once(store, s, d)
    assert not (s.data_dir / "quota-notified").exists()
