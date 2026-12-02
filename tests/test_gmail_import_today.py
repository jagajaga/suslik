# SPDX-License-Identifier: AGPL-3.0-only
"""What the Gmail import is today: its one job, and text in its scripts that a later Gmail row must match. The scripts are read as text, not run, so these checks don't prove what a run does. Nothing is started."""
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import jobs  # noqa: E402
import sources  # noqa: E402

JOB = "gmail-incremental"


def script(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_it_is_the_gmail_modules_only_job_and_starts_without_a_random_delay():
    """Mutants: under calendar; a second job; a delay."""
    found = jobs.load()
    assert [name for name, job in found.items() if job.module == "gmail"] == [JOB]
    job = found[JOB]
    assert (job.run, job.cron, job.jitter, job.catch_up) == ([["./gmail-incremental.sh"]], ["30 13 * * *", "30 1,5,17,21 * * *"], 0, True)
    assert (job.runner, job.systemd, job.timeout, job.on_failure) == ("scheduler", JOB, None, "health")


@pytest.mark.parametrize("modules", [set(), {"gmail"}, {"calendar"}, {"gmail", "calendar"}])
def test_its_schedule_follows_its_own_module_alone(modules):
    assert (JOB in jobs.active(jobs.load(), modules)) is ("gmail" in modules)


def test_memorys_two_run_now_actions_name_the_whole_job():
    """Both actions name this job. A later row's text must allow for that."""
    gmail = sources.LEGACY_SPEC["gmail"]
    assert gmail["backup"]["job"] == gmail["memory"]["job"] == JOB


def test_both_pauses_are_checked_in_the_script():
    """Text only: the backup check comes before the mail copy, and the memory check after it. This doesn't show what each pause stops."""
    text = script("gmail-incremental.sh")
    assert text.count("source_on backup gmail") == text.count("source_on memory gmail") == 1
    assert text.index("source_on backup gmail") < text.index("gmail_backup.py --account") < text.index("source_on memory gmail")


def test_the_script_names_the_gmail_accounts_setting():
    """Text only: it doesn't show that no other account is read."""
    assert "instance_list GMAIL_ACCOUNTS" in script("gmail-incremental.sh")


def test_the_importer_has_its_from_me_search():
    """Text only: the search text has no date limit. This doesn't show what the search returns or keeps."""
    assert 'for q in (a.query, "from:me -in:spam -in:trash"):' in script("gmail-importer/gmail_backup.py")


def test_the_stack_script_names_both_google_modules():
    """Text only: it doesn't run scripts/stack or show which services start."""
    assert 'if [ "$module" = gmail ] || [ "$module" = calendar ]; then google=1; fi' in script("scripts/stack")
