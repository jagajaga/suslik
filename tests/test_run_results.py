# SPDX-License-Identifier: AGPL-3.0-only
"""Every job behind the apps' "Feed now", "Back up now" and "Sync now" (scripts/sources.py) ends its run with
`RESULT <count> <unit>` (scripts/action_outcome.py), so the apps say "Done 18:26 · added 12" or "nothing new" instead
of a bare "Done". Each test runs the job's own script with its outside world stubbed, and reads what it printed."""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import action_outcome  # noqa: E402
import sources  # noqa: E402


def results(out: str) -> list[dict]:
    return [action_outcome.read_result(line) for line in out.splitlines() if line.startswith("RESULT ")]


def stub(path: pathlib.Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)


def copy(tmp: pathlib.Path, rel: str) -> pathlib.Path:
    dst = tmp / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / rel, dst)
    return dst


def allowed_stub(tmp: pathlib.Path) -> None:
    """scripts/sources.py allowed …: nothing paused."""
    (tmp / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp / "scripts" / "sources.py").write_text("import sys\nsys.exit(0)\n")


# ---- Telegram backup: the chats with new messages, summed over the accounts

def test_telegram_backup_sums_every_accounts_chats(tmp_path):
    copy(tmp_path, "scripts/telegram-backup.sh")
    allowed_stub(tmp_path)
    (tmp_path / "scripts" / "telegram_accounts.py").write_text("print('main')\nprint('work')\n")
    stub(tmp_path / "telegram-backup" / "bin" / "daily.sh",
         'echo "export done"; [ "$TELEGRAM_ACCOUNT" = main ] && echo "RESULT 3 chat" || echo "RESULT 2 chat"')
    out = subprocess.run(["bash", "scripts/telegram-backup.sh"], cwd=tmp_path, capture_output=True, text=True,
                         env={**os.environ, "SCHEDULER": ""})
    assert out.returncode == 0, out.stderr
    assert action_outcome.read_result(out.stdout) == {"count": 5, "unit": "chat"}, out.stdout


def test_telegram_daily_counts_the_chats_this_run_changed(tmp_path):
    """daily.sh's run_result: chats whose saved messages changed since the run began, never the older ones."""
    text = (ROOT / "telegram-backup" / "bin" / "daily.sh").read_text()
    body = text[text.index("RUN_MARK=$(mktemp"):text.index("\n}\n", text.index("run_result() {")) + 3]
    msgs = tmp_path / "data" / "messages"
    for chat in ("a", "b", "c"):
        (msgs / chat).mkdir(parents=True)
        (msgs / chat / "old.json").write_text("{}")
        os.utime(msgs / chat / "old.json", (1_000_000, 1_000_000))
    script = body + '\nsleep 1\necho new > "$ROOT/data/messages/a/1.json"; echo new > "$ROOT/data/messages/a/2.json"\n' \
        'echo new > "$ROOT/data/messages/c/1.json"\nrun_result\n'
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**os.environ, "ROOT": str(tmp_path)})
    assert action_outcome.read_result(out.stdout) == {"count": 2, "unit": "chat"}, out.stdout + out.stderr
    # every finished run says it; the paused run (nothing ran) does not
    assert text.count("run_result\n") == 2 and "rm -f \"$RUN_MARK\"; echo \"skipped" in text


# ---- WhatsApp import: the messages it added

def settings_stub(tmp: pathlib.Path, text: str = "") -> None:
    (tmp / "config").mkdir(parents=True, exist_ok=True)
    (tmp / "config" / "instance_settings.sh").write_text(text)


def test_whatsapp_import_says_the_messages_it_added(tmp_path):
    copy(tmp_path, "scripts/whatsapp-daily.sh")
    settings_stub(tmp_path)
    allowed_stub(tmp_path)
    msgs = tmp_path / "whatsapp-importer" / "data" / "whatsapp-messages.jsonl"
    msgs.parent.mkdir(parents=True)
    msgs.write_text("{}\n" * 10)
    stub(tmp_path / "scripts" / "whatsapp-import.sh", f'echo "importing"; printf "{{}}\\n%.0s" 1 2 3 4 >> "{msgs}"')
    out = subprocess.run(["bash", "scripts/whatsapp-daily.sh"], cwd=tmp_path, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert results(out.stdout) == [{"count": 4, "unit": "message"}], out.stdout
    assert "importing" not in out.stdout, "the import's own output stays in its daily log"


def test_whatsapp_import_links_the_data_folder_and_refuses_another_one(tmp_path):
    """2026-12-23: live moved to another checkout, the link to the data folder did not, and every import read an empty
    folder of its own."""
    data, here = tmp_path / "data", tmp_path / "repo"
    data.mkdir()
    (here / "whatsapp-importer").mkdir(parents=True)
    copy(here, "scripts/whatsapp-daily.sh")
    settings_stub(here, f'WHATSAPP_DATA_DIR="{data}"\n')
    allowed_stub(here)
    stub(here / "scripts" / "whatsapp-import.sh", "echo {} >> whatsapp-importer/data/whatsapp-messages.jsonl")
    run = ["bash", "scripts/whatsapp-daily.sh"]
    out = subprocess.run(run, cwd=here, capture_output=True, text=True)
    assert out.returncode == 0 and results(out.stdout) == [{"count": 1, "unit": "message"}], out.stdout + out.stderr
    assert (data / "whatsapp-messages.jsonl").exists()
    (here / "whatsapp-importer" / "data").unlink()
    (here / "whatsapp-importer" / "data").mkdir()
    out = subprocess.run(run, cwd=here, capture_output=True, text=True)
    assert out.returncode == 1 and "not a link to WHATSAPP_DATA_DIR" in out.stderr


def test_whatsapp_import_that_fails_says_no_count(tmp_path):
    copy(tmp_path, "scripts/whatsapp-daily.sh")
    settings_stub(tmp_path)
    allowed_stub(tmp_path)
    stub(tmp_path / "scripts" / "whatsapp-import.sh", "exit 3")
    out = subprocess.run(["bash", "scripts/whatsapp-daily.sh"], cwd=tmp_path, capture_output=True, text=True)
    assert out.returncode == 3 and results(out.stdout) == []


# ---- Meetings feeder: the meetings the pass sent

def test_meetings_feeder_says_the_meetings_it_sent(tmp_path):
    copy(tmp_path, "meetings-incremental.sh")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "instance_settings.sh").write_text("GRAPH_LLM_PROVIDER=claude-subscription\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "feeder-guard.sh").write_text("source_on() { return 0; }\n")
    bin_ = tmp_path / "bin"
    stub(bin_ / "docker-compose", 'echo "  … 2 ingested"; echo "DONE: 3 ingested, 1 already-done, 0 too recent, 0 failed."')
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", "meetings-incremental.sh"], cwd=tmp_path, capture_output=True, text=True, env=env)
    assert results(out.stdout) == [{"count": 3, "unit": "meeting"}], out.stdout + out.stderr
    assert "DONE: 3 ingested" in (tmp_path / "meetings-incremental.log").read_text(), "the pass's output still logged"
    stub(bin_ / "docker-compose", 'echo "crashed"; exit 1')
    out = subprocess.run(["bash", "meetings-incremental.sh"], cwd=tmp_path, capture_output=True, text=True, env=env)
    assert results(out.stdout) == [], "a pass that did not finish says no count (the apps say only Done)"


# ---- A run where everything failed is a failed run

HELD = "  ! deferred Meeting: A: CapPaused: the feeders used 0.30 of the week"


@pytest.mark.parametrize("passes, failed", [
    (["  ! deferred Meeting: A: BadRequestError: Error code: 400\nDONE: 0 ingested, 6 already-done, 0 too recent, 1 failed."], True),
    (["aborted: stopped after 0 ingested / 2 skipped (sustained-failure circuit breaker)"], True),
    (["    ! failed Email A: APIError: 500\ndone: 0 episode(s) ingested (0 skipped)"], True),
    (["[2026-12-24] meetings-feeder exited non-zero (resumes next run)"], True),
    (["  ! deferred A: APIError: 500\ndone: 0 episode(s) ingested (0 skipped)", "done: 3 episode(s) ingested (0 skipped)"], False),
    (["  Anna (private): ingested 1 (watermark -> 8 days)\n  ! deferred B: TimeoutError: "], False),
    (["  … 10 ingested\n[2026-12-24] meetings-feeder exited non-zero (resumes next run)"], False),
    (["done: 0 episode(s) ingested (0 skipped)"], False),
    ([HELD + "\nDONE: 0 ingested, 6 already-done, 0 too recent, 1 failed."], False),
    ([], False),
])
def test_a_run_that_only_failed_is_told_apart(tmp_path, passes, failed):
    files = []
    for i, text in enumerate(passes):
        files.append(tmp_path / f"{i}.out")
        files[-1].write_text(text + "\n")
    out = subprocess.run(["bash", "-c", 'set -u; . scripts/feeder-guard.sh; feed_all_failed "$@"', "-", *map(str, files)],
                         cwd=ROOT, capture_output=True, text=True)
    assert (out.returncode == 0) is failed, out.stderr


def test_meetings_that_all_fail_end_the_job_as_failed(tmp_path):
    copy(tmp_path, "meetings-incremental.sh")
    settings_stub(tmp_path, "GRAPH_LLM_PROVIDER=openai\n")
    copy(tmp_path, "scripts/feeder-guard.sh")
    allowed_stub(tmp_path)
    stub(tmp_path / "bin" / "docker-compose", 'echo "  ! deferred Meeting: A: BadRequestError: 400"; '
         'echo "DONE: 0 ingested, 1 already-done, 0 too recent, 1 failed."')
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", "meetings-incremental.sh"], cwd=tmp_path, capture_output=True, text=True, env=env)
    assert out.returncode == 1 and "every item failed" in out.stdout, out.stdout + out.stderr


def test_mail_is_counted_when_one_shard_ran_out_of_time(tmp_path):
    """2026-12-24: a shard its time limit cut off said no count, the sum broke and the next round never started."""
    copy(tmp_path, "gmail-incremental.sh")
    copy(tmp_path, "scripts/feeder-guard.sh")
    settings_stub(tmp_path, f"""GRAPH_LLM_PROVIDER=openai DATA_DIR={tmp_path} GMAIL_FEED_SHARDS=3
instance_list() {{ :; }}
sleep() {{ :; }}
docker() {{ :; }}
timeout() {{ case "$*" in *"--shard 1/3"*) echo "    · one";; *) echo "done: 4 episode(s) ingested (0 skipped)";; esac; }}
""")
    allowed_stub(tmp_path)
    out = subprocess.run(["bash", "gmail-incremental.sh"], cwd=tmp_path, capture_output=True, text=True)
    log = (tmp_path / "gmail" / "incremental.log").read_text()
    assert out.returncode == 0 and "syntax error" not in out.stderr, out.stdout + out.stderr
    assert "END: 8 episode(s) sent" in log, log


@pytest.mark.parametrize("dotenv, feeds", [("FEEDER_WATERMARK_MODE=daykey\n", True), ("", False)])
def test_telegram_is_fed_by_the_mode_the_feeder_gets_and_says_when_it_is_not(tmp_path, dotenv, feeds):
    """2026-12-23: a marker file stayed in the old checkout, and Telegram skipped itself for two days as a "success"."""
    copy(tmp_path, "feeder-incremental.sh")
    settings_stub(tmp_path, "GRAPH_LLM_PROVIDER=claude-subscription\n")
    copy(tmp_path, "scripts/feeder-guard.sh")
    (tmp_path / "scripts" / "sources.py").write_text("import sys\nprint('paused here')\nsys.exit(1)\n")
    (tmp_path / ".env").write_text(dotenv)
    env = {k: v for k, v in os.environ.items() if k != "FEEDER_WATERMARK_MODE"}
    out = subprocess.run(["bash", "feeder-incremental.sh"], cwd=tmp_path, capture_output=True, text=True, env=env)
    log = (tmp_path / "incremental.log").read_text()
    if feeds:
        assert out.returncode == 0 and "skipping: paused here" in log, "it went past the mode check"
    else:
        assert out.returncode == 1 and "not daykey" in out.stdout and "not daykey" in log


# ---- Location feeder: the stays (trips) the pass sent

@pytest.mark.parametrize("line, sent", [
    ("done: 7 episode(s) ingested into 'location', 0 failed, estimated $0.10", 7),
    ("aborted: daily cost guard; 2 episode(s) ingested, estimated $0.04", 2),
    ("done: 5 episode(s) (dry-run) into 'location', estimated $0.10 at", None),
])
def test_location_feeder_reads_its_pass_line(line, sent):
    text = (ROOT / "maps-graph-incremental.sh").read_text()
    parse = next(ln for ln in text.splitlines() if ln.startswith("sent=$("))
    result = next(ln for ln in text.splitlines() if ln.startswith('[ -n "$sent" ] && echo "RESULT'))
    out = subprocess.run(["bash", "-c", f"done_line={json.dumps(line)}\n{parse}\n{result}"], capture_output=True, text=True)
    assert results(out.stdout) == ([{"count": sent, "unit": "trip"}] if sent is not None else []), out.stdout + out.stderr


# ---- Calendar and contacts syncs

def load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_calendar_sync_says_the_days_it_changed(tmp_path, monkeypatch, capsys):
    cal = load("calendar_export_result", "scripts/calendar-export.py")
    for k, v in {"OUT_MD_DIR": tmp_path / "Calendar", "OUT_JSONL": tmp_path / "data" / "ev.jsonl",
                 "OUT_UPCOMING": tmp_path / "data" / "up.jsonl", "OUT_SETTINGS": tmp_path / "data" / "s.json"}.items():
        monkeypatch.setattr(cal, k, str(v))
    events = [{"id": "1", "summary": "A", "start": {"date": "2026-12-01"}, "end": {"date": "2026-12-02"}},
              {"id": "2", "summary": "B", "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}}]
    monkeypatch.setattr(cal, "read_secrets", lambda: {"GOOGLE_REFRESH_TOKEN_HOME": "t"})
    monkeypatch.setattr(cal, "access_token", lambda sec, r: "tok")
    monkeypatch.setattr(cal, "list_calendars", lambda tok: [{"id": "c", "summary": "Mine"}])
    monkeypatch.setattr(cal, "past_events", lambda tok, cid: list(events))
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["calendar-export.py", "--upcoming-days", "0"])
    cal.main()
    assert action_outcome.read_result(capsys.readouterr().out) == {"count": 2, "unit": "day"}
    cal.main()
    assert action_outcome.read_result(capsys.readouterr().out) == {"count": 0, "unit": "day"}, "unchanged: nothing new"


def test_contacts_sync_says_the_contacts_it_added(tmp_path, monkeypatch, capsys):
    gc = load("google_contacts_result", "scripts/google-contacts.py")
    monkeypatch.setattr(gc, "SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(gc, "OUT", str(tmp_path / "wa" / "google-contacts.json"))
    monkeypatch.setattr(gc, "OUT_PEOPLE", str(tmp_path / "data" / "contacts.json"))
    (tmp_path / "secrets.env").write_text("GOOGLE_REFRESH_TOKEN_HOME=home-1\n")
    book = [("Alex Example", "+1 555 010 0001")]
    monkeypatch.setattr(gc, "access_token", lambda sec, refresh: "tok")
    monkeypatch.setattr(gc, "fetch_contacts", lambda tok: [
        {"resourceName": f"people/{i}", "names": [{"displayName": n}], "phoneNumbers": [{"value": ph}]}
        for i, (n, ph) in enumerate(book)])
    assert gc.main() == 0
    assert action_outcome.read_result(capsys.readouterr().out) == {"count": 1, "unit": "contact"}
    book.append(("Sam Example", "+1 555 010 0002"))
    book.append(("Kim Example", "+1 555 010 0003"))
    assert gc.main() == 0
    assert action_outcome.read_result(capsys.readouterr().out) == {"count": 2, "unit": "contact"}
    assert gc.main() == 0
    assert action_outcome.read_result(capsys.readouterr().out) == {"count": 0, "unit": "contact"}


# ---- what the apps then read

@pytest.mark.parametrize("res, verb, said", [
    ({"count": 12, "unit": "day"}, "Added", "Added 12 days."),
    ({"count": 1, "unit": "chat"}, "Saved", "Saved 1 chat."),
    ({"count": 0, "unit": "message"}, "Saved", "Nothing new."),
    ({"count": None, "unit": "item"}, "Saved", ""),
])
def test_a_finished_runs_words(res, verb, said):
    assert sources.said_line(verb, res) == said
