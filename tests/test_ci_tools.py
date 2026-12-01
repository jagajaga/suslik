# SPDX-License-Identifier: AGPL-3.0-only
"""The two small programs the workflows run: the scan gate of images.yml and the changelog of
release.yml (scripts/ci-scan-gate.py, scripts/changelog.py)."""
import importlib.util
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load("ci_scan_gate", "scripts/ci-scan-gate.py")
changelog = _load("changelog", "scripts/changelog.py")

BASE, OURS = "sha256:" + "b" * 64, "sha256:" + "0" * 64


def _vuln(vid, severity, layer, fixed="1.2.4"):
    return {"VulnerabilityID": vid, "PkgName": "libthing", "InstalledVersion": "1.2.3", "FixedVersion": fixed,
            "Severity": severity, "Layer": {"DiffID": layer} if layer else {}}


def _report(*vulns):
    return {"Results": [{"Target": "image (debian 12)", "Vulnerabilities": list(vulns)}, {"Target": "empty"}]}


def test_a_critical_fixable_finding_in_our_layers_fails_and_the_base_image_s_only_reports():
    ours = gate.findings(_report(_vuln("CVE-1", "CRITICAL", OURS)), {BASE})
    assert [i["id"] for i in gate.blocking(ours)] == ["CVE-1"]
    base = gate.findings(_report(_vuln("CVE-2", "CRITICAL", BASE), _vuln("CVE-3", "HIGH", BASE)), {BASE})
    assert gate.blocking(base) == [] and gate.counts(base)["CRITICAL"] == 1
    text = gate.markdown("graph-tools", "python:3.12@sha256:abc", base)
    assert "CVE-2" in text and "reported, not failing" in text and "Fails the build" not in text
    assert "Fails the build" in gate.markdown("graph-tools", "python:3.12", ours)


def test_what_does_not_fail_the_gate():
    assert gate.blocking(gate.findings(_report(_vuln("CVE-4", "HIGH", OURS)), {BASE})) == []           # not critical
    assert gate.blocking(gate.findings(_report(_vuln("CVE-5", "CRITICAL", OURS, fixed="")), {BASE})) == []   # no fix to take
    assert gate.findings({"Results": None}, {BASE}) == [] and gate.findings({}, set()) == []


def test_a_finding_without_a_layer_counts_as_ours():
    assert len(gate.blocking(gate.findings(_report(_vuln("CVE-6", "CRITICAL", "")), {BASE}))) == 1


def test_the_gate_s_exit_status(tmp_path):
    layers = tmp_path / "layers.json"
    layers.write_text(json.dumps([BASE]), encoding="utf-8")
    summary = tmp_path / "summary.md"

    def run(report):
        path = tmp_path / "report.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "ci-scan-gate.py"), str(path), str(layers),
                               "--name", "x", "--summary", str(summary)], capture_output=True, text=True).returncode

    assert run(_report(_vuln("CVE-7", "CRITICAL", BASE))) == 0
    assert run(_report(_vuln("CVE-8", "CRITICAL", OURS))) == 1
    assert "CVE-8" in summary.read_text(encoding="utf-8")


def test_commit_subjects_become_grouped_release_notes():
    notes = changelog.render("v1.1.0", "v1.0.0", [
        "feat(stack): add a module", "fix(install): stop on a full disk", "fix: typo in the answer file",
        "perf(tests): run in parallel", "docs(install): explain tunnels", "chore(neo4j): 5.26.0 -> 5.26.4",
        "ci: cache layers", "feat(api)!: drop the old endpoint", 'Revert "feat(stack): add a module"',
        "Merge whatever"], "someone/bot")
    order = [line[4:] for line in notes.splitlines() if line.startswith("### ")]
    assert order == ["Breaking", "New", "Fixed", "Faster", "Documentation", "Internal", "Reverted", "Other", "Install"]
    assert "- **stack:** add a module" in notes and "- typo in the answer file" in notes
    assert "- **api:** drop the old endpoint" in notes and "- feat(stack): add a module" in notes   # the revert keeps its subject
    assert "https://github.com/someone/bot/blob/v1.1.0/docs/INSTALL.md" in notes
    assert "https://github.com/someone/bot/compare/v1.0.0...v1.1.0" in notes


def test_a_first_release_and_an_empty_one():
    first = changelog.render("v0.1.0", "", ["chore: add project skeleton"], "someone/bot")
    assert "- add project skeleton" in first and "/compare/" not in first and "docs/INSTALL.md" in first
    assert "No changes since the previous release." in changelog.render("v0.1.1", "v0.1.0", [], "")


def test_the_changelog_reads_tags_from_git(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path,
                       check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    for subject, tag in (("chore: add project skeleton", "v0.1.0"), ("feat(a): one", None), ("fix(b): two", "v0.2.0")):
        git("commit", "-q", "--allow-empty", "-m", subject)
        if tag:
            git("tag", tag)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "changelog.py"), "v0.2.0", "--repo", "o/r"],
                         cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert "- **a:** one" in out and "- **b:** two" in out and "skeleton" not in out and "compare/v0.1.0...v0.2.0" in out
    first = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "changelog.py"), "v0.1.0"],
                           cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert "- add project skeleton" in first and "one" not in first


def test_the_change_log_people_read_keeps_what_they_notice_in_plain_words():
    commits = [
        ("feat(google-actions): delete one gmail draft the owner asks for (#97)", "Long developer text."),
        ("fix(notes): resolve escaped wiki-links in tables (#93)", ""),
        ("perf(find): answer a search in half the time", ""),
        ("fix(security): refuse a forged pairing code", ""),
        ("chore(deps): bump caddy for CVE-2026-1234", ""),
        ("chore(deps): bump the python group", ""),
        ("feat(site): lead with one start button", "", ["site/index.html", "tests/test_site.py"]),   # only the landing site
        ("fix(api): answer telegram and whatsapp chats", "", ["suslik/src/a.js", "suslik/test/a.test.js"]),
        ("ci: cache layers", ""), ("test(e2e): more", ""), ("docs(install): explain", ""),
        ("feat(stack): add the definition engine", "What changes\n\nChangelog: Connect your own services from the app\n"),
        ("fix(ui): a thing", "Changelog: none"),
        ("refactor(api): split a module", "Changelog-Security: Sign-in links expire after ten minutes"),
        ("feat(chat): template left blank", "**For the change log**\n\nChangelog: \n\nmore"),
        ('Revert "feat(chat): something"', ""), ("Merge whatever", ""),
        ("feat(google-actions): delete one gmail draft the owner asks for (#98)", ""),
    ]
    assert changelog.user_changes(commits) == {
        "new": ["Delete one Gmail draft the owner asks for", "Connect your own services from the app", "Template left blank"],
        "fixed": ["Resolve escaped wiki-links in tables", "Answer a search in half the time",
                  "Answer Telegram and WhatsApp chats"],      # names as the project's documents write them
        "security": ["Refuse a forged pairing code", "Bump Caddy for CVE-2026-1234", "Sign-in links expire after ten minutes"],
    }
    text = changelog.render_user(changelog.user_changes(commits))
    assert text.index("**New**") < text.index("**Fixed**") < text.index("**Security**")
    assert "#97" not in text and "google-actions" not in text and "Long developer" not in text
    assert "maintenance" in changelog.render_user(changelog.user_changes([("ci: x", "")]))


def test_a_change_log_line_from_the_lines_file_wins_and_none_leaves_the_pr_out(tmp_path):
    lines = changelog.parse_lines("# comment\n#12 You can pin a chat.\n#13 none\n\n#x not a number\n#14   Setup asks less.\n")
    assert lines == {"12": "You can pin a chat.", "13": "none", "14": "Setup asks less."}
    commits = [("feat(chat): pin chats for the owner (#12)", "Changelog: Pin chats"),   # the file wins over the commit
               ("fix(api): a thing he sees (#13)", ""),                                 # none: left out
               ("docs(setup): explain the key (#14)", ""),                              # a docs PR with a line: New
               ("chore(deps): bump caddy (#15)", "Changelog: Faster start"),            # any other type with a line: Fixed
               ("feat(x): untouched (#16)", "")]                                       # no line anywhere: the title
    assert changelog.user_changes(commits, lines) == {
        "new": ["You can pin a chat", "Setup asks less", "Untouched"], "fixed": ["Faster start"], "security": []}
    assert changelog.user_changes(commits)["new"] == ["Pin chats", "Untouched"]


def test_the_pull_request_check_warns_without_a_change_log_line_and_never_fails(tmp_path):
    script = os.path.join(ROOT, "scripts", "changelog.py")
    for body, warns in (("What changes\n\nChangelog: You can pin a chat.\n", False), ("Changelog: none", False),
                        ("Changelog-Security: Links expire sooner", False), ("**For the change log**\n\nChangelog: \n", True),
                        ("no line at all", True), (None, True)):
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"title": "feat(x): y", "body": body}}))
        r = subprocess.run([sys.executable, script, "--check-pr", str(event)], capture_output=True, text=True)
        assert r.returncode == 0, body
        assert ("::warning title=Changelog line::" in r.stdout) is warns, body


def test_the_backfilled_change_log_lines_are_plain_and_one_per_pull_request():
    with open(os.path.join(ROOT, changelog.LINES_FILE), encoding="utf-8") as f:
        text = f.read()
    entries = [l for l in text.splitlines() if l.startswith("#") and l[1:2].isdigit()]
    lines = changelog.parse_lines(text)
    assert len(lines) == len(entries) > 0                       # every entry parses, no PR twice
    for number, line in lines.items():
        assert line == "none" or (line.lstrip('"')[0].isupper() and not re.search(r"\b(he|his|him|the owner)\b", line, re.I)), number


def test_release_notes_read_the_lines_file_of_the_tag(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path,
                       check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "chore: skeleton")
    git("tag", "v0.1.0")
    git("commit", "-q", "--allow-empty", "-m", "feat(a): show one thing to him (#7)")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "changelog-lines.txt").write_text("#7 You can see one thing.\n")
    git("add", "docs")
    git("commit", "-q", "-m", "docs: backfill the change-log lines")
    git("tag", "v0.2.0")
    script = os.path.join(ROOT, "scripts", "changelog.py")
    out = subprocess.run([sys.executable, script, "v0.2.0", "--user"], cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert "- You can see one thing\n" in out and "to him" not in out


def test_release_notes_start_with_the_change_log_people_read(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path,
                       check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    for subject, tag in (("chore: skeleton", "v0.1.0"), ("feat(a): show one thing (#1)", None), ("ci: two", "v0.2.0")):
        git("commit", "-q", "--allow-empty", "-m", subject)
        if tag:
            git("tag", tag)
    script = os.path.join(ROOT, "scripts", "changelog.py")
    out = subprocess.run([sys.executable, script, "v0.2.0"], cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert out.startswith("## What's new\n\n**New**\n\n- Show one thing\n")
    assert out.index("## All changes") < out.index("- **a:** show one thing (#1)") and "two" in out
    user = subprocess.run([sys.executable, script, "v0.2.0", "--user"], cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert "All changes" not in user and "Show one thing" in user
