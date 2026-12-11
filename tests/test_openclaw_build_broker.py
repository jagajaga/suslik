# SPDX-License-Identifier: AGPL-3.0-only
"""The server's side of building the OpenClaw image on a build machine (scripts/updates/openclaw-build-broker).

The invariants:
  * the worker gets one open request at a time, and asking is its heartbeat;
  * what it may fetch is the build inputs only: the Dockerfile, build.sh, the patches (the live ones or a proposal's)
    and the patch rules; no setting, no secret, no backup leftover, nothing outside those folders;
  * it may export only the image an open request takes Chromium from;
  * an image it hands back is kept only when it is exactly the one asked for, holding the version asked for.
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import sys
import tarfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_loader = importlib.machinery.SourceFileLoader("openclaw_build_broker",
                                               os.path.join(ROOT, "scripts", "updates", "openclaw-build-broker"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
broker = importlib.util.module_from_spec(_spec)
_loader.exec_module(broker)


@pytest.fixture
def server(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    for rel, text in {"openclaw-browser/Dockerfile": "FROM x\n", "openclaw-browser/build.sh": "#!/bin/sh\n",
                      "openclaw-browser/README.md": "r\n", "openclaw-browser/patches/series": "p\n",
                      "openclaw-browser/patches/p/apply.py": "print()\n", "openclaw-browser/patches/p/apply.py.bak-1": "old\n",
                      "scripts/image_patches.py": "#\n", "scripts/updates/openclaw-source-patches.sh": "#\n",
                      "config/instance_settings.sh": "#\n", "config/instance_settings.py": "#\n",
                      "config/instance.env": "SECRET_LOOKING=1\n", ".env": "TOKEN=x\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    state = tmp_path / "selfadmin"
    (state / "proposals" / "abc" / "wt" / "openclaw-browser" / "patches").mkdir(parents=True)
    (state / "proposals" / "abc" / "wt" / "openclaw-browser" / "patches" / "series").write_text("q\n")
    monkeypatch.setattr(broker, "ROOT", str(root))
    monkeypatch.setattr(broker, "selfadmin_dir", lambda: str(state))
    monkeypatch.setenv("OPENCLAW_BUILD_DIR", str(state / "openclaw-build"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text("#!/bin/sh\necho \"$@\" >> \"$DOCKER_LOG\"\n"
                    "case \"$1\" in load) cat >/dev/null; echo \"Loaded image: $FAKE_LOADED\";;\n"
                    "image) echo \"$FAKE_VERSION\";; save) echo saved;; esac\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("DOCKER_LOG", str(tmp_path / "docker.log"))
    return {"root": root, "state": state, "log": tmp_path / "docker.log"}


def ask(server, rid="req-000001", kind="build", patches=None, image="mybot/openclaw-browser:2026.11.4-p1"):
    broker.save(broker.bdir("requests", f"{rid}.json"), {
        "id": rid, "kind": kind, "version": "2026.11.4", "image": image,
        "chromium_from": "mybot/openclaw-browser:2026.11.4",
        "patches": str(patches or server["root"] / "openclaw-browser" / "patches")})
    return rid


def test_next_hands_out_one_request_and_records_the_heartbeat(server):
    assert broker.cmd_next(1000) == {}
    assert broker.load(broker.bdir("worker.json")) == {"seen": 1000}
    ask(server)
    got = broker.cmd_next(1001)
    assert got["id"] == "req-000001" and "patches" not in got
    assert broker.cmd_next(1002) == {}                                      # taken
    assert broker.cmd_next(1001 + broker.RETAKE_S + 1)["id"] == "req-000001"  # the worker died: open again


def fetched(rid):
    out = io.BytesIO()
    broker.cmd_fetch(rid, out)
    out.seek(0)
    with tarfile.open(fileobj=out) as tar:
        return sorted(tar.getnames())


def test_fetch_gives_the_build_inputs_and_nothing_else(server):
    names = fetched(ask(server))
    assert names == ["config/instance_settings.py", "config/instance_settings.sh", "openclaw-browser/Dockerfile",
                     "openclaw-browser/README.md", "openclaw-browser/build.sh", "openclaw-browser/patches/p/apply.py",
                     "openclaw-browser/patches/series", "scripts/image_patches.py",
                     "scripts/updates/openclaw-source-patches.sh"]
    proposal = server["state"] / "proposals" / "abc" / "wt" / "openclaw-browser" / "patches"
    assert "openclaw-browser/patches/series" in fetched(ask(server, "req-000002", "check", proposal))
    for outside in (server["root"] / "config", server["state"], server["root"]):
        with pytest.raises(broker.Refused, match="not the image's patches"):
            fetched(ask(server, "req-000003", "check", outside))


def test_export_only_the_image_a_request_takes_chromium_from(server):
    ask(server)
    for image in ("mybot/openclaw-browser:other", "mybot/scheduler:latest", "alpine"):
        with pytest.raises(broker.Refused):
            broker.cmd_export(image)


def test_load_keeps_only_the_image_asked_for_holding_the_version_asked_for(server, monkeypatch, tmp_path):
    rid = ask(server)
    (tmp_path / "image.tar").write_bytes(b"tar")

    def stream():
        return open(tmp_path / "image.tar", "rb")
    monkeypatch.setenv("FAKE_LOADED", "mybot/openclaw-browser:something-else")
    with pytest.raises(broker.Refused, match="did not hold exactly"):
        broker.cmd_load(rid, stream())
    assert "rmi -f mybot/openclaw-browser:something-else" in server["log"].read_text()
    monkeypatch.setenv("FAKE_LOADED", "mybot/openclaw-browser:2026.11.4-p1")
    monkeypatch.setenv("FAKE_VERSION", "2026.10.2")
    with pytest.raises(broker.Refused, match="holds OpenClaw 2026.10.2"):
        broker.cmd_load(rid, stream())
    monkeypatch.setenv("FAKE_VERSION", "2026.11.4")
    broker.cmd_load(rid, stream())
    with pytest.raises(broker.Refused, match="builds no image"):
        broker.cmd_load(ask(server, "req-000004", "check", image=""), stream())


def test_done_writes_the_result_the_run_waits_for(server):
    rid = ask(server)
    broker.cmd_done(rid, io.StringIO(json.dumps({"ok": True, "output": "IMAGE-PATCH p: applied\n"})))
    res = broker.load(broker.bdir("results", f"{rid}.json"))
    assert res["ok"] and res["output"] == "IMAGE-PATCH p: applied\n" and res["image"].endswith("2026.11.4-p1")
    with pytest.raises(broker.Refused):
        broker.cmd_done("../../etc", io.StringIO("{}"))


def test_the_forced_command_takes_only_its_words(server, monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "next; rm -rf /")
    assert broker.main([]) == 1 and "usage" in capsys.readouterr().err
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "next")
    assert broker.main([]) == 0
