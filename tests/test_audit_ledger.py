# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/audit/ledger.py: the report check and the clean-run count."""
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER = os.path.join(ROOT, "scripts", "audit", "ledger.py")
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
IDS = [f"C{i}" for i in range(1, 14)]


def report(run=1, auditor=None, digest=DIGEST, findings=0, verdict=None, omit=(), unticked=(), extra_sections=0):
    verdict = verdict or ("clean" if findings == 0 else "findings")
    lines = [
        "---",
        f"run: {run}",
        f"auditor: {auditor or f'session-{run}'}",
        "started: 2026-12-01T09:00Z",
        "finished: 2026-12-01T13:10Z",
        f"freeze_digest: {digest}",
        f"verdict: {verdict}            # or: findings",
        f"findings: {findings}",
        "---",
        "## Checklist",
    ]
    for i in IDS:
        if i in omit:
            continue
        lines.append(f"- [{' ' if i in unticked else 'x'}] {i} counted 3 refs, gitleaks 0")
    lines.append("## Findings")
    for n in range(1, extra_sections + 1):
        lines += [f"### F{n}", "- checklist: C7", "- kind: other", "- evidence: a description"]
    return "\n".join(lines) + "\n"


def run(*args):
    return subprocess.run([sys.executable, LEDGER, *map(str, args)], capture_output=True, text=True)


def check(tmp_path, text):
    p = tmp_path / "report.md"
    p.write_text(text)
    return run("check", p)


def put(tmp_path, n, text):
    d = tmp_path / "runs" / f"{n:02d}"
    d.mkdir(parents=True)
    (d / "report.md").write_text(text)


def status(tmp_path, digest=DIGEST):
    return run("status", tmp_path, "--digest", digest)


def test_a_clean_report_passes_check(tmp_path):
    assert check(tmp_path, report()).returncode == 0


def test_a_report_with_findings_passes_check_when_consistent(tmp_path):
    assert check(tmp_path, report(findings=2, extra_sections=2)).returncode == 0


def test_a_report_missing_c9_fails_check(tmp_path):
    r = check(tmp_path, report(omit={"C9"}))
    assert r.returncode != 0 and "C9" in r.stderr


def test_an_unticked_item_fails_check(tmp_path):
    r = check(tmp_path, report(unticked={"C4"}))
    assert r.returncode != 0 and "C4" in r.stderr


def test_an_item_without_a_note_fails_check(tmp_path):
    text = report().replace("- [x] C5 counted 3 refs, gitleaks 0", "- [x] C5")
    r = check(tmp_path, text)
    assert r.returncode != 0 and "C5" in r.stderr


def test_clean_with_a_finding_section_fails_check(tmp_path):
    assert check(tmp_path, report(extra_sections=1)).returncode != 0


def test_findings_count_must_match_sections(tmp_path):
    assert check(tmp_path, report(findings=2, extra_sections=1)).returncode != 0


def test_verdict_findings_with_zero_findings_fails_check(tmp_path):
    assert check(tmp_path, report(verdict="findings")).returncode != 0


def test_missing_front_matter_key_fails_check(tmp_path):
    text = report().replace(f"freeze_digest: {DIGEST}\n", "")
    r = check(tmp_path, text)
    assert r.returncode != 0 and "freeze_digest" in r.stderr


def test_five_clean_on_the_digest_counts_five(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    r = status(tmp_path)
    assert r.returncode == 0 and f"clean-run count 5/5 on {DIGEST}" in r.stdout


def test_four_clean_is_not_enough(tmp_path):
    for n in range(1, 5):
        put(tmp_path, n, report(run=n))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 4/5" in r.stdout


def test_one_finding_resets_the_count(tmp_path):
    for n in range(1, 5):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 5, report(run=5, findings=1, extra_sections=1))
    for n in (6, 7):
        put(tmp_path, n, report(run=n))
    r = status(tmp_path)
    assert r.returncode != 0 and f"clean-run count 2/5 on {DIGEST}" in r.stdout


def test_a_clean_run_on_an_old_digest_does_not_count(tmp_path):
    for n in range(1, 5):
        put(tmp_path, n, report(run=n, digest=OTHER))
    for n in (5, 6):
        put(tmp_path, n, report(run=n))
    assert "clean-run count 2/5" in status(tmp_path).stdout


def test_a_run_on_another_digest_after_resets_the_count(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 6, report(run=6, digest=OTHER))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 0/5" in r.stdout


def test_runs_are_ordered_by_the_run_number_not_the_directory_name(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    # directory 06 holds run 0: it sorts last by name but first by run, so the count stays 5
    put(tmp_path, 6, report(run=0, findings=1, extra_sections=1))
    assert "clean-run count 5/5" in status(tmp_path).stdout


def test_a_clean_verdict_with_a_malformed_report_does_not_count(tmp_path):
    for n in range(1, 5):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 5, report(run=5, omit={"C9"}))
    assert "clean-run count 0/5" in status(tmp_path).stdout


def test_no_runs_is_zero(tmp_path):
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 0/5" in r.stdout


def test_duplicate_run_numbers_force_zero(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 6, report(run=5))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 0/5" in r.stdout and "twice" in r.stderr


def test_a_findings_report_with_a_bad_run_forces_zero(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 6, report(run=6, findings=1, extra_sections=1).replace("run: 6", "run: six"))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 0/5" in r.stdout and "run" in r.stderr


def test_a_report_without_run_forces_zero(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 6, report(run=6).replace("run: 6\n", ""))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 0/5" in r.stdout


def test_a_reused_auditor_does_not_count_twice(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n, auditor="same-person"))
    r = status(tmp_path)
    assert r.returncode != 0 and "clean-run count 1/5" in r.stdout


def test_a_reused_auditor_restarts_the_streak_after_their_earlier_run(tmp_path):
    for n, who in enumerate(["a", "b", "c", "d", "a"], 1):
        put(tmp_path, n, report(run=n, auditor=who))
    assert "clean-run count 4/5" in status(tmp_path).stdout  # b, c, d, a


# A finding heading with a title is still a finding; a clean report with anything under
# ## Findings is not clean.
def test_a_titled_finding_in_a_clean_report_fails_check(tmp_path):
    text = report().replace("## Findings\n", "## Findings\n### F1: token in a CI log\n- evidence: x\n")
    r = check(tmp_path, text)
    assert r.returncode != 0
    assert "1 '### F' sections" in r.stderr


def test_finding_headings_in_every_spelling_are_counted(tmp_path):
    for heading in ("### F1: token in a CI log", "###F1", "### F1 - title", "### F12"):
        text = report(findings=1).replace("## Findings\n", f"## Findings\n{heading}\n- evidence: x\n")
        assert check(tmp_path, text).returncode == 0, heading


def test_a_clean_report_with_prose_under_findings_fails_check(tmp_path):
    text = report().replace("## Findings\n", "## Findings\nA token was in the CI log of run 12.\n")
    r = check(tmp_path, text)
    assert r.returncode != 0 and "nothing under ## Findings" in r.stderr


def test_a_clean_report_with_a_later_section_passes_check(tmp_path):
    assert check(tmp_path, report() + "## Notes\nread everything twice\n").returncode == 0


def test_non_ascii_digits_are_not_numbers(tmp_path):
    for value in ("\u00b2", "\u0663", "1\u00b2"):
        r = check(tmp_path, report().replace("findings: 0", f"findings: {value}"))
        assert r.returncode != 0 and "Traceback" not in r.stderr, value
        assert "findings is not a number" in r.stderr
        r = check(tmp_path, report().replace("run: 1", f"run: {value}"))
        assert r.returncode != 0 and "Traceback" not in r.stderr and "run is not a number" in r.stderr, value


def test_a_non_ascii_run_number_forces_zero_without_a_crash(tmp_path):
    for n in range(1, 6):
        put(tmp_path, n, report(run=n))
    put(tmp_path, 6, report(run="\u00b2"))
    r = status(tmp_path)
    assert r.returncode != 0 and "Traceback" not in r.stderr and "clean-run count 0/5" in r.stdout


def test_one_auditor_spelled_two_ways_counts_once(tmp_path):
    for n, who in enumerate(["Alice", "b", "c", "d", "  alice "], 1):
        put(tmp_path, n, report(run=n, auditor=who))
    assert "clean-run count 4/5" in status(tmp_path).stdout
    for n, who in enumerate(["Ada  Example", "b", "c", "d", "ada example"], 1):
        (tmp_path / "runs" / f"{n:02d}" / "report.md").write_text(report(run=n, auditor=who))
    assert "clean-run count 4/5" in status(tmp_path).stdout


# The checklist lives in the maintainers' private repository: PRIVATE_NOTES names its checkout, else a checkout
# beside this one. Without it (CI, a stranger's clone) the template tests skip.
CHECKLIST = os.path.join(os.environ.get("PRIVATE_NOTES") or os.path.join(os.path.dirname(ROOT), "private-notes"),
                         "docs", "PUBLISH_CHECKLIST.md")


def _templates():
    if not os.path.exists(CHECKLIST):
        pytest.skip("the publish checklist (the maintainers' private repository) is not checked out")
    with open(CHECKLIST, encoding="utf-8") as f:
        section = f.read().split("## 3. Report format", 1)[1].split("\n## 4.", 1)[0]
    return re.findall(r"```markdown\n(.*?)```", section, re.S)


def _filled(template, findings_body=""):
    """The template as an auditor fills it: real values for the placeholders, every item."""
    text = template.replace("sha256:<hex>", DIGEST).replace("<fresh session id or person, never reused across runs>", "session-x")
    items = "\n".join(f"- [x] {i} counted 3 refs" for i in IDS)
    text = re.sub(r"- \[x\] C1 .*?\(C3–C13, one line each with counts\)", items, text, flags=re.S)
    return text + findings_body


def test_the_clean_report_template_passes_check(tmp_path):
    clean = _templates()[0]
    assert "verdict: clean" in clean and clean.rstrip().endswith("## Findings")
    assert check(tmp_path, _filled(clean)).returncode == 0


def test_the_findings_template_passes_check_in_a_findings_report(tmp_path):
    clean, findings = _templates()[:2]
    body = findings.split("## Findings\n", 1)[1].replace("### F2\n…\n", "### F2\n- checklist: C3\n")
    text = _filled(clean, body).replace("verdict: clean", "verdict: findings").replace("findings: 0", "findings: 2")
    r = check(tmp_path, text)
    assert r.returncode == 0, r.stderr


def test_none_under_findings_in_a_clean_report_fails_and_says_to_leave_it_empty(tmp_path):
    r = check(tmp_path, report().replace("## Findings", "## Findings\nNone."))
    assert r.returncode != 0
    assert "leave it empty" in r.stderr and "## Notes" in r.stderr
    # the place the message sends remarks to is accepted
    assert check(tmp_path, report() + "## Notes\nNone.\n").returncode == 0
