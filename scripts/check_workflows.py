#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fail when a GitHub workflow could run untrusted code on the owner's own machines.

Rules (needs PyYAML, locked in requirements-dev.txt; the self-hosted rules read the YAML by indentation,
the E2E rule parses it with yaml.safe_load and fails closed on a file that does not parse):
  - a workflow that uses `pull_request_target` (it runs with the repository's token for a fork's
    pull request) checks out no code and has no self-hosted job: the CLA check (cla.yml) only
    comments;
  - every job whose `runs-on` names `self-hosted` has a job-level `if:` that starts with one of
        github.repository_owner == '<the owner>' && github.event_name != 'pull_request'
            (pushes, schedules and manual runs only)
        github.repository_owner == '<the owner>' && (github.event_name != 'pull_request' ||
            github.event.pull_request.head.repo.full_name == github.repository)
            (also a pull request from a branch of this repository, never a fork's: a fork has
            another owner and another repository name)
    on one line, followed by nothing or by ` && ` and more conditions, none of them joined by an
    `||` outside parentheses (those only make it stricter). While the repository is private,
    every job runs on the owner's CI runners (label suslik-linux), so every job carries one.
  - a workflow that reads an `E2E_` secret (the real keys of the setup end-to-end run) or uses the
    `setup-e2e` environment (or a `${{ }}` one, or all secrets at once: `toJSON(secrets)`, a computed
    `secrets[...]` index, `secrets: inherit`) has no trigger but `schedule` and `workflow_dispatch`, and
    every job that reads an E2E secret names `environment: setup-e2e`. This protects the keys fully
    only because they are environment secrets of `setup-e2e` (not repository secrets) and that
    environment's deployment branches are limited to main.

Usage: check_workflows.py [DIR]   (default .github/workflows)
"""
import os
import re
import sys

import yaml

# `secrets.E2E_X` / `secrets['E2E_X']` anywhere in a string; the whole `secrets` context inside a
# `${{ }}` expression: `toJSON(secrets)`, and any index that is not a quoted literal
# (`secrets[matrix.name]`, `secrets[format('E2E_{0}', x)]`), since it can name any secret
E2E_SECRET = re.compile(r"\bsecrets\s*(?:\.\s*E2E_|\[\s*['\"]E2E_)", re.IGNORECASE)
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
WHOLE_SECRETS = re.compile(r"\bsecrets\b(?!\s*\.|\s*\[\s*'[^']*'\s*\]|\s*\[\s*\"[^\"]*\"\s*\])", re.IGNORECASE)
E2E_TRIGGERS = ("schedule", "workflow_dispatch")   # the only events that may reach E2E secrets
E2E_ENV = "setup-e2e"
OWNER = r"github\.repository_owner == '[A-Za-z0-9-]+'"
GUARDS = (re.compile(OWNER + r" && github\.event_name != 'pull_request'"),
          re.compile(OWNER + r" && \(github\.event_name != 'pull_request' \|\| "
                     r"github\.event\.pull_request\.head\.repo\.full_name == github\.repository\)"))


def guarded(cond):
    """True when the `if:` text starts with one of GUARDS and adds only `&&` terms after it."""
    cond = re.sub(r"^[>|][-+]?\s*", "", cond.strip())
    if len(cond) > 1 and cond[0] == cond[-1] and cond[0] in "'\"":
        cond = cond[1:-1]
    cond = re.sub(r"^\$\{\{\s*(.*?)\s*\}\}$", r"\1", cond)
    for g in GUARDS:
        m = g.match(cond)
        if not m:
            continue
        rest = cond[m.end():]
        if not rest:
            return True
        if not rest.startswith(" && "):
            continue
        # `GUARD && a || b` is `(GUARD && a) || b`: an `||` outside parentheses opens it up again.
        depth = 0
        for i, ch in enumerate(rest):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth < 0 or (depth == 0 and rest.startswith("||", i)):
                return False
        return depth == 0
    return False


def strip_comment(line):
    out, quote = [], None
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).rstrip()


def jobs(lines):
    """[(name, {key: value-text}, first line number)] of the top-level `jobs:` map."""
    found, inside, cur = [], False, None
    for no, raw in enumerate(lines, 1):
        line = strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            inside = line.startswith("jobs:")
            cur = None
            continue
        if not inside:
            continue
        if indent == 2 and line.strip().endswith(":"):
            cur = (line.strip()[:-1], {}, no)
            found.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"^ {4}([\w-]+):\s*(.*)$", line)
        if m:
            key, value = m.group(1), m.group(2)
            cur[1][key] = value
            cur[1]["_last"] = key
        elif indent > 4 and cur[1].get("_last") in ("runs-on", "if"):
            k = cur[1]["_last"]
            cur[1][k] = (cur[1][k] + " " + line.strip()).strip()
    return found


def strings(node):
    """Every string in a parsed YAML document: keys and values, at any depth."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            if k == "secrets":
                # `secrets: inherit` passes every secret to a called workflow; a mapping names each one (its
                # values, `${{ secrets.X }}`, are read below), so the key alone is not every secret.
                if not isinstance(v, dict):
                    yield "secrets"
            else:
                yield from strings(k)
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def reaches_e2e(node):
    for t in strings(node):
        if E2E_SECRET.search(t) or t == "secrets" or any(WHOLE_SECRETS.search(x) for x in EXPRESSION.findall(t)):
            return True
    return False


def environment_name(job):
    env = job.get("environment") if isinstance(job, dict) else None
    if isinstance(env, dict):
        env = env.get("name")
    return env if isinstance(env, str) else ""


def event_names(doc):
    on = doc.get(True, doc.get("on"))     # YAML 1.1 loads the key `on` as True
    if isinstance(on, str):
        return {on}
    if isinstance(on, (list, dict)):
        return {str(e) for e in on}
    return set()


def check_e2e_secrets(path, text):
    """The E2E rule reads the real YAML; a file that does not parse fails closed."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [f"{path}: cannot parse the workflow as YAML, so E2E secrets cannot be ruled out ({type(e).__name__})"]
    if not isinstance(doc, dict):
        return [f"{path}: the workflow is not a YAML mapping, so E2E secrets cannot be ruled out"]
    all_jobs = doc.get("jobs") if isinstance(doc.get("jobs"), dict) else {}
    named = any(environment_name(j).lower() == E2E_ENV or "${{" in environment_name(j) for j in all_jobs.values())
    if not (reaches_e2e(doc) or named):
        return []
    errors = []
    for event in sorted(event_names(doc) - set(E2E_TRIGGERS)):
        errors.append(f"{path}: reads E2E secrets (or uses the setup-e2e environment) and has a '{event}' trigger "
                      f"(only schedule and workflow_dispatch may reach them)")
    for name, job in all_jobs.items():
        if reaches_e2e(job) and environment_name(job).lower() != E2E_ENV:
            errors.append(f"{path}: job '{name}' reads E2E secrets without 'environment: setup-e2e'")
    return errors


def check(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    lines = text.splitlines()
    errors = []
    code = "\n".join(strip_comment(l) for l in lines)
    target = bool(re.search(r"\bpull_request_target\b", code))
    if target and re.search(r"\bactions/checkout@", code):
        errors.append(f"{path}: uses pull_request_target and checks out code")
    errors += check_e2e_secrets(path, text)
    for name, keys, no in jobs(lines):
        if "self-hosted" not in keys.get("runs-on", ""):
            continue
        cond = keys.get("if", "")
        if target:
            errors.append(f"{path}:{no}: self-hosted job '{name}' in a pull_request_target workflow")
        elif not guarded(cond):
            errors.append(f"{path}:{no}: self-hosted job '{name}' needs an `if:` starting with "
                          f"github.repository_owner == '<owner>' && github.event_name != 'pull_request' or "
                          f"github.repository_owner == '<owner>' && (github.event_name != 'pull_request' || "
                          f"github.event.pull_request.head.repo.full_name == github.repository)")
    return errors


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else ".github/workflows"
    errors = []
    for fn in sorted(os.listdir(root)):
        if fn.endswith((".yml", ".yaml")):
            errors += check(os.path.join(root, fn))
    for e in errors:
        print(e)
    if errors:
        return 1
    print("workflows: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
