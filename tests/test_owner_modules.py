# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's own modules (docs/modules/owner-modules.md): a module.json in DATA_DIR/modules/<id>/ is checked against
connectors/module.schema.json and its folder, refused when it asks for more than the stack gives a module, and
turned into compose services with the stack's hardening, a connectors-proxy route and scheduler jobs. None of it is
ever distributed: no image of an owner module is in the build matrix, a release lock or a workflow. The LinkedIn
example is the worked case. Every key here is invented; none is printed."""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import images_lock  # noqa: E402
import jobs as manifest  # noqa: E402
import owner_modules as om  # noqa: E402
import pins  # noqa: E402

EXAMPLE = pathlib.Path(ROOT, "docs", "examples", "owner-modules", "linkedin")
TAKEN = frozenset(pins.compose_services(ROOT))


def _install(tmp_path, example=EXAMPLE) -> pathlib.Path:
    """The example installed as its README says: copied into DATA_DIR/modules, with its data folders and a key."""
    folder = tmp_path / "data" / "modules" / example.name
    shutil.copytree(example, folder)
    for d in ("session", "state", "secrets"):
        (folder / d).mkdir(mode=0o700)
    (folder / "token").write_text("0" * 64 + "\n")
    (folder / "token").chmod(0o600)
    if example.name == "camoucat":
        (folder / "captcha-key").touch(mode=0o600)
    return folder


def _edit(folder: pathlib.Path, change) -> None:
    d = json.loads((folder / "module.json").read_text())
    change(d)
    (folder / "module.json").write_text(json.dumps(d))


def _reasons(folder) -> list[str]:
    with pytest.raises(om.definition.Invalid) as e:
        om.load(str(folder), TAKEN)
    return e.value.reasons


# ── the example ────────────────────────────────────────────────────────────────────────────────
def test_the_linkedin_example_is_accepted_as_installed(tmp_path):
    m = om.load(str(_install(tmp_path)), TAKEN)
    assert m.id == "linkedin" and [c["name"] for c in m.d["containers"]] == ["linkedin-mcp"]
    assert [j["id"] for j in m.d["jobs"]] == ["check", "watch", "login"]


def test_the_example_is_not_accepted_before_it_is_installed():
    # no session, no key: a mount and the key name files the owner makes, so the bare example is refused
    reasons = _reasons(EXAMPLE)
    assert any("mounts[0].source must be an existing file or directory" in r for r in reasons)
    assert any(r.startswith("mcp.bearer must be a file") for r in reasons)


def test_the_example_pins_its_base_in_the_definition_and_the_dockerfile(tmp_path):
    d = json.loads((EXAMPLE / "module.json").read_text())
    pin = d["containers"][0]["build"]["from"]
    assert om._from_lines(str(EXAMPLE / "image" / "Dockerfile")) == [pin]
    folder = _install(tmp_path)
    df = folder / "image" / "Dockerfile"
    df.write_text(df.read_text().replace(pin, "stickerdaniel/linkedin-mcp-server:latest"))
    assert any("build.from: every FROM of its Dockerfile must be" in r for r in _reasons(folder))


def test_the_autologin_wait_takes_what_the_tool_passes_it():
    """linkedin-mcp 4.32 calls wait_for_manual_login(page, timeout=..., stop_when=...). The replacement here took
    (page, timeout) only, so the automatic sign-in would have died with a TypeError the next time LinkedIn signed
    Suslik out. It takes the rest as keywords and passes them on to the tool's own wait."""
    import ast
    path = EXAMPLE / "image" / "jobs" / "autologin.py"
    tree = ast.parse(path.read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_type_credentials_then_wait")
    assert fn.args.kwarg is not None, path
    waits = [c for c in ast.walk(fn) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_wait_for_person"]
    assert waits and all(any(k.arg is None for k in c.keywords) for c in waits), path


CAMOUCAT = EXAMPLE.parent / "camoucat"


def test_the_camoucat_example_goes_out_through_the_exit_node_alone(tmp_path):
    m = om.load(str(_install(tmp_path, CAMOUCAT)), TAKEN)
    (c,) = m.d["containers"]
    assert c["exitNode"] is True and "egress" not in c
    assert c["environment"]["CAMOUCAT_TELEMETRY"] == "0"
    assert om._from_lines(str(CAMOUCAT / "image" / "Dockerfile")) == [c["build"]["from"]]


def test_the_two_halves_of_camoucats_captcha_solver_are_one_version():
    image = CAMOUCAT / "image"
    version = json.loads((image / "package.json").read_text())["dependencies"]["captchakraken"]
    for name in ("requirements.in", "requirements.txt"):
        assert f"captchakraken=={version}" in (image / name).read_text(), name


# ── refusals ───────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("key, value, says", [
    ("privileged", True, "privileged mode is never given"),
    ("network_mode", "host", "never the host's"),
    ("networks", ["host"], "networks come from the stack"),
    ("ports", ["8000:8000"], "publishes no port"),
    ("volumes", ["/var/run/docker.sock:/var/run/docker.sock"], "mounts only paths of its own folder"),
    ("cap_add", ["SYS_ADMIN"], "no capability"),
    ("devices", ["/dev/kvm"], "no host device"),
    ("pid", "host", "no namespace"),
    ("ipc", "host", "no namespace"),
    ("security_opt", ["seccomp=unconfined"], "the stack's"),
])
def test_what_the_stack_never_gives_a_module_is_refused(tmp_path, key, value, says):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d["containers"][0].update({key: value}))
    assert any(r.startswith(f"containers[0].{key} is refused") and says in r for r in _reasons(folder))


@pytest.mark.parametrize("source", ["../outside", "session/../../outside", "/etc/passwd", "."])
def test_a_mount_outside_the_folder_is_refused(tmp_path, source):
    folder = _install(tmp_path)
    (folder.parent.parent / "outside").mkdir()
    _edit(folder, lambda d: d["containers"][0]["mounts"].append({"source": source, "target": "/x"}))
    assert any(r.startswith("containers[0].mounts[2].source") for r in _reasons(folder))


def test_a_link_out_of_the_folder_is_refused_also_to_the_docker_socket(tmp_path):
    folder = _install(tmp_path)
    (folder / "sock").symlink_to("/var/run/docker.sock")
    (folder / "away").symlink_to(tmp_path)
    _edit(folder, lambda d: d["containers"][0]["mounts"].extend(
        [{"source": "sock", "target": "/var/run/docker.sock"}, {"source": "away", "target": "/away"}]))
    reasons = _reasons(folder)
    assert any(r.startswith("containers[0].mounts[2].source must be a path inside") for r in reasons)
    assert any(r.startswith("containers[0].mounts[3].source must be a path inside") for r in reasons)


def test_a_socket_inside_the_folder_is_not_a_mount():
    import tempfile
    short = tempfile.mkdtemp(dir="/tmp")              # a socket's path has a short limit
    folder = _install(pathlib.Path(short))
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(str(folder / "s"))
        _edit(folder, lambda d: d["containers"][0]["mounts"].append({"source": "s", "target": "/s"}))
        assert any("mounts[2].source must be an existing file or directory" in r for r in _reasons(folder))
    finally:
        s.close()
        shutil.rmtree(short)


def test_a_module_folder_that_is_a_link_elsewhere_is_refused(tmp_path):
    real = _install(tmp_path / "elsewhere")
    base = tmp_path / "data" / "modules"
    base.mkdir(parents=True)
    (base / "linkedin").symlink_to(real)
    with pytest.raises(om.definition.Invalid) as e:
        om.load(str(base / "linkedin"), TAKEN, parent=str(base))
    assert "not a link to another place" in e.value.reasons[0]


@pytest.mark.parametrize("change, says", [
    (lambda d: d["containers"][0].update(name="connectors-proxy"), "must be linkedin or start with linkedin-"),
    (lambda d: d.update(id="other"), "id must be the folder's name"),
    (lambda d: d["containers"][0].update(image="example/app:1@sha256:" + "a" * 64), "exactly one of build"),
    (lambda d: d["containers"][0].update(user="0:0"), "other than root"),
    (lambda d: d["containers"][0]["build"].update(context="../.."), "climb out"),
    (lambda d: d["mcp"].update(container="elsewhere"), "not one of the module's containers"),
    (lambda d: d["jobs"][0].update(every="30s"), "at least 1m"),
    (lambda d: d["jobs"][1].pop("every") and d["jobs"][1].update(cron=["0 * * * *"]), "onlyIf.logs needs every"),
    (lambda d: d["jobs"][1]["onlyIf"].update(logs="(a+)+$"), "could take very long"),
    (lambda d: d["jobs"][2]["mounts"].append({"source": "token", "target": "/module-state"}), "mounted twice"),
    (lambda d: d["jobs"][0].update(run=["python3 -c x"]), "one word"),
    (lambda d: d.update(extra=1), "not a field a module definition has"),
])
def test_a_definition_that_does_not_hold_is_refused_with_the_reason(tmp_path, change, says):
    folder = _install(tmp_path)
    _edit(folder, change)
    assert any(says in r for r in _reasons(folder)), _reasons(folder)


def test_a_container_named_like_a_stack_service_is_refused(tmp_path):
    folder = _install(tmp_path)
    assert any("is a service of the stack itself" in r
               for r in _reasons_with(folder, TAKEN | {"linkedin-mcp"}))


def _reasons_with(folder, taken):
    with pytest.raises(om.definition.Invalid) as e:
        om.load(str(folder), taken)
    return e.value.reasons


def test_a_key_others_can_read_is_refused(tmp_path):
    folder = _install(tmp_path)
    (folder / "token").chmod(0o644)
    assert any("readable by its owner only" in r for r in _reasons(folder))


def test_only_the_modules_owner_modules_names_are_on_and_a_refused_one_is_said(tmp_path):
    _install(tmp_path)
    (tmp_path / "data" / "modules" / "broken").mkdir()
    get = {"DATA_DIR": str(tmp_path / "data")}.get
    mods, refused = om.enabled(lambda k: get(k, ""), lambda k: ["linkedin", "broken", "Bad!"], TAKEN)
    assert [m.id for m in mods] == ["linkedin"]
    assert refused[0].startswith("broken is refused: broken/module.json cannot be read")
    assert refused[1] == "'Bad!' is not a module id"
    assert om.enabled(lambda k: get(k, ""), lambda k: [], TAKEN) == ([], [])


# ── what the stack gets ────────────────────────────────────────────────────────────────────────
def _fragment(tmp_path):
    m = om.load(str(_install(tmp_path)), TAKEN)
    return m, om.fragment([m], str(tmp_path / "routes"))


def test_a_module_image_carries_the_label_a_hosts_image_prune_keeps(tmp_path):
    """Docker's `image prune -a` untags an image a container still uses when that image has a second tag: it removes
    its references one by one, and only the last one is refused. A module image with :local and another tag lost
    :local overnight that way, and the next `stack up --no-build` failed with "No such image". The keep label takes
    it out of the prune altogether (docs/INSTALL.md "Cleaning up images")."""
    _, doc = _fragment(tmp_path)
    assert doc["services"]["linkedin-mcp"]["build"]["labels"] == {om.KEEP_LABEL: "true"}
    assert om.KEEP_LABEL == "me.jagajaga.suslik.keep"


def test_every_module_service_has_the_stacks_hardening_and_only_its_own_folder(tmp_path):
    m, doc = _fragment(tmp_path)
    svc = doc["services"]["linkedin-mcp"]
    assert svc["security_opt"] == ["no-new-privileges:true"] and svc["cap_drop"] == ["ALL"]
    assert svc["mem_limit"] == "3g" and svc["pids_limit"] == 1024 and svc["restart"] == "unless-stopped"
    assert svc["networks"] == {"modules": {"aliases": ["linkedin-mcp.modules"]}, "egress": {}}
    assert "ports" not in svc and "privileged" not in svc
    assert svc["profiles"] == ["owner-linkedin"] and svc["labels"] == {"suslik.owner-module": "linkedin", "suslik.module-version": "1"}
    assert svc["image"] == "localhost/suslik-owner/linkedin-mcp:local" and svc["pull_policy"] == "never"
    assert svc["build"]["context"] == os.path.join(m.folder, "image")
    for v in svc["volumes"]:
        assert v["source"].startswith(m.folder + "/") and v["bind"] == {"create_host_path": False}
    assert {v["target"]: v["read_only"] for v in svc["volumes"]} == {"/home/pwuser/.linkedin-mcp": False,
                                                                     "/run/linkedin-token": True}


def test_a_module_runs_with_an_init_and_its_limits_so_a_leak_ends_in_a_restart(tmp_path):
    _, doc = _fragment(tmp_path)
    svc = doc["services"]["linkedin-mcp"]
    assert svc["init"] is True and svc["pids_limit"] and svc["mem_limit"]


def test_the_scheduler_joins_the_modules_network_alone_to_check_the_mcp_servers(tmp_path):
    _, doc = _fragment(tmp_path)
    assert doc["services"]["scheduler"] == {"networks": {"modules": {}}}
    assert "scheduler" in TAKEN                                   # the stack's own service, not a new one


def test_a_module_without_mcp_server_does_not_bring_the_scheduler(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d.pop("mcp"))
    m = om.load(str(folder), TAKEN)
    assert set(om.fragment([m], str(tmp_path / "routes"))["services"]) == {"linkedin-mcp"}


@pytest.mark.parametrize("liveness, says", [
    ({"probe": "sometimes"}, "liveness.probe"),
    ({"timeout": "10m"}, "liveness.timeout must be between 1s and 2m"),
    ({"failures": 0}, "liveness.failures"),
    ({"often": "1m"}, "liveness"),
    ({"tool": "get_status", "every": "1m"}, "liveness.every must be between 2m and 1d"),
    ({"tool": "get_status", "probe": "healthcheck"}, "liveness.tool, args and every need the mcp probe"),
    ({"args": {"a": 1}}, "liveness.tool, args and every need the mcp probe"),
    ({"tool": "bad name"}, "liveness.tool"),
    ({"maxPids": 1}, "liveness.maxPids"),
])
def test_a_wrong_liveness_is_refused(tmp_path, liveness, says):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d.update(liveness=liveness))
    assert any(says in r for r in _reasons(folder))


def test_a_tool_probe_and_resource_limits_are_accepted(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d.update(liveness={"tool": "get_status", "args": {"verbose": False}, "every": "15m",
                                               "timeout": "90s", "maxPids": 800, "maxMemoryMb": 2900}))
    assert om.load(str(folder), TAKEN).d["liveness"]["tool"] == "get_status"


def test_an_mcp_liveness_needs_an_mcp_server(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: (d.pop("mcp"), d.update(liveness={"probe": "mcp"})))
    assert "liveness.probe mcp needs an mcp server." in _reasons(folder)


def test_a_module_without_egress_is_on_the_internal_network_only(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d["containers"][0].pop("egress"))
    m = om.load(str(folder), TAKEN)
    assert om.service(m, m.d["containers"][0])["networks"] == {"modules": {"aliases": ["linkedin-mcp.modules"]}}


# ── exitNode: out through the owner's exit node, and by no other way ─────────────────────────────
def _exit(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: (d["containers"][0].pop("egress"), d["containers"][0].update(exitNode=True)))
    return folder


def test_an_exit_node_container_reaches_the_tailscale_proxy_and_has_no_other_way_out(tmp_path):
    m = om.load(str(_exit(tmp_path)), TAKEN)
    doc = om.fragment([m], str(tmp_path / "routes"))
    assert doc["services"]["linkedin-mcp"]["networks"] == {"modules": {"aliases": ["linkedin-mcp.modules"]}, "exit": {}}
    assert doc["services"]["ts-openclaw"] == {"networks": {"exit": {}}}
    net = pins_networks()["exit"]
    assert "internal: true" in net and "${STACK_NET:-10.213.7}.224/28" in net


def test_the_tailscale_proxy_joins_the_exit_network_only_for_a_module_that_asks(tmp_path):
    _, doc = _fragment(tmp_path)
    assert "ts-openclaw" not in doc["services"]


def test_an_exit_node_container_with_egress_is_refused(tmp_path):
    folder = _exit(tmp_path)
    _edit(folder, lambda d: d["containers"][0].update(egress=True))
    assert any(r.startswith("containers[0] says egress and exitNode") for r in _reasons(folder))


@pytest.mark.parametrize("modules, on", [(["tailnet"], True), ([], False)])
def test_a_module_that_needs_the_exit_node_needs_the_tailnet_module(tmp_path, modules, on):
    _exit(tmp_path)
    lists = {"OWNER_MODULES": ["linkedin"], "MODULES": modules}
    mods, refused = om.enabled(lambda k: {"DATA_DIR": str(tmp_path / "data")}.get(k, ""), lambda k: lists.get(k, []), TAKEN)
    assert bool(mods) is on
    assert refused == ([] if on else ["linkedin is refused: it goes out through your exit node, which needs the tailnet module"])


def test_compose_reads_a_modules_values_as_written(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d["containers"][0]["environment"].update(X="${NEO4J_PASSWORD}"))
    m = om.load(str(folder), TAKEN)
    assert om.service(m, m.d["containers"][0])["environment"]["X"] == "$${NEO4J_PASSWORD}"


def test_the_proxy_joins_the_modules_network_with_the_route_and_the_key_only(tmp_path):
    m, doc = _fragment(tmp_path)
    proxy = doc["services"]["connectors-proxy"]
    assert set(proxy) == {"labels", "networks", "volumes"} and proxy["networks"] == {"modules": {}}
    assert [(v["source"], v["target"], v["read_only"]) for v in proxy["volumes"]] == [
        (str(tmp_path / "routes"), "/run/modules", True), (os.path.join(m.folder, "token"), "/run/module-keys/linkedin", True)]
    assert om.route(m) == "import owner_module linkedin linkedin-mcp.modules:8000 linkedin-mcp:8000 /mcp\n"
    caddy = pathlib.Path(ROOT, "stack", "connectors", "proxy.Caddyfile").read_text()
    assert "(owner_module) {" in caddy and "(owner_module_open) {" in caddy and "import /run/modules/*.caddy" in caddy
    assert 'header_up Authorization "Bearer {file./run/module-keys/{args[0]}}"' in caddy


def test_the_assistant_gets_the_proxys_address_and_no_key(tmp_path):
    m, _ = _fragment(tmp_path)
    assert om.openclaw([m]) == {"linkedin": {"url": "http://connectors-proxy:8000/m/linkedin/mcp",
                                             "transport": "streamable-http", "enabled": True, "requestTimeoutMs": 200000,
                                             "toolFilter": {"exclude": m.d["mcp"]["hideTools"]}}}


def test_the_tools_a_module_hides_never_reach_the_assistant_and_none_hidden_means_no_filter(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d["mcp"].update(hideTools=["send_*", "submit_easy_apply"]))
    entry = om.openclaw([om.load(str(folder), TAKEN)])["linkedin"]
    assert entry["toolFilter"] == {"exclude": ["send_*", "submit_easy_apply"]}
    _edit(folder, lambda d: d["mcp"].pop("hideTools"))
    assert "toolFilter" not in om.openclaw([om.load(str(folder), TAKEN)])["linkedin"]
    _edit(folder, lambda d: d["mcp"].update(hideTools=["no spaces"]))
    assert any("hideTools" in r for r in _reasons(folder))


def test_the_example_keeps_what_cannot_be_undone_and_the_remote_catalog_off_by_default(tmp_path):
    """submit_easy_apply sends a job application as the owner and cannot be taken back; save_job writes to his list.
    The assistant gets neither, nor the sign-in view tools this HTTP connection cannot show, unless he takes a name
    out. The server's remote catalog (4.32: tools fetched from its author at start, calls sent there) stays off."""
    m = om.load(str(_install(tmp_path)), TAKEN)
    hidden = set(om.openclaw([m])["linkedin"]["toolFilter"]["exclude"])
    assert {"submit_easy_apply", "save_job", "open_login", "login_view_*"} <= hidden
    assert m.d["containers"][0]["environment"]["LINKEDIN_MCP_REMOTE_TOOLS"] == "off"


def test_the_modules_network_is_internal_and_inside_the_stacks_range():
    net = pins_networks()["modules"]
    assert "internal: true" in net and "${STACK_NET:-10.213.7}.144/28" in net


def pins_networks() -> dict[str, str]:
    text = pathlib.Path(ROOT, "stack", "compose.yml").read_text()
    body = text[text.index("\nnetworks:\n"):text.index("\nvolumes:\n")]
    out, name = {}, None
    for line in body.splitlines()[2:]:
        if line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
            name = line.strip()[:-1]
            out[name] = ""
        elif name:
            out[name] += line + "\n"
    return out


def test_written_files_are_the_compose_file_and_the_routes_of_whats_on(tmp_path):
    m, _ = _fragment(tmp_path)
    out = tmp_path / "state"
    (out / "routes").mkdir(parents=True)
    (out / "routes" / "gone.caddy").write_text("import owner_module gone gone:1 /mcp\n")
    path = om.write([m], str(out))
    assert json.loads(pathlib.Path(path).read_text())["services"]["linkedin-mcp"]["labels"] == {om.LABEL: "linkedin", om.VERSION_LABEL: "1"}
    assert sorted(os.listdir(out / "routes")) == ["linkedin.caddy"]


# ── scripts/stack ──────────────────────────────────────────────────────────────────────────────
def _stack(tmp_path, owner_modules: str, *argv):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\necho "ARGS=$*"\n')
    (fake / "docker").chmod(0o755)
    env_file = tmp_path / "instance.env"
    env_file.write_text(f"STACK_LAYOUT=hardened\nMODULES=suslik\nDATA_DIR={tmp_path}/data\nSTATE_DIR={tmp_path}/state\n"
                        f"OWNER_MODULES={owner_modules}\n")
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(env_file), "HOME": str(tmp_path)}
    return subprocess.run([os.path.join(ROOT, "scripts", "stack"), *argv], capture_output=True, text=True, env=env)


def test_the_stack_includes_the_modules_that_are_on_with_their_profiles(tmp_path):
    _install(tmp_path)
    p = _stack(tmp_path, "linkedin", "up", "-d")
    assert p.returncode == 0, p.stderr
    compose = tmp_path / "state" / "owner-modules" / "compose.json"
    assert f"-f {ROOT}/stack/compose.yml -f {compose} " in p.stdout and "--profile owner-linkedin" in p.stdout
    assert (tmp_path / "state" / "owner-modules" / "routes" / "linkedin.caddy").is_file()
    assert _stack(tmp_path, "linkedin", "profiles").stdout.split() == ["suslik", "embedder", "owner-linkedin"]
    stop = _stack(tmp_path, "linkedin", "stop")
    assert "--profile owner-linkedin" in stop.stdout and stop.stdout.rstrip().endswith(" stop")


def test_the_stack_leaves_a_refused_module_out_and_says_why(tmp_path):
    folder = _install(tmp_path)
    _edit(folder, lambda d: d["containers"][0].update(privileged=True))
    p = _stack(tmp_path, "linkedin", "up", "-d")
    assert p.returncode == 0
    assert "owner-modules: linkedin is refused: containers[0].privileged is refused" in p.stderr
    assert "compose.json" not in p.stdout and "owner-linkedin" not in p.stdout


def test_the_stack_without_owner_modules_runs_as_before(tmp_path):
    p = _stack(tmp_path, "", "up", "-d")
    assert p.returncode == 0 and p.stderr == ""
    assert p.stdout.strip() == (f"ARGS=compose --project-directory {ROOT} -f {ROOT}/stack/compose.yml "
                                f"--env-file {tmp_path}/instance.env --profile suslik --profile embedder up -d")
    assert not (tmp_path / "state" / "owner-modules").exists()


# ── jobs ───────────────────────────────────────────────────────────────────────────────────────
def test_a_modules_jobs_are_the_schedulers_and_run_through_this_script(tmp_path, monkeypatch):
    _install(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OWNER_MODULES", "linkedin")
    monkeypatch.setattr(manifest, "registry_state", lambda: (type("C", (), {"refused": []})(), frozenset()))
    running = manifest.running(set())
    mine = {n: j for n, j in running.items() if j.module == "owner:linkedin"}
    assert sorted(mine) == ["owner-linkedin-check", "owner-linkedin-login", "owner-linkedin-watch"]
    assert mine["owner-linkedin-login"].run == [["python3", "scripts/owner_modules.py", "job", "linkedin", "login"]]
    assert mine["owner-linkedin-watch"].every == 600 and mine["owner-linkedin-check"].every == 6 * 3600
    assert all(j.runner == "scheduler" and j.timeout == 600 for j in mine.values())
    monkeypatch.setenv("OWNER_MODULES", "")
    assert not [n for n in manifest.running(set()) if n.startswith("owner-")]


class Calls:
    def __init__(self, answers=None):
        self.argv, self.answers = [], answers or {}

    def __call__(self, argv, timeout=None):
        self.argv.append(argv)
        for key, answer in self.answers.items():
            if key in argv:
                return answer
        return 0, ""


def _module(tmp_path):
    return om.load(str(_install(tmp_path)), TAKEN)


def test_a_job_whose_condition_does_not_hold_does_nothing(tmp_path):
    m, calls = _module(tmp_path), Calls()
    assert om.run_job(m, "login", stack="stack", call=calls, notify=None, project="p") == 0
    assert calls.argv == []


def test_a_stopping_job_runs_in_its_own_container_and_starts_the_service_again(tmp_path):
    m = _module(tmp_path)
    (pathlib.Path(m.folder) / "state" / "login-wanted").touch()
    calls, said = Calls({"run": (1, "boom\nnotify: first\nnotify: LinkedIn works again.\n")}), []
    assert om.run_job(m, "login", stack="stack", call=calls, notify=said.append, project="p") == 1
    verbs = [a[1] if a[0] == "stack" else " ".join(a[:3]) for a in calls.argv]
    assert verbs == ["stop", "run", "docker rm -f", "start"]
    run = calls.argv[1]
    assert run[:7] == ["stack", "run", "--rm", "--no-deps", "-T", "--name", "p-linkedin-mcp-job-login"]
    assert f"{m.folder}/secrets:/run/li-secrets:ro" in run and f"{m.folder}/state:/module-state" in run
    assert run[-9:] == ["--entrypoint", "tini", "linkedin-mcp", "-e", "143", "--", "python",
                        "/opt/suslik-module/relogin.py", "login"]
    assert said == ["LinkedIn: LinkedIn works again."]


def test_a_job_that_times_out_still_starts_the_service(tmp_path):
    m = _module(tmp_path)
    (pathlib.Path(m.folder) / "state" / "login-wanted").touch()
    calls = Calls({"run": (124, "")})
    assert om.run_job(m, "login", stack="stack", call=calls, notify=lambda _: None, project="p") == 124
    assert calls.argv[-1] == ["stack", "start", "linkedin-mcp"]


def test_a_service_that_does_not_stop_is_not_run_against(tmp_path):
    m = _module(tmp_path)
    (pathlib.Path(m.folder) / "state" / "login-wanted").touch()
    calls = Calls({"stop": (1, "no")})
    assert om.run_job(m, "login", stack="stack", call=calls, notify=lambda _: None, project="p") == 1
    assert [a[1] for a in calls.argv if a[0] == "stack"] == ["stop"]


def test_a_logs_condition_reads_the_containers_logs_since_the_last_run(tmp_path):
    m = _module(tmp_path)
    calls = Calls({"logs": (0, "INFO ok\nERROR Session expired for user\n")})
    assert om.run_job(m, "watch", stack="stack", call=calls, notify=lambda _: None, project="p") == 0
    assert calls.argv[0] == ["stack", "logs", "--no-log-prefix", "--since", "660s", "linkedin-mcp"]
    assert calls.argv[1][1] == "run" and "--entrypoint" in calls.argv[1] and "stop" not in calls.argv[1]
    quiet = Calls({"logs": (0, "INFO ok\n")})
    om.run_job(m, "watch", stack="stack", call=quiet, notify=lambda _: None, project="p")
    assert [a[1] for a in quiet.argv] == ["logs"]


# ── never distributed ──────────────────────────────────────────────────────────────────────────
def test_no_owner_module_is_in_the_projects_images_or_its_release_lock(tmp_path):
    m, doc = _fragment(tmp_path)
    matrix = pins.build_matrix(ROOT)
    mine = {n for n, svc in doc["services"].items() if om.LABEL in (svc.get("labels") or {})}
    assert mine and not [i for i in matrix if i["context"].startswith(pins.NOT_OURS) or i["name"] in mine]
    assert set(doc["services"]) - mine == {om.PROXY, om.SCHEDULER}     # the stack's own, only joined to `modules`
    assert not pins.OWN.match(om.IMAGE.format("x"))            # never read as one of the stack's own images
    for name, svc in pins.compose_services(ROOT).items():       # the stack file names no owner module
        assert "suslik-owner" not in (svc.get("image") or "") and not name.startswith(om.PROFILE), name
    assert "suslik.owner-module" not in pathlib.Path(ROOT, "stack", "compose.yml").read_text()
    lock = "".join(f"{i['name']} ghcr.io/o/r/{i['name']}@sha256:{'0' * 64}\n" for i in matrix)
    images_lock.check(lock, ROOT)
    with pytest.raises(ValueError, match="not built here: linkedin-mcp"):
        images_lock.check(lock + f"linkedin-mcp ghcr.io/o/r/linkedin-mcp@sha256:{'0' * 64}\n", ROOT)


def test_no_workflow_and_no_release_step_names_an_owner_module():
    paths = sorted(pathlib.Path(ROOT, ".github", "workflows").glob("*.yml")) + [
        pathlib.Path(ROOT, "scripts", "release-assets.sh"), pathlib.Path(ROOT, "scripts", "images_lock.py")]
    for p in paths:
        text = p.read_text()
        for word in ("owner-modules", "suslik-owner", "OWNER_MODULES", "linkedin"):
            assert word not in text, (p.name, word)


def test_the_examples_dockerfile_is_pinned_like_every_other():
    rel = "docs/examples/owner-modules/linkedin/image/Dockerfile"
    assert rel in pins.dockerfiles(ROOT)
    refs = [r for r, _ in pins.dockerfile_images(ROOT, rel)]
    assert refs and all(pins.split(r)[1] and pins.split(r)[2] for r in refs)


# ── what the apps list (connectors_registry.Registry.owner_entries) ───────────────────────────────
def test_every_installed_module_is_listed_with_its_own_title_and_whether_it_is_on(tmp_path):
    _install(tmp_path)
    broken = tmp_path / "data" / "modules" / "broken"
    broken.mkdir()
    (broken / "module.json").write_text(json.dumps({"id": "broken", "title": "Broken one", "blurb": "Mine."}))
    (tmp_path / "data" / "modules" / "notes").mkdir()                 # no module.json: not a module
    get = {"DATA_DIR": str(tmp_path / "data")}.get
    rows = om.installed(lambda k, d="": get(k, d), lambda k: ["linkedin", "broken", "gone", "Bad!"], TAKEN)
    assert [r["id"] for r in rows] == ["broken", "linkedin", "gone"]
    broken_row, linkedin, gone = rows
    assert (linkedin["title"], linkedin["wanted"], linkedin["accepted"], linkedin["why"]) == ("LinkedIn", True, True, "")
    assert linkedin["containers"] == ["linkedin-mcp"] and linkedin["state"].endswith("/modules/linkedin/state")
    assert linkedin["jobs"] == [{"id": "check", "stop": False}, {"id": "watch", "stop": False}, {"id": "login", "stop": True}]
    assert (broken_row["title"], broken_row["blurb"], broken_row["accepted"]) == ("Broken one", "Mine.", False)
    assert broken_row["why"] and broken_row["containers"] == []
    assert (gone["wanted"], gone["accepted"], gone["why"]) == (True, False, "it is not in your modules folder")
    off = om.installed(lambda k, d="": get(k, d), lambda k: [], TAKEN)
    assert [(r["id"], r["wanted"], r["accepted"]) for r in off] == [("broken", False, False), ("linkedin", False, False)]
    assert off[1]["why"] == "" and off[1]["containers"] == ["linkedin-mcp"]       # checked while off too


def test_without_a_data_dir_only_the_ids_owner_modules_names_are_listed(tmp_path):
    rows = om.installed(lambda k, d="": d, lambda k: ["linkedin"], TAKEN)
    assert [(r["id"], r["accepted"]) for r in rows] == [("linkedin", False)]
    assert om.installed(lambda k, d="": d, lambda k: [], TAKEN) == []
