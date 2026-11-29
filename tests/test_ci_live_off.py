# SPDX-License-Identifier: AGPL-3.0-only
"""A guard against the live sandbox steps coming back in CI while they are off (until they have their own
isolated Docker). It reads the workflows' values, their run steps and the Makefile, and some of the tracked
files those name by path. It is a guard, not proof, so every change to it needs a review."""
import ast
import hashlib
import os
import re
import subprocess

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Only a tree without git data or workflows may skip, and never in CI.
if os.environ.get("GITHUB_ACTIONS") != "true" and not all(
        os.path.exists(os.path.join(ROOT, p)) for p in (".git", ".github/workflows")):
    pytest.skip("an exported tree, not a checkout", allow_module_level=True)
COMPOSE, SOCKET, TEST = "stack/compose.yml", "docker.sock", ".github/workflows/test.yml"
CALL = re.compile(r"\bdocker(?:-|\s+)compose\b")
STEPS = "tests/fixtures/ci/live-sandbox-steps.txt"      # the steps as they were
STEPS_SHA256 = "32e28930f8eff8a22950c48755d30fae411719829a7a0405e0dfd9d47c2d520e"


class Strict(yaml.SafeLoader):
    """Refuses a key given twice: YAML would keep only the last one."""


def _mapping(loader, node):
    keys = [k.value for k, _ in node.value]
    assert len(keys) == len(set(keys)), f"duplicate key {node.start_mark}"
    return yaml.SafeLoader.construct_mapping(loader, node, deep=True)


Strict.add_constructor("tag:yaml.org,2002:map", _mapping)


def _strings(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    else:
        yield str(value)


def _derived(read, tests):
    """The services that mount the Docker socket, and the variable the live module's skip compares."""
    services = yaml.load(read(COMPOSE), Strict)["services"]
    holders = {n for n, s in services.items() if SOCKET in str(s.get("volumes"))}
    switches = set()
    for path in tests:
        for n in ast.parse(read(path)).body:
            if isinstance(n, ast.If) and "allow_module_level" in ast.unparse(n) and SOCKET in ast.unparse(n.test):
                switches |= {c.left.args[0].value for c in ast.walk(n.test) if isinstance(c, ast.Compare)
                             and isinstance(c.left, ast.Call) and ast.unparse(c.left.func) == "os.environ.get"}
    assert holders and switches, "nothing to look for"
    return holders | switches


def _named(text, files):
    """The tracked files a text names, also after a directory ("$PWD/scripts/x")."""
    found = set()
    for token in re.findall(r"[\w./-]+", text):
        parts = token.split("/")
        found |= {p for i in range(len(parts)) if "/" in (p := "/".join(parts[i:])) and p in files}
    return sorted(f for f in found if not f.startswith((".github/", "tests/test_")))


def problems(read, files):
    names = _derived(read, [f for f in files if re.fullmatch(r"tests/test_\w+\.py", f)])
    flows = [f for f in files if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f)]
    assert flows, "no workflow files"
    bad, texts = [], {"Makefile": read("Makefile")}

    def has(text):
        return sorted(n for n in names if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text))

    for f in flows:
        data = yaml.load(read(f), Strict)
        assert isinstance(data, dict) and isinstance(data.get("jobs"), dict) and data["jobs"], f"{f}: no jobs"
        bad += [(f, n) for n in has("\n".join(_strings(data)))]
        for job, spec in data["jobs"].items():
            assert isinstance(spec, dict), f"{f}:{job}"
            steps = spec.get("steps")
            assert bool(isinstance(steps, list) and steps) != bool(spec.get("uses")), f"{f}:{job}: steps or uses"
            for i, step in enumerate(steps or []):
                assert isinstance(step, dict) and isinstance(step.get("run"), str) != isinstance(step.get("uses"), str), \
                    f"{f}:{job}:{i}"
                if step.get("uses", "").startswith("./"):
                    bad.append((f, step["uses"]))
                if "run" in step:
                    texts[f"{f}:{job}:{i}"] = step["run"]
    for where, text in texts.items():
        text = text.replace("\\\n", " ")
        bad += [(where, n) for n in has(text)]
        if CALL.search(text) or COMPOSE in text:
            bad.append((where, "compose"))
        if SOCKET in text:
            bad.append((where, SOCKET))
        for f in _named(text, files):
            bad += [(f, n) for n in has(read(f))]
    return sorted(set(bad))


def _tree():
    out = subprocess.run(["git", "-C", ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         capture_output=True, text=True)
    assert out.returncode == 0, f"git cannot list the tree's files: {out.stderr}"
    return {f for f in out.stdout.split("\0") if f and os.path.isfile(os.path.join(ROOT, f))}


def _read(changed):
    def read(path):
        if path in changed:
            return changed[path]
        with open(os.path.join(ROOT, path), encoding="utf-8", errors="replace") as f:
            return f.read()
    return read


def _check(changed=None):
    changed = changed or {}
    return problems(_read(changed), _tree() | set(changed))


def _old_steps():
    with open(os.path.join(ROOT, STEPS), "rb") as f:
        raw = f.read()
    assert hashlib.sha256(raw).hexdigest() == STEPS_SHA256, "the stored steps are not the ones that were removed"
    return raw.decode()


def _step(run, extra=""):
    """test.yml with one more step at the end of the compose job."""
    text = _read({})(TEST)
    head, rest = text.split("        run: make compose\n", 1)
    lines = "".join(f"          {line}\n" for line in run.split("\n"))
    return head + "        run: make compose\n      - name: added\n" + extra + "        run: |\n" + lines + rest


def _holder():
    services = yaml.load(_read({})(COMPOSE), Strict)["services"]
    return sorted(n for n, s in services.items() if SOCKET in str(s.get("volumes")))[0]


def _switch():
    names = _derived(_read({}), sorted(f for f in _tree() if re.fullmatch(r"tests/test_\w+\.py", f)))
    return sorted(names - {_holder()})[0]


def test_the_live_steps_are_not_in_ci():
    assert _check() == []


def test_the_old_steps_as_they_were_are_refused():
    text = _read({})(TEST)
    head, rest = text.split("        run: make compose\n", 1)
    found = _check({TEST: head + "        run: make compose\n" + _old_steps() + rest})
    assert {n for _, n in found} >= {_holder(), _switch(), "compose"}


def _mutants():
    make = _read({})("Makefile")
    holder, switch = _holder(), _switch()
    up = "docker compose -f x.yml up -d"
    new = "scripts/new-live"
    yield "direct", ("", "compose"), {TEST: _step(up)}
    yield "over lines", ("", "compose"), {TEST: _step("docker \\\n  compose -f x.yml up -d")}
    yield "bash -c", ("", "compose"), {TEST: _step(f"bash -c '{up}'")}
    yield "compose file", ("", "compose"), {TEST: _step("program -f stack/compose.yml")}
    yield "make target", ("Makefile", "compose"), {"Makefile": make + f"\nlive:\n\t{up}\n"}
    yield "make target and script", (new, holder), {"Makefile": make + f"\nlive:\n\t{new}\n", new: f"#!/bin/sh\nexec start {holder}\n"}
    yield "script", (new, holder), {TEST: _step(new), new: f"#!/bin/sh\nexec start {holder}\n"}
    yield "script after a directory", (new, holder), {TEST: _step(f'"$PWD/{new}"'), new: f"#!/bin/sh\nexec start {holder}\n"}
    yield "python script", (f"{new}.py", holder), {TEST: _step(f"python3 {new}.py"), f"{new}.py": f'start("{holder}")\n'}
    yield "step variable", (TEST, switch), {TEST: _step("run it", f"        env:\n          {switch}: '1'\n")}
    yield "job environment file", ("", switch), {TEST: _step(f'echo "{switch}=1" >> "$GITHUB_ENV"')}
    yield "workflow variable", (TEST, switch), {TEST: _read({})(TEST).replace("\nenv:\n", f"\nenv:\n  {switch}: '1'\n", 1)}
    yield "socket", ("", SOCKET), {TEST: _step("docker run -v /var/run/docker.sock:/s alpine:3 true")}
    yield "local action", (TEST, "./.github/actions/live"), {TEST: _read({})(TEST).replace(
        "      - name: make compose\n", "      - uses: ./.github/actions/live\n      - name: make compose\n", 1)}
    yield "a .yaml workflow", (".github/workflows/live.yaml", holder), {
        ".github/workflows/live.yaml":
        f"on: push\njobs:\n  live:\n    runs-on: x\n    steps:\n      - run: start {holder}\n"}
    yield "make target naming the service", ("Makefile", holder), {"Makefile": make + f"\nlive:\n\tstart {holder}\n"}


def _added(text):
    """Where the added step is, as problems() names it."""
    return next(f"{TEST}:{job}:{i}" for job, spec in yaml.load(text, Strict)["jobs"].items()
                for i, step in enumerate(spec.get("steps") or []) if step.get("name") == "added")


@pytest.mark.parametrize("expected,change", [pytest.param(e, c, id=n) for n, e, c in _mutants()])
def test_a_way_to_bring_them_back_is_refused(expected, change):
    read = _read({})
    assert all(not os.path.exists(os.path.join(ROOT, p)) or read(p) != text for p, text in change.items()), "no change"
    place, word = expected
    assert (place or _added(change[TEST]), word) in _check(change)


@pytest.mark.parametrize("why,text", [
    pytest.param("while parsing a flow node", "jobs: [", id="not yaml"),
    pytest.param("broken.yml: no jobs", "", id="empty"),
    pytest.param("broken.yml: no jobs", "jobs: {}\n", id="no jobs"),
    pytest.param("duplicate key", "jobs:\n  a:\n    runs-on: x\n    steps: [{run: a}]\n  a:\n    runs-on: x\n    steps: [{run: b}]\n", id="duplicate key"),
    pytest.param("broken.yml:a: steps or uses", "jobs:\n  a:\n    runs-on: x\n", id="no steps"),
    pytest.param("broken.yml:a: steps or uses", "jobs:\n  a:\n    runs-on: x\n    steps: []\n", id="empty steps"),
    pytest.param("broken.yml:a:0", "jobs:\n  a:\n    runs-on: x\n    steps: [{name: a}]\n", id="a step that does nothing"),
    pytest.param("broken.yml:a:0", "jobs:\n  a:\n    runs-on: x\n    steps: [{run: a, uses: b}]\n", id="a step with both"),
])
def test_a_workflow_that_cannot_be_read_fails(why, text):
    with pytest.raises((AssertionError, yaml.YAMLError), match=re.escape(why)):
        _check({".github/workflows/broken.yml": text})


def test_it_fails_when_there_is_nothing_to_look_for():
    with pytest.raises(AssertionError, match="nothing to look for"):
        _check({COMPOSE: "services:\n  a: {volumes: []}\n"})


def test_it_fails_when_git_cannot_list_the_files(tmp_path, monkeypatch):
    fake = tmp_path / "git"
    fake.write_text("#!/bin/sh\necho no list >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(AssertionError, match="git cannot list the tree's files: no list"):
        _tree()
