# SPDX-License-Identifier: AGPL-3.0-only
"""The experimental instance beside a main one (scripts/experimental.py, docs/CHANNELS.md): it refuses settings under
which it could write the main instance's data, and its nightly graph refresh skips rather than risk the main one."""
import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("experimental", os.path.join(ROOT, "scripts", "experimental.py"))
exp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exp)
GB = exp.GB
spec = importlib.util.spec_from_file_location("desk_inputs", os.path.join(ROOT, "scripts", "desk-inputs.py"))
DI = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DI)

GOOD = {"EXPERIMENTAL_OF_DATA_DIR": "/srv/main-data", "EXPERIMENTAL_OF_ASSISTANT_DIR": "/srv/main-home",
        "EXPERIMENTAL_OF_PROJECT": "main", "EXPERIMENTAL_GATEWAY_PORT": "18793",
        "DATA_DIR": "/srv/exp/data", "STATE_DIR": "/srv/exp/state", "OPENCLAW_CONFIG_DIR": "/srv/exp/home",
        "SETUP_STATE_DIR": "/srv/exp/setup", "COMPOSE_PROJECT_NAME": "exp", "STACK_NET": "10.213.9",
        "STACK_LAYOUT": "hardened"}


def test_its_own_settings_pass():
    assert exp.settings_problems(GOOD, "2.28.0") == []


@pytest.mark.parametrize("change,why", [
    ({"DATA_DIR": "/srv/main-data"}, "DATA_DIR"),                         # the main instance's own
    ({"STATE_DIR": "/srv/main-data/state"}, "STATE_DIR"),                 # inside it
    ({"OPENCLAW_CONFIG_DIR": "/srv/main-home"}, "OPENCLAW_CONFIG_DIR"),
    ({"DATA_DIR": "/srv"}, "DATA_DIR"),                                   # around it
    ({"SETUP_STATE_DIR": ""}, "SETUP_STATE_DIR"),                         # its default is shared
    ({"STACK_NET": ""}, "STACK_NET"),
    ({"STACK_NET": "10.213.7"}, "STACK_NET"),
    ({"COMPOSE_PROJECT_NAME": "main"}, "COMPOSE_PROJECT_NAME"),
    ({"EXPERIMENTAL_OF_ASSISTANT_DIR": ""}, "EXPERIMENTAL_OF_ASSISTANT_DIR"),
    ({"EXPERIMENTAL_GATEWAY_PORT": "x"}, "EXPERIMENTAL_GATEWAY_PORT"),
    ({"STACK_LAYOUT": "legacy"}, "STACK_LAYOUT"),
])
def test_settings_that_could_touch_the_main_instance_are_refused(change, why):
    problems = exp.settings_problems({**GOOD, **change}, "2.28.0")
    assert any(why in p for p in problems), problems


def test_a_compose_without_override_is_refused():
    assert any("2.24" in p for p in exp.settings_problems(GOOD, "2.20.3"))
    assert exp.settings_problems(GOOD, "v2.24.0") == [] and exp.settings_problems(GOOD, "") == []


SNAP = "20261213113451325910_timestamp_1733758"
OLD = "20261212233451330487_timestamp_1732702"


def test_the_refresh_waits_until_the_snapshots_are_settled():
    now = 1_000_000.0
    settled = [(OLD, now - 50_000, 10), (SNAP, now - 3600, 12)]
    assert exp.snapshot_problem(settled, settled, now) is None
    assert exp.newest_snapshot(settled + [(".lock", now, 0)])[0] == SNAP
    assert "changing" in exp.snapshot_problem(settled, [(OLD, now - 50_000, 10), (SNAP, now - 3600, 13)], now)
    fresh = [(OLD, now - 50_000, 10), (SNAP, now - 120, 12)]
    assert "120 s ago" in exp.snapshot_problem(fresh, fresh, now)
    assert "no snapshot" in exp.snapshot_problem([], [], now)


def test_the_refresh_keeps_the_disk_floors():
    assert exp.disk_problem(20 * GB, 2 * GB, 25 * GB, 8 * GB, 5 * GB) is None
    assert "would fall to 7.0 GB" in exp.disk_problem(9 * GB, 2 * GB, 25 * GB, 8 * GB, 5 * GB)
    assert "Docker" in exp.disk_problem(20 * GB, 2 * GB, 4 * GB, 8 * GB, 5 * GB)


def test_the_refresh_leaves_the_main_instance_its_memory():
    assert exp.memory_problem(13 * GB, 5 * GB, 4 * GB) is None
    assert "only 3.0 GB" in exp.memory_problem(8 * GB, 5 * GB, 4 * GB)
    assert exp.mem_bytes("5g") == 5 * GB and exp.mem_bytes("512m") == 512 * 1024 ** 2
    assert exp.mem_available("MemTotal: 1 kB\nMemAvailable:   2048 kB\n") == 2 * 1024 ** 2


def test_a_live_call_or_a_check_that_says_so_blocks_it():
    seen = []

    def runner(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, runner.rc, "", "")
    runner.rc = 3
    assert exp.live_call("main", runner) is True
    runner.rc = 0
    assert exp.live_call("main", runner) is False
    assert seen[0] == ["docker", "exec", "main-suslik-gateway-1", "suslik-admin", "live", "status"]


def test_the_release_s_files_are_checked_against_its_sums():
    import hashlib
    data = b"graph-tools ghcr.io/o/r/graph-tools@sha256:" + b"a" * 64 + b"\n"
    sums = f"{hashlib.sha256(data).hexdigest()}  images.lock\n"
    assert exp.sums_ok(sums, "images.lock", data) and not exp.sums_ok(sums, "images.lock", data + b"x")
    assert not exp.sums_ok(sums, "experimental.json", data)
    assert exp.lock_lines(data.decode() + "# comment\n") == {"graph-tools": "ghcr.io/o/r/graph-tools@sha256:" + "a" * 64}


def test_scripts_stack_checks_the_settings_of_an_experimental_instance():
    text = open(os.path.join(ROOT, "scripts", "stack"), encoding="utf-8").read()
    assert 'if [ -n "${EXPERIMENTAL_OF_DATA_DIR:-}" ]' in text and "experimental.py\" check-settings" in text


class _Ran:
    def __init__(self, code=0, out="RESULT 12 item\n"):
        self.calls, self.code, self.out = [], code, out

    def __call__(self, *args, check=True, capture=False):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.code, self.out, "")


@pytest.fixture
def labelling(monkeypatch, tmp_path):
    vals = {**GOOD, "DATA_DIR": str(tmp_path), "SUSLIK_CIRCLES_DIR": "/circles"}
    monkeypatch.setattr(exp, "get", lambda k, d="": vals.get(k, d))
    monkeypatch.setattr(exp, "current_settings", lambda: dict(vals))
    monkeypatch.setattr(exp, "settings_problems", lambda s, v="": [])
    monkeypatch.setattr(exp, "live_call", lambda p: False)
    monkeypatch.setattr(exp, "graph_nodes", lambda: 1000)
    monkeypatch.setattr(exp, "free_disk", lambda d: (100 * GB, 100 * GB))
    monkeypatch.setattr(exp, "mem_available", lambda t: 30 * GB)
    monkeypatch.setattr(exp, "disk_problem", lambda *a: None)
    monkeypatch.setattr(exp, "memory_problem", lambda *a: None)
    monkeypatch.setattr(exp, "log", lambda m: None)
    return vals


def test_label_runs_contour_label_once_with_its_budget(labelling):
    ran = _Ran()
    assert exp.label(0.25, False, runner=ran) == 0
    assert ran.calls == [("run", "--rm", "--no-deps", "contour-label", "run", "--max-usd", "0.25")]


@pytest.mark.parametrize("why", ["circles off", "live call", "no graph", "disk", "memory"])
def test_label_skips_rather_than_risk_the_main_instance(labelling, monkeypatch, why):
    if why == "circles off":
        labelling["SUSLIK_CIRCLES_DIR"] = ""
    if why == "live call":
        monkeypatch.setattr(exp, "live_call", lambda p: True)
    if why == "no graph":
        monkeypatch.setattr(exp, "graph_nodes", lambda: None)
    if why == "disk":
        monkeypatch.setattr(exp, "disk_problem", lambda *a: "free disk would fall")
    if why == "memory":
        monkeypatch.setattr(exp, "memory_problem", lambda *a: "too little memory left")
    ran = _Ran()
    assert exp.label(None, False, runner=ran) == 2 and ran.calls == []


def test_a_failed_pass_is_a_failure(labelling):
    assert exp.label(None, False, runner=_Ran(code=1)) == 1


@pytest.fixture
def tripping(labelling, monkeypatch, tmp_path):
    """trip-detect turned on, its folders in place and this user's, the graph loaded and checked."""
    checkout = tmp_path / "checkout"
    (checkout / "data" / "graph-subcap").mkdir(parents=True)
    (tmp_path / "circles" / "trips-found").mkdir(parents=True)
    labelling.update(SUSLIK_TRIP_DETECT="1", PUID=str(os.getuid()), COMPOSE_PROFILES="experimental-circles")
    monkeypatch.setattr(exp, "ROOT", str(checkout))
    monkeypatch.setattr(exp, "wait_healthy", lambda service, timeout_s: service == "graph-tools")
    said = []
    monkeypatch.setattr(exp, "log", said.append)
    return labelling, said


def test_trip_detect_runs_once_and_says_what_it_found(tripping):
    ran = _Ran(out="trip-detect: 2 trips\nRESULT 2 trip\n")
    assert exp.trip_detect(False, runner=ran) == 0
    assert ran.calls == [("run", "--rm", "--no-deps", "trip-detect", "run")]
    assert tripping[1][-1] == "trip-detect: 2 trip"


@pytest.mark.parametrize("off", ["circles off", "never turned on", "turned off", "not 1", "front desk off"])
def test_trip_detect_does_nothing_and_says_nothing_unless_the_owner_turned_it_on(tripping, off):
    vals, said = tripping
    if off == "circles off":
        vals["SUSLIK_CIRCLES_DIR"] = ""
    if off == "never turned on":
        del vals["SUSLIK_TRIP_DETECT"]
    if off == "turned off":
        vals["SUSLIK_TRIP_DETECT"] = ""
    if off == "not 1":
        vals["SUSLIK_TRIP_DETECT"] = "yes"
    if off == "front desk off":
        vals["COMPOSE_PROFILES"] = ""
    ran = _Ran()
    assert (exp.trip_detect(False, runner=ran), ran.calls, said) == (0, [], [])


@pytest.mark.parametrize("why", ["live call", "no graph", "graph not checked", "disk", "memory"])
def test_trip_detect_skips_rather_than_risk_the_main_instance(tripping, monkeypatch, why):
    if why == "live call":
        monkeypatch.setattr(exp, "live_call", lambda p: True)
    if why == "no graph":
        monkeypatch.setattr(exp, "graph_nodes", lambda: None)
    if why == "graph not checked":
        monkeypatch.setattr(exp, "wait_healthy", lambda service, timeout_s: False)
    if why == "disk":
        monkeypatch.setattr(exp, "disk_problem", lambda *a: "free disk would fall")
    if why == "memory":
        monkeypatch.setattr(exp, "memory_problem", lambda *a: "too little memory left")
    ran = _Ran()
    assert exp.trip_detect(False, runner=ran) == 2 and ran.calls == []
    assert tripping[1] and tripping[1][-1].startswith("trip-detect skipped: ")


@pytest.mark.parametrize("why", ["no trips-found", "no graph-subcap", "someone else's folders", "settings"])
def test_trip_detect_refuses_where_docker_would_make_a_folder_as_root(tripping, monkeypatch, tmp_path, why):
    vals, said = tripping
    if why == "no trips-found":
        (tmp_path / "circles" / "trips-found").rmdir()
    if why == "no graph-subcap":
        (tmp_path / "checkout" / "data" / "graph-subcap").rmdir()
    if why == "someone else's folders":
        vals["PUID"] = str(os.getuid() + 1)
    if why == "settings":
        monkeypatch.setattr(exp, "settings_problems", lambda s, v="": ["COMPOSE_PROJECT_NAME is the main instance's"])
    ran = _Ran()
    assert exp.trip_detect(False, runner=ran) == 1 and ran.calls == []
    assert said and "refused" in said[-1]
    assert not (tmp_path / "circles" / "trips-found").exists() or why != "no trips-found"


def test_trip_detect_dry_run_and_a_failed_run(tripping):
    ran = _Ran()
    assert exp.trip_detect(True, runner=ran) == 0 and ran.calls == []
    assert exp.trip_detect(False, runner=_Ran(code=1)) == 1


def test_the_main_instances_subscription_reaches_trip_detect_read_only():
    """Its model is the owner's subscription, through the main instance's assistant's token (this instance has no
    assistant of its own), read-only, never made by Docker; no swap, and the first the kernel picks."""
    import yaml
    svc = yaml.load(open(os.path.join(ROOT, "stack", "optional", "suslik", "EXPERIMENTAL_OF_DATA_DIR.yml"),
                         encoding="utf-8").read(),
                    type("L", (yaml.SafeLoader,), {"yaml_constructors": {**yaml.SafeLoader.yaml_constructors,
                         "!override": lambda ld, n: ld.construct_sequence(n)}}))["services"]["trip-detect"]
    assert svc["volumes"] == [{"type": "bind", "source": "${EXPERIMENTAL_OF_ASSISTANT_DIR:?}/state",
                               "target": "/oc-state", "read_only": True, "bind": {"create_host_path": False}}]
    assert svc["memswap_limit"] == "512m" and svc["oom_score_adj"] == 1000


@pytest.fixture
def parting(labelling, monkeypatch, tmp_path):
    """The front desk on, the folders contour-parts writes in place and this user's, the graph loaded and checked."""
    checkout = tmp_path / "checkout"
    (checkout / "data" / "graph-subcap").mkdir(parents=True)
    (tmp_path / "circles" / "labels").mkdir(parents=True)
    labelling.update(PUID=str(os.getuid()), COMPOSE_PROFILES="experimental-circles")
    monkeypatch.setattr(exp, "ROOT", str(checkout))
    monkeypatch.setattr(exp, "wait_healthy", lambda service, timeout_s: service == "graph-tools")
    said = []
    monkeypatch.setattr(exp, "log", said.append)
    return labelling, said


def test_parts_runs_contour_parts_once_and_says_how_many(parting):
    ran = _Ran(out="RESULT 23 part\n")
    assert exp.parts(False, runner=ran) == 0
    assert ran.calls == [("run", "--rm", "--no-deps", *KEY_ENV, *SORT_ENV, "contour-label", "parts")]
    assert parting[1][-1] == "parts: 23 part"
    assert exp.main(["parts", "--dry-run"]) == 0 and parting[1][-1] == "dry run: would run contour-label parts; guards fine"


@pytest.mark.parametrize("off", ["circles off", "front desk off"])
def test_parts_does_nothing_where_circles_or_its_front_desk_is_off(parting, off):
    vals, said = parting
    vals["SUSLIK_CIRCLES_DIR" if off == "circles off" else "COMPOSE_PROFILES"] = ""
    ran = _Ran()
    assert (exp.parts(False, runner=ran), ran.calls, said) == (0, [], [])


@pytest.mark.parametrize("why", ["live call", "no graph", "graph not checked", "disk", "memory"])
def test_parts_skips_rather_than_risk_the_main_instance(parting, monkeypatch, why):
    if why == "live call":
        monkeypatch.setattr(exp, "live_call", lambda p: True)
    if why == "no graph":
        monkeypatch.setattr(exp, "graph_nodes", lambda: None)
    if why == "graph not checked":
        monkeypatch.setattr(exp, "wait_healthy", lambda service, timeout_s: False)
    if why == "disk":
        monkeypatch.setattr(exp, "disk_problem", lambda *a: "free disk would fall")
    if why == "memory":
        monkeypatch.setattr(exp, "memory_problem", lambda *a: "too little memory left")
    ran = _Ran()
    assert exp.parts(False, runner=ran) == 2 and ran.calls == []
    assert parting[1][-1].startswith("parts skipped: ")


@pytest.mark.parametrize("why", ["no labels", "no graph-subcap", "someone else's folders", "settings"])
def test_parts_refuses_where_docker_would_make_a_folder_as_root(parting, monkeypatch, tmp_path, why):
    vals, said = parting
    if why == "no labels":
        (tmp_path / "circles" / "labels").rmdir()
    if why == "no graph-subcap":
        (tmp_path / "checkout" / "data" / "graph-subcap").rmdir()
    if why == "someone else's folders":
        vals["PUID"] = str(os.getuid() + 1)
    if why == "settings":
        monkeypatch.setattr(exp, "settings_problems", lambda s, v="": ["COMPOSE_PROJECT_NAME is the main instance's"])
    ran = _Ran()
    assert exp.parts(False, runner=ran) == 1 and ran.calls == [] and "refused" in said[-1]


def test_a_failed_parts_run_is_a_failure(parting):
    ran = _Ran(code=1)
    assert exp.parts(False, runner=ran) == 1 and len(ran.calls) == 1


# fact importance on the front-desk key alone, 8 calls at a time, $4.59 over all runs ($5 less the samples' $0.41)
KEY_ENV = ("-e", "FACT_IMPORTANCE_KEY=1", "-e", "FACT_IMPORTANCE_TOTAL_USD=4.59", "-e", "FACT_IMPORTANCE_WORKERS=8")
SORT_ENV = ("-e", "FACT_SORT_TOTAL_USD=3.5", "-e", "FACT_SORT_WORKERS=8")


def test_importance_runs_on_the_key_alone_with_the_parts_he_named_first_behind_parts_guards(parting, monkeypatch):
    ran = _Ran(out="RESULT 1200 fact\n")
    assert exp.importance("Kites,Boats", False, runner=ran) == 0
    assert ran.calls == [("run", "--rm", "--no-deps", *KEY_ENV, "contour-label", "importance", "--first", "Kites,Boats")]
    assert parting[1][-1] == "importance: 1200 fact"
    assert exp.main(["importance", "--dry-run"]) == 0
    assert parting[1][-1] == "dry run: would run contour-label importance; guards fine"
    monkeypatch.setattr(exp, "live_call", lambda p: True)
    ran = _Ran()
    assert exp.importance("", False, runner=ran) == 2 and ran.calls == []
    assert parting[1][-1] == "importance skipped: a live call is on in the main instance"


def test_sort_is_by_hand_on_the_key_alone_behind_parts_guards_and_never_in_cron(parting, monkeypatch):
    ran = _Ran(out="RESULT 1200 sorted, 0 left, $2.10 of $3.50\n")
    assert exp.sort(False, runner=ran) == 0
    assert ran.calls == [("run", "--rm", "--no-deps", *KEY_ENV, *SORT_ENV, "contour-label", "sort")]
    assert parting[1][-1] == "sort: 1200 sorted, 0 left, $2.10 of $3.50"
    assert exp.main(["sort", "--dry-run"]) == 0 and parting[1][-1] == "dry run: would run contour-label sort; guards fine"
    assert " sort" not in exp.cron_block("/srv/x", "/srv/x/data")
    # a failed run (its container removed with it): the type and place it printed, never more
    assert exp.sort(False, runner=_Ran(code=1, out="sorting: 3 asked\nFAILED KeyError at fact_sorting.py:200\n")) == 1
    assert parting[1][-1] == "sort failed (exit 1): KeyError at fact_sorting.py:200"
    assert exp.parts(False, runner=_Ran(code=137, out="")) == 1
    assert parting[1][-1] == "parts failed (exit 137): it said nothing more"
    monkeypatch.setattr(exp, "live_call", lambda p: True)
    ran = _Ran()
    assert exp.sort(False, runner=ran) == 2 and ran.calls == []
    assert parting[1][-1] == "sort skipped: a live call is on in the main instance"


def test_the_parts_reach_the_main_instances_subscription_read_only():
    """On an experimental instance, contour-label (and its automatic parts) has the main instance's assistant's
    subscription as its model, read-only, never made by Docker, with no swap, and the first the kernel picks
    (its main service: tests/test_stack.py)."""
    import yaml
    over = yaml.load(open(os.path.join(ROOT, "stack", "optional", "suslik", "EXPERIMENTAL_OF_DATA_DIR.yml"),
                          encoding="utf-8").read(),
                     type("L", (yaml.SafeLoader,), {"yaml_constructors": {**yaml.SafeLoader.yaml_constructors,
                          "!override": lambda ld, n: ld.construct_sequence(n)}}))["services"]["contour-label"]
    assert over["volumes"] == [{"type": "bind", "source": "${EXPERIMENTAL_OF_ASSISTANT_DIR:?}/state",
                                "target": "/oc-state", "read_only": True, "bind": {"create_host_path": False}}]
    assert over["memswap_limit"] == exp.PARTS_MEMORY == exp.LABEL_MEMORY and over["oom_score_adj"] == 1000


UPCOMING = [
    {"account": "personal", "calendar": "Invented", "id": "e1", "summary": "Invented standup",
     "start": "2027-01-12T09:00:00+00:00", "end": "2027-01-12T09:30:00+00:00", "all_day": False,
     "attendees": ["me@example.test", "a@example.test"], "self_email": "me@example.test",
     "organizer": "me@example.test", "self_response": "accepted", "uid": "u1"},
    {"account": "personal", "calendar": "Invented", "id": "e2", "summary": "Someone's invite",
     "start": "2027-01-13", "end": "2027-01-14", "all_day": True, "attendees": [], "self_email": "",
     "organizer": "x@example.test", "self_response": ""}]


def test_horizon_fills_what_the_main_export_lacks_strictly():
    import json
    meta, events = DI.horizon_from_upcoming([json.dumps(r) for r in UPCOMING] + ["not json"], 1_799_658_000_000)
    assert [c["id"] for c in meta["calendars"]] == ["personal/Invented"] and meta["covers_to"] == 1_799_658_000_000 + (7 * 24 - 1) * 3_600_000
    e1, e2 = events
    assert e1["organizer_self"] is True and e1["others"] == 1 and e2["organizer_self"] is False
    assert all(e["assistant"] is True and e["transparency"] == "opaque" for e in events)
    changed = DI.horizon_from_upcoming([json.dumps({**UPCOMING[0], "start": "2027-01-12T10:00:00+00:00"})],
                                        1)[1][0]
    assert changed["updated"] != e1["updated"]                 # any change is a new, unseen version


# -- asker-block: the machine's own Caddy in front of desk-edge (docs/modules/circles.md) ---------------------------

def _docs_block():
    import re
    doc = open(os.path.join(ROOT, "docs", "modules", "circles.md"), encoding="utf-8").read()
    blocks = re.findall(r"```caddyfile\n(.*?)```", doc, re.S)
    assert len(blocks) == 1
    return doc, blocks[0]


def _asker_blocks(monkeypatch, capsys):
    """(where, block text, port) for the docs and for `experimental.py asker-block` on invented settings."""
    doc, block = _docs_block()
    out = [("docs", block, exp.ASKER_PORT_DEFAULT)]
    for port in ("18999", ""):
        monkeypatch.setenv("ASKER_PUBLIC_NAME", "ask.example.net")
        monkeypatch.setenv("EXPERIMENTAL_ASKER_PORT", port)
        assert exp.main(["asker-block"]) == 0
        printed = capsys.readouterr().out
        assert printed.startswith(f"# {exp.ASKER_TMPFILES}, then: sudo systemd-tmpfiles --create {exp.ASKER_TMPFILES}\n"
                                  f"{exp.asker_tmpfiles_line()}\n")
        out.append((f"printed, port {port or 'default'}", printed.split("# the machine's Caddyfile\n", 1)[1],
                    port or exp.ASKER_PORT_DEFAULT))
    return doc, out


def test_the_host_block_for_the_asker_trusts_no_header_proxies_to_the_setting_and_keeps_the_log_by_time(
        monkeypatch, capsys):
    """The machine's Caddy block, as the docs show it and as `experimental.py asker-block` prints it: it sets and
    trusts no forwarded header (desk-edge trusts this hop, so the edge's rate limit counts each asker), proxies to
    EXPERIMENTAL_ASKER_PORT on the loopback, filters the log as public-edge does and keeps it by time, at most 7 days,
    on /run (a tmpfs) whose directory systemd-tmpfiles makes after each boot."""
    import re
    doc, blocks = _asker_blocks(monkeypatch, capsys)
    assert blocks[0][1] == exp.asker_host_block("ask.example.org", exp.ASKER_PORT_DEFAULT)
    overlay = open(os.path.join(ROOT, "stack", "optional", "suslik", "EXPERIMENTAL_OF_DATA_DIR.yml"),
                   encoding="utf-8").read()
    assert f'"127.0.0.1:${{EXPERIMENTAL_ASKER_PORT:-{exp.ASKER_PORT_DEFAULT}}}:8080"' in overlay
    public = open(os.path.join(ROOT, "stack", "public", "Caddyfile.tmpl"), encoding="utf-8").read()
    for where, block, port in blocks:
        lines = [l.strip() for l in block.splitlines()]
        assert not any("trusted_proxies" in l or l.startswith("header_up") or "X-Forwarded" in l for l in lines), where
        assert [l for l in lines if l.startswith("reverse_proxy")] == [f"reverse_proxy 127.0.0.1:{port}"], where
        for keep in ('request>uri regexp [?#].*$ ""', "request>headers>Cookie delete",
                     "request>headers>Referer delete", "request>headers>Authorization delete",
                     "resp_headers>Set-Cookie delete"):
            assert keep in lines, (where, keep)
        # kept by time, exactly as public-edge keeps its own (tests/test_stack.py proves those lines keep <= 7 days)
        roll = [l for l in lines if l.startswith("roll_")]
        assert roll and all(f"\t\t\t{l}\n" in public for l in roll), (where, roll)
        assert {l.split()[0] for l in roll} >= {"roll_at", "roll_interval", "roll_keep_for", "roll_keep", "roll_size"}
        path = re.findall(r"^output file (\S+) \{$", "\n".join(lines), re.M)
        assert len(path) == 1 and path[0].startswith("/run/") and "/var/log" not in block, where
        assert os.path.dirname(path[0]) == exp.ASKER_LOG_DIR, where
    assert exp.asker_tmpfiles_line() == f"d {exp.ASKER_LOG_DIR} 0750 caddy caddy -"
    assert f"`{exp.asker_tmpfiles_line()}` in `{exp.ASKER_TMPFILES}`" in doc
    assert f"`sudo systemd-tmpfiles --create {exp.ASKER_TMPFILES}`" in doc
    # no name, no block
    monkeypatch.setenv("ASKER_PUBLIC_NAME", "")
    assert exp.main(["asker-block"]) == 1 and "ASKER_PUBLIC_NAME" in capsys.readouterr().err


@pytest.mark.parametrize("flag", [True, False])
def test_a_ship_makes_the_circles_directories_only_with_a_stack_init_that_can(tmp_path, flag):
    """An older release's stack-init ignores the flag and would do all of its work: a ship back must not run it."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "stack-init.py").write_text(
        ("# --circles-dirs\n" if flag else "") + "import sys; open('ran', 'w').write(' '.join(sys.argv[1:]))\n")
    r = subprocess.run(["bash", "-c", "set -euo pipefail; " + exp.CIRCLES_DIRS], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "ran").exists() is flag
    if flag:
        assert (tmp_path / "ran").read_text() == "--circles-dirs"
    src = open(exp.__file__, encoding="utf-8").read()
    assert src.index("{CIRCLES_DIRS}") < src.index("--no-deps suslik-gateway")       # a failure stops it before anything starts


@pytest.mark.parametrize("keyring", ["on", "off", None])
def test_a_ship_stops_for_a_missing_circles_folder_only_where_the_keyring_needs_it(tmp_path, keyring):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "instance.env").write_text(f"SUSLIK_KEYRING={keyring}\n" if keyring else "")
    (tmp_path / "scripts" / "stack-init.py").write_text("# --circles-dirs\nraise SystemExit(1)\n")
    r = subprocess.run(["bash", "-c", "set -euo pipefail; " + exp.CIRCLES_DIRS + "; echo went on"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert (r.returncode == 0 and "went on" in r.stdout and "circles folder" in r.stderr) if keyring != "on" else \
        (r.returncode == 1 and "went on" not in r.stdout)


def test_ship_copies_images_only_to_another_docker(monkeypatch):
    calls = []
    monkeypatch.setattr(exp, "run", lambda cmd, dry_run, **kw: calls.append((cmd if isinstance(cmd, str) else " ".join(cmd), kw.get("check", True))))
    images = {"ghcr.io/o/r/gateway:exp-9": "ghcr.io/o/r/gateway@sha256:" + "a" * 64}
    exp.deliver("host", images, same=True, dry_run=False, env={})
    # a workspace on the server itself: the pull is the delivery, and nothing of it is removed
    assert [c for c, _ in calls] == ["docker pull -q ghcr.io/o/r/gateway@sha256:" + "a" * 64,
                                     "docker tag ghcr.io/o/r/gateway@sha256:" + "a" * 64 + " ghcr.io/o/r/gateway:exp-9"]
    calls.clear()
    exp.deliver("host", images, same=False, dry_run=False, env={})
    assert any("docker load" in c and "ssh host" in c for c, _ in calls)
    rmi = [(c, check) for c, check in calls if c.startswith("docker rmi")]
    assert rmi and not rmi[0][1], "removing this machine's copy is best effort"


def test_docker_id_is_empty_when_docker_does_not_answer(monkeypatch):
    monkeypatch.setattr(exp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "no"))
    assert exp.docker_id(None) == "" and exp.docker_id("host") == ""


# ── after each load: the sealed items out of the copy, before graph-tools serves it (graph-tools/sealed_copy.py) ──
RO = [{"Destination": exp.SNAPSHOTS_IN_MEMGRAPH, "RW": False}, {"Destination": "/var/lib/memgraph", "RW": True}]


class _Stack:
    def __init__(self, prune_rc=0):
        self.calls, self.prune_rc = [], prune_rc

    def __call__(self, *args, check=True, capture=False):
        self.calls.append(args)
        rc = self.prune_rc if "--prune" in args else 0
        return subprocess.CompletedProcess(list(args), rc, "", "")


def test_graph_tools_starts_only_after_the_pass_over_the_sealed_items():
    st = _Stack()
    assert exp.serve_after_load(runner=st, mounts=RO) is None
    assert st.calls == [("run", "--rm", "--no-deps", "contour-seal", "--prune"), ("up", "-d", "--no-deps", "graph-tools")]


@pytest.mark.parametrize("mounts", [[{"Destination": exp.SNAPSHOTS_IN_MEMGRAPH, "RW": True}], [],
                                    [{"Destination": exp.SNAPSHOTS_IN_MEMGRAPH}], RO + RO[:1]])
def test_a_snapshot_directory_that_is_not_read_only_stops_it_before_anything_runs(mounts):
    st = _Stack()
    assert exp.serve_after_load(runner=st, mounts=mounts) is not None
    assert st.calls == []


def test_a_failed_pass_leaves_graph_tools_stopped():
    st = _Stack(prune_rc=1)
    assert "failed" in exp.serve_after_load(runner=st, mounts=RO)
    assert st.calls == [("run", "--rm", "--no-deps", "contour-seal", "--prune")]


def test_every_reload_goes_through_the_pass():
    """refresh-graph starts graph-tools only through serve_after_load, after Memgraph has loaded the snapshot."""
    import inspect
    src = inspect.getsource(exp.refresh_graph)
    assert "serve_after_load()" in src and '"graph-tools"' not in src.split("serve_after_load()")[1]
    assert src.index('stack("up", "-d", "--no-deps", "memgraph")') < src.index("serve_after_load()")
    whole = open(os.path.join(ROOT, "scripts", "experimental.py"), encoding="utf-8").read()
    assert whole.count('"up", "-d", "--no-deps", "graph-tools"') == 1


# ── the copy's text indexes: rebuilt from each snapshot alone, deleted before every load and after a failed one ──
class _Refresh:
    """refresh_graph with the machine stood in for: `fail` says which step of the load fails, if any."""

    def __init__(self, monkeypatch, tmp_path, fail=None, stuck=False):
        self.data, self.calls, self.fail, self.logs = tmp_path / "data", [], fail, []
        self.index = self.data / "memgraph" / "data" / "text_indices"
        self.index.mkdir(parents=True)
        (self.index / "segment").write_text("every text of the last load")
        env = {"DATA_DIR": str(self.data), "EXPERIMENTAL_OF_DATA_DIR": str(tmp_path / "main")}
        snap = [("s1", 0.0, 10)]
        for name, fn in {"get": lambda k, d="": env.get(k, d), "current_settings": dict,
                         "settings_problems": lambda s: [], "live_call": lambda p: False,
                         "snapshot_entries": lambda d: snap, "snapshot_problem": lambda a, b, now: None,
                         "newest_snapshot": lambda entries: entries[-1],
                         "dir_size": lambda d: 0, "disk_problem": lambda *a: None,
                         "memory_problem": lambda *a: "too little memory" if self.fail == "memory" else None,
                         "stack": self.stack, "wait_healthy": lambda s, t: self.fail != "healthy",
                         "graph_nodes": lambda: 0 if self.fail == "nodes" else 5, "snapshot_files_open": list,
                         "serve_after_load": lambda: "the pass failed" if self.fail == "pass" else None,
                         "container": lambda s: s, "log": self.logs.append}.items():
            monkeypatch.setattr(exp, name, fn)
        monkeypatch.setattr(exp.time, "sleep", lambda s: None)
        monkeypatch.setattr(exp.shutil, "disk_usage", lambda p: type("Usage", (), {"free": 100 * GB})())
        monkeypatch.setattr(exp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "/", ""))
        if stuck:                                    # a file it may not delete (another owner, a read-only mount)
            def rmtree(path, ignore_errors=False):
                if not ignore_errors:
                    raise PermissionError(13, "Permission denied", os.path.join(path, "segment"))
            monkeypatch.setattr(exp.shutil, "rmtree", rmtree)

    def stack(self, *args, check=True, capture=False):
        self.calls.append((args, self.index.exists()))
        if args[:1] == ("up",):                      # the load builds its text indexes again
            self.index.mkdir(parents=True, exist_ok=True)
            (self.index / "segment").write_text("every text of this load")
        return subprocess.CompletedProcess(list(args), 0, "", "")


def test_the_refresh_deletes_the_text_indexes_of_the_last_load_before_it_loads(monkeypatch, tmp_path):
    r = _Refresh(monkeypatch, tmp_path)
    assert exp.refresh_graph(None, False) == 0
    assert (("up", "-d", "--no-deps", "memgraph"), False) in r.calls       # none from before when it starts
    assert (r.index / "segment").read_text() == "every text of this load"


@pytest.mark.parametrize("step", ["healthy", "nodes", "pass"])
def test_a_failed_load_leaves_no_text_index_behind(monkeypatch, tmp_path, step):
    r = _Refresh(monkeypatch, tmp_path, fail=step)
    assert exp.refresh_graph(None, False) == 1
    assert not r.index.exists()
    assert r.calls[-1][0] == ("stop", "graph-tools", "memgraph")          # stopped first: nothing writes them again


def test_a_refresh_skipped_for_memory_leaves_no_text_index_behind(monkeypatch, tmp_path):
    """Its Memgraph stays stopped until the next refresh, maybe a day: so do the last load's texts not stay."""
    r = _Refresh(monkeypatch, tmp_path, fail="memory")
    assert exp.refresh_graph(None, False) == 2
    assert not r.index.exists() and not any(args[:1] == ("up",) for args, _ in r.calls)


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes what a read-only directory holds")
def test_what_can_be_deleted_is_deleted_past_what_cannot(tmp_path):
    for locked in "abcde":            # each in turn: the order a delete takes them in depends on the Python version
        data = tmp_path / locked
        where = data / "memgraph" / "data" / "text_indices"
        for name in "abcde":
            (where / name).mkdir(parents=True)
            (where / name / "segment").write_text("texts")
        (where / locked).chmod(0o555)
        try:
            why = exp.discard_text_indexes(str(data))
            assert "could not be deleted" in (why or "") and os.listdir(where) == [locked], (locked, why)
        finally:
            (where / locked).chmod(0o755)


def test_a_refresh_that_cannot_delete_the_text_indexes_does_not_load(monkeypatch, tmp_path):
    r = _Refresh(monkeypatch, tmp_path, stuck=True)
    assert exp.refresh_graph(None, False) == 1
    assert not any(args[:1] == ("up",) for args, _ in r.calls) and (r.index / "segment").exists()
    assert any(m.startswith("failed, and this graph stays stopped: the text indexes in ") and "could not be deleted"
               in m for m in r.logs), r.logs


def test_a_failed_load_says_when_its_text_indexes_could_not_be_deleted(monkeypatch, tmp_path):
    r = _Refresh(monkeypatch, tmp_path, fail="pass")
    # the delete before the load works; the one after the failed load does not
    said = iter([None, "the text indexes in x could not be deleted: no"])
    monkeypatch.setattr(exp, "discard_text_indexes", lambda data: next(said))
    assert exp.refresh_graph(None, False) == 1
    assert r.logs[-1] == "failed, and this graph stays stopped: the text indexes in x could not be deleted: no"


def test_text_indexes_still_there_after_the_delete_are_reported(monkeypatch, tmp_path):
    where = tmp_path / "memgraph" / "data" / "text_indices"
    where.mkdir(parents=True)
    with monkeypatch.context() as m:
        m.setattr(exp.shutil, "rmtree", lambda path, **kw: None)           # a delete that says it worked
        assert exp.discard_text_indexes(str(tmp_path)) == f"the text indexes in {where} are still there"
    assert exp.discard_text_indexes(str(tmp_path)) is None and not where.exists()
    assert exp.discard_text_indexes(str(tmp_path)) is None                             # nothing to delete
