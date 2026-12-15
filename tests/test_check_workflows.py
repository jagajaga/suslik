#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Mutants for scripts/check_workflows.py: each unsafe change to the workflows must fail it.
The self-hosted cases add a job to a copy of the real workflows (whose jobs run on the owner's CI runners)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_workflows import cla_switched_on

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
CHECK = os.path.join(ROOT, "scripts", "check_workflows.py")
GUARD = "github.repository_owner == 'example-owner' && github.event_name != 'pull_request'"
OWN_PR = ("github.repository_owner == 'example-owner' && (github.event_name != 'pull_request' || "
          "github.event.pull_request.head.repo.full_name == github.repository)")
REAL = OWN_PR.replace("example-owner", "jagajaga")


def job(cond=None):
    lines = ["  deploy:\n", "    runs-on: [self-hosted, linux]\n"]
    if cond:
        lines.append(f"    if: {cond}\n")
    return "".join(lines + ["    steps:\n", "      - run: echo hi\n"])


class Mutants(unittest.TestCase):
    def run_on(self, edit=None, name="test.yml"):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for f in os.listdir(WORKFLOWS):
            shutil.copy(os.path.join(WORKFLOWS, f), d)
        if edit:
            p = os.path.join(d, name)
            with open(p, encoding="utf-8") as f:
                s = f.read()
            t = edit(s)
            self.assertNotEqual(s, t, "the mutant changed nothing")
            with open(p, "w", encoding="utf-8") as f:
                f.write(t)
        return subprocess.run([sys.executable, CHECK, d], capture_output=True, text=True)

    def test_the_real_workflows_pass(self):
        self.assertEqual(self.run_on().returncode, 0)

    def test_a_guarded_self_hosted_job_passes(self):
        self.assertEqual(self.run_on(lambda s: s + job(GUARD)).returncode, 0)

    def test_pull_request_target_with_a_checkout_fails(self):
        self.assertEqual(self.run_on(lambda s: s.replace("on:\n", "on:\n  pull_request_target:\n", 1)).returncode, 1)
        checkout = "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        # cla.yml as switching the check on makes it (its trigger restored), with a checkout added
        self.assertEqual(self.run_on(lambda s: cla_switched_on(s).replace("    steps:\n", "    steps:\n" + checkout, 1),
                                     name="cla.yml").returncode, 1)

    def test_a_self_hosted_job_in_a_pull_request_target_workflow_fails(self):
        self.assertEqual(self.run_on(lambda s: cla_switched_on(s) + job(GUARD), name="cla.yml").returncode, 1)

    def test_the_switched_on_cla_check_passes(self):
        self.assertEqual(self.run_on(cla_switched_on, name="cla.yml").returncode, 0)

    def test_a_self_hosted_job_without_the_guard_fails(self):
        self.assertEqual(self.run_on(lambda s: s + job()).returncode, 1)

    def test_a_weaker_guard_fails(self):
        self.assertEqual(self.run_on(lambda s: s + job("github.repository_owner == 'example-owner'")).returncode, 1)
        self.assertEqual(self.run_on(lambda s: s + job("github.event_name != 'pull_request'")).returncode, 1)

    def test_a_job_for_this_repositorys_pull_requests_passes(self):
        self.assertEqual(self.run_on(lambda s: s + job(OWN_PR)).returncode, 0)
        self.assertEqual(self.run_on(lambda s: s + job(OWN_PR + " && always()")).returncode, 0)
        self.assertEqual(self.run_on(lambda s: s + job(OWN_PR + " && (a == 'x' || b == 'y')")).returncode, 0)

    def test_a_guard_opened_up_by_an_or_fails(self):
        for cond in (OWN_PR + " || true", OWN_PR + " && always() || true", GUARD + " && a == 'x' || true",
                     "always() && " + OWN_PR, "true || " + OWN_PR):
            self.assertEqual(self.run_on(lambda s, c=cond: s + job(c)).returncode, 1, cond)

    def test_a_pull_request_guard_without_the_fork_check_fails(self):
        weaker = OWN_PR.replace("github.event.pull_request.head.repo.full_name == github.repository",
                                "github.event.pull_request.head.repo.full_name != ''")
        self.assertEqual(self.run_on(lambda s: s + job(weaker)).returncode, 1)

    def test_every_job_of_the_real_workflows_is_guarded(self):
        # Each self-hosted job's guard, dropped one at a time, fails the check (a mutant per job).
        for name in sorted(os.listdir(WORKFLOWS)):
            with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
                n = f.read().count(REAL)
            for i in range(n):
                def drop(s, i=i):
                    parts = s.split(REAL)
                    return REAL.join(parts[:i + 1]) + "true" + REAL.join(parts[i + 1:])
                self.assertEqual(self.run_on(drop, name=name).returncode, 1, f"{name} guard {i}")

    # The E2E secrets hold real keys: only a schedule or a dispatch may reach them, through the environment.
    def test_e2e_secrets_with_a_pull_request_trigger_fail(self):
        for name in ("setup-e2e.yml", "setup-e2e-sweep.yml"):
            r = self.run_on(lambda s: s.replace("  workflow_dispatch:", "  pull_request:\n  workflow_dispatch:", 1), name=name)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("E2E secrets", r.stdout)

    def test_e2e_secrets_with_pull_request_target_fail(self):
        r = self.run_on(lambda s: s.replace("  workflow_dispatch:", "  pull_request_target:\n  workflow_dispatch:", 1),
                        name="setup-e2e.yml")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E2E secrets", r.stdout)

    def test_e2e_secrets_without_the_environment_fail(self):
        for name in ("setup-e2e.yml", "setup-e2e-sweep.yml"):
            r = self.run_on(lambda s: s.replace("    environment: setup-e2e\n", "", 1), name=name)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("E2E secrets", r.stdout)

    def test_e2e_secrets_in_a_push_workflow_fail(self):
        r = self.run_on(lambda s: s.replace("on:\n", "on:\n  push:\n", 1), name="setup-e2e.yml")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E2E secrets", r.stdout)

    def test_e2e_secrets_added_to_another_workflow_need_the_rule_too(self):
        r = self.run_on(lambda s: s + "      - run: echo ${{ secrets.E2E_HCLOUD_TOKEN }}\n", name="test.yml")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E2E secrets", r.stdout)

    def test_e2e_secrets_with_any_other_trigger_fail(self):
        for event in ("workflow_run:\n    workflows: [x]", "issue_comment:", "push:"):
            r = self.run_on(lambda s: s.replace("  workflow_dispatch:", f"  {event}\n  workflow_dispatch:", 1),
                            name="setup-e2e.yml")
            self.assertNotEqual(r.returncode, 0, event)
            self.assertIn("E2E secrets", r.stdout)

    def test_the_environment_alone_pins_the_triggers(self):
        # No literal E2E_ secret: the job reaches them through the environment and toJSON(secrets).
        wf = ("name: x\non:\n  pull_request_target:\njobs:\n  j:\n    runs-on: ubuntu-24.04\n"
              "    environment: %s\n    steps:\n      - run: echo ${{ toJSON(secrets) }}\n")
        for env in ("setup-e2e", "'setup-e2e'", "{name: setup-e2e}", "\n      name: setup-e2e"):
            r = self.run_on(lambda s: wf % env, name="setup-e2e-sweep.yml")
            self.assertNotEqual(r.returncode, 0, env)
            self.assertIn("E2E secrets", r.stdout)

    def test_the_mapping_form_of_the_environment_is_accepted_for_a_secret_job(self):
        for env in ("{name: setup-e2e}", "\n      name: setup-e2e"):
            r = self.run_on(lambda s: s.replace("    environment: setup-e2e\n", f"    environment: {env}\n", 1),
                            name="setup-e2e.yml")
            self.assertEqual(r.returncode, 0, r.stdout)

    # The E2E rule reads the YAML itself, so the spelling of the file cannot hide a trigger or an environment.
    def e2e_wf(self, on="  pull_request:\n", env="setup-e2e", step="${{ secrets.E2E_HCLOUD_TOKEN }}", key="on"):
        return (f"name: x\n{key}:\n{on}jobs:\n  j:\n    runs-on: ubuntu-24.04\n    environment: {env}\n"
                f"    steps:\n      - run: echo hi\n        env:\n          T: {step}\n")

    def assert_e2e_fails(self, text, msg=None):
        r = self.run_on(lambda s: text, name="setup-e2e.yml")
        self.assertNotEqual(r.returncode, 0, msg or text)
        self.assertIn("E2E secrets", r.stdout)

    def test_e2e_trigger_spellings_all_fail(self):
        for on in ("  pull_request:\n", "  'pull_request':\n", '  "push":\n', "    push:\n", "  - push\n",
                   "  workflow_run:\n    workflows: [x]\n"):
            self.assert_e2e_fails(self.e2e_wf(on=on))
        for key in ('"on"', "'on'"):
            self.assert_e2e_fails(self.e2e_wf(key=key))
        self.assert_e2e_fails("name: x\non: [push]\n" + self.e2e_wf().split("on:\n  pull_request:\n")[1])
        self.assert_e2e_fails("name: x\non: push\n" + self.e2e_wf().split("on:\n  pull_request:\n")[1])
        self.assert_e2e_fails("name: x\non:\n  [push, workflow_dispatch]\n" + self.e2e_wf().split("on:\n  pull_request:\n")[1])

    def test_e2e_environment_spellings_all_reach_the_rule(self):
        for env in ("Setup-E2E", "${{ vars.ENV }}", "{url: https://x.example, name: setup-e2e}",
                    "\n      url: https://x.example\n      name: setup-e2e", '"setup-e2e"'):
            self.assert_e2e_fails(self.e2e_wf(env=env, step="x"), env)
        self.assert_e2e_fails(self.e2e_wf(env="other"), "secret job without the environment")

    def test_e2e_secret_spellings_all_reach_the_rule(self):
        for step in ("${{ secrets['E2E_X'] }}", '${{ secrets["e2e_x"] }}', "${{ toJSON(secrets) }}",
                     "${{ format('{0}', secrets) }}", "${{ SECRETS.E2E_X }}"):
            self.assert_e2e_fails(self.e2e_wf(env="other", step=step), step)

    def test_a_computed_secret_index_counts_as_every_secret(self):
        for step in ("${{ secrets[matrix.name] }}", "${{ secrets[format('E2E_{0}', 'X')] }}",
                     "${{ secrets[ env.N ] }}", "${{ secrets [inputs.n] }}"):
            self.assert_e2e_fails(self.e2e_wf(env="other", step=step), step)

    def test_a_secrets_index_that_is_not_one_literal_counts_as_every_secret(self):
        for step in ("${{ secrets['' || matrix.name] }}", '${{ secrets["" || matrix.name] }}',
                     "${{ secrets['A' || matrix.name] }}"):
            self.assert_e2e_fails(self.e2e_wf(env="other", on="  pull_request:\n", step=step), step)

    def test_a_literal_non_e2e_index_is_not_every_secret(self):
        for step in ("${{ secrets['GITHUB_TOKEN'] }}", "${{ secrets.GITHUB_TOKEN }}"):
            text = self.e2e_wf(env="other", step=step)
            self.assertEqual(self.run_on(lambda s: text, name="setup-e2e.yml").returncode, 0, step)

    def test_secrets_inherit_passes_every_secret(self):
        wf = ("name: x\non:\n  pull_request:\njobs:\n  j:\n    uses: ./.github/workflows/setup-e2e.yml\n"
              "    secrets: inherit\n")
        self.assert_e2e_fails(wf)
        # the same mutant on the real workflow: a pull request calls it with every secret
        r = self.run_on(lambda s: s + "  call:\n    uses: ./.github/workflows/setup-e2e.yml\n    secrets: inherit\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E2E secrets", r.stdout)

    def test_named_secrets_to_a_called_workflow_are_not_every_secret(self):
        # a caller passing secrets by name, and the callee declaring them under workflow_call
        caller = ("name: x\non:\n  pull_request:\n  push:\njobs:\n  j:\n    uses: ./.github/workflows/b.yml\n"
                  "    secrets:\n      KEY: ${{ secrets.KEY }}\n")
        self.assertEqual(self.run_on(lambda s: caller, name="setup-e2e.yml").returncode, 0)
        callee = ("name: b\non:\n  push:\n  workflow_call:\n    secrets:\n      KEY:\n        required: false\n"
                  "jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo \"$K\"\n"
                  "        env:\n          K: ${{ secrets.KEY }}\n")
        self.assertEqual(self.run_on(lambda s: callee, name="setup-e2e.yml").returncode, 0)
        # but an E2E secret passed by name, or `inherit`, still reaches the rule
        self.assert_e2e_fails(caller.replace("secrets.KEY", "secrets.E2E_KEY"))
        self.assert_e2e_fails(caller.replace("    secrets:\n      KEY: ${{ secrets.KEY }}\n", "    secrets: inherit\n"))

    def test_a_secret_job_with_a_quoted_key_environment_is_accepted(self):
        ok = self.e2e_wf(on="  schedule:\n    - cron: '7 4 * * *'\n  workflow_dispatch:\n",
                         env="\n      'name': 'Setup-E2E'")
        self.assertEqual(self.run_on(lambda s: ok, name="setup-e2e.yml").returncode, 0)

    def test_an_unparseable_workflow_fails_closed(self):
        r = self.run_on(lambda s: "name: x\non: [push\njobs: {\n", name="setup-e2e.yml")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E2E secrets", r.stdout)
