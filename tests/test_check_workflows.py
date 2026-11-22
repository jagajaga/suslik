#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Mutants for scripts/check_workflows.py: each unsafe change to the workflows must fail it.
This repo has no self-hosted job today, so the self-hosted cases add one to a copy of the real workflows."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
CHECK = os.path.join(ROOT, "scripts", "check_workflows.py")
GUARD = "github.repository_owner == 'example-owner' && github.event_name != 'pull_request'"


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
        self.assertEqual(self.run_on(lambda s: s.replace("    steps:\n", "    steps:\n" + checkout, 1),
                                     name="cla.yml").returncode, 1)

    def test_a_self_hosted_job_in_a_pull_request_target_workflow_fails(self):
        self.assertEqual(self.run_on(lambda s: s + job(GUARD), name="cla.yml").returncode, 1)

    def test_a_self_hosted_job_without_the_guard_fails(self):
        self.assertEqual(self.run_on(lambda s: s + job()).returncode, 1)

    def test_a_weaker_guard_fails(self):
        self.assertEqual(self.run_on(lambda s: s + job("github.repository_owner == 'example-owner'")).returncode, 1)
        self.assertEqual(self.run_on(lambda s: s + job("github.event_name != 'pull_request'")).returncode, 1)

