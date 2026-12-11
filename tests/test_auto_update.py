# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/auto_update.py: the nightly update timer of a release install, and one run of it."""
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("auto_update_t", os.path.join(ROOT, "scripts", "auto_update.py"))
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)


def release(tmp_path, version="1.0.0"):
    root = tmp_path / "opt"
    root.mkdir()
    (root / "VERSION").write_text(version + "\n")
    (root / "MANIFEST.sha256").write_text("")
    return root


class Runs:
    def __init__(self, answers=None):
        self.argv, self.answers = [], answers or {}

    def __call__(self, argv):
        self.argv.append(argv)
        for prefix, answer in self.answers.items():
            if " ".join(argv).startswith(prefix):
                return answer(argv) if callable(answer) else answer
        return 0, ""


def test_only_a_release_install(tmp_path):
    root = release(tmp_path)
    A.release_install(str(root))
    (root / ".git").mkdir()
    with pytest.raises(A.NotHere, match="git pull"):
        A.release_install(str(root))
    with pytest.raises(A.NotHere, match="not made from a release"):
        A.release_install(str(tmp_path))


def test_the_timer_runs_after_the_backup_in_the_owners_zone(tmp_path):
    units = A.units("/opt/suslik", "Europe/Berlin")
    timer, service = units["suslik-auto-update.timer"], units["suslik-auto-update.service"]
    assert "OnCalendar=*-*-* 05:45:00 Europe/Berlin\n" in timer and "Persistent=true" in timer
    assert "RandomizedDelaySec=30min" in timer and "WantedBy=timers.target" in timer
    assert "ExecStart=/usr/bin/env python3 /opt/suslik/scripts/auto_update.py run\n" in service
    assert "OnCalendar=*-*-* 05:45:00\n" in A.units("/x", "Not/AZone")["suslik-auto-update.timer"]
    assert "OnCalendar=*-*-* 05:45:00\n" in A.units("/x", "a; rm -rf")["suslik-auto-update.timer"]


def test_the_backup_runs_before_the_update():
    jobs = open(os.path.join(ROOT, "config", "jobs.toml"), encoding="utf-8").read()
    block = jobs[jobs.index("[jobs.bot-backup]"):]
    assert 'cron = ["30 4 * * *"]' in block[:block.index("\n[jobs.", 1)]       # 04:30, before the timer's 05:45


def test_enable_writes_the_units_and_starts_the_timer(tmp_path):
    root = release(tmp_path)
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    runs = Runs()
    A.enable(str(root), "UTC", runs, str(sysd))
    assert sorted(os.listdir(sysd)) == ["suslik-auto-update.service", "suslik-auto-update.timer"]
    assert oct(os.stat(sysd / "suslik-auto-update.timer").st_mode & 0o777) == "0o644"
    assert runs.argv == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "suslik-auto-update.timer"]]
    A.disable(runs, str(sysd))
    assert os.listdir(sysd) == [] and ["systemctl", "disable", "--now", "suslik-auto-update.timer"] in runs.argv


def test_enable_failure_is_raised(tmp_path):
    root = release(tmp_path)
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    with pytest.raises(RuntimeError, match="enable"):
        A.enable(str(root), "", Runs({"systemctl enable": (1, "no")}), str(sysd))


def test_enable_refuses_a_git_checkout_and_writes_nothing(tmp_path):
    root = release(tmp_path)
    (root / ".git").mkdir()
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    with pytest.raises(A.NotHere):
        A.enable(str(root), "", Runs(), str(sysd))
    assert os.listdir(sysd) == []


def test_a_run_updates_with_the_newest_setup_sh(tmp_path):
    root = release(tmp_path, "1.0.0")
    got = {}

    def download(url, path):
        got["url"] = url
        open(path, "w").write("#!/bin/sh\n")

    def update(argv):
        got["argv"] = argv
        got["script_exists"] = os.path.exists(argv[1])
        (root / "VERSION").write_text("1.0.1\n")
        return 0, "done"
    private = tmp_path / "private"
    clock = iter([100, 200]).__next__
    result = A.update_once(str(root), Runs({"sh": update}), download, clock, str(private), busy=lambda r: False)
    assert got["url"] == "https://github.com/jagajaga/suslik/releases/latest/download/setup.sh"
    assert got["argv"][0] == "sh" and got["argv"][2] == "update" and got["script_exists"]
    assert result == {"started": 100, "from": "1.0.0", "to": "1.0.1", "exit": 0, "finished": 200, "outcome": "updated"}
    assert json.loads((private / "auto-update.json").read_text()) == result
    assert not os.path.exists(got["argv"][1])                        # the downloaded script is removed


def test_a_run_on_the_newest_release_changes_nothing(tmp_path):
    root = release(tmp_path)
    result = A.update_once(str(root), Runs({"sh": (0, "This server is already at v1.0.0.")}),
                           lambda u, p: open(p, "w").write(""), lambda: 5, str(tmp_path / "p"),
                           busy=lambda r: False)
    assert result["outcome"] == "current" and result["to"] == "1.0.0"


def test_a_failed_run_keeps_the_reason(tmp_path):
    root = release(tmp_path)
    result = A.update_once(str(root), Runs({"sh": (1, "x\nsetup.sh update: a release file changed here\n")}),
                           lambda u, p: open(p, "w").write(""), lambda: 5, str(tmp_path / "p"),
                           busy=lambda r: False)
    assert result["outcome"] == "failed" and result["reason"] == "setup.sh update: a release file changed here"


def test_a_download_failure_is_a_failed_run(tmp_path):
    root = release(tmp_path)

    def down(url, path):
        raise OSError("no network")
    result = A.update_once(str(root), Runs(), down, lambda: 5, str(tmp_path / "p"), busy=lambda r: False)
    assert result["outcome"] == "failed" and "could not download" in result["reason"]


def test_main_says_why_on_a_git_checkout(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(A, "ROOT", str(tmp_path))
    (tmp_path / ".git").mkdir()
    assert A.main(["enable"], Runs()) == 3
    assert "git pull" in capsys.readouterr().err
    assert A.main([], Runs()) == 2


def test_a_running_backup_is_waited_for(tmp_path):
    root = release(tmp_path)
    now = {"t": 0}
    running = iter([True, True, False])
    runs = Runs({"sh": (0, "")})
    result = A.update_once(str(root), runs, lambda u, p: open(p, "w").write(""), lambda: now["t"], str(tmp_path / "p"),
                           sleep=lambda s: now.__setitem__("t", now["t"] + s), busy=lambda r: next(running))
    assert result["outcome"] == "current" and now["t"] == 2 * A.BACKUP_POLL and runs.argv


def test_a_backup_running_all_night_postpones_the_update(tmp_path):
    root = release(tmp_path)
    now = {"t": 0}
    runs = Runs()
    result = A.update_once(str(root), runs, lambda u, p: 1 / 0, lambda: now["t"], str(tmp_path / "p"),
                           sleep=lambda s: now.__setitem__("t", now["t"] + s), busy=lambda r: True)
    assert result["outcome"] == "waiting" and runs.argv == []


def test_backup_running_reads_the_backup_state(tmp_path):
    root = release(tmp_path)
    (root / "config").mkdir()
    data = tmp_path / "data"
    (root / "config" / "instance.env").write_text(f"DATA_DIR={data}\n")
    state = data / "home" / ".local" / "state" / "suslik"
    state.mkdir(parents=True)
    import shutil
    shutil.copytree(os.path.join(ROOT, "scripts"), root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    assert A.backup_running(str(root)) is False
    (state / "backup-status.json").write_text(json.dumps({"running_since": 123}))
    assert A.backup_running(str(root)) is True


def test_an_upstream_server_takes_the_newest_release_pre_releases_included(tmp_path):
    rel = lambda tag, **kw: {"tag_name": tag, "assets": [{"name": "setup.sh"}], **kw}
    listing = [rel("v1.0.10", prerelease=True), rel("v1.0.9"), rel("v1.0.11", draft=True),
               {"tag_name": "v1.0.12", "assets": []}, rel("public-models-v1")]
    assert A.latest_setup_url("o/r", "upstream", lambda url: listing) == "https://github.com/o/r/releases/download/v1.0.10/setup.sh"
    assert A.latest_setup_url("o/r", "stable", lambda url: 1 / 0) == "https://github.com/o/r/releases/latest/download/setup.sh"
    with pytest.raises(ValueError):
        A.latest_setup_url("o/r", "upstream", lambda url: [])
    (tmp_path / "config").mkdir()
    assert A.channel(str(tmp_path)) == "stable"
    (tmp_path / "config" / "instance.env").write_text("UPDATE_CHANNEL=upstream\n")
    assert A.channel(str(tmp_path)) == "upstream"
