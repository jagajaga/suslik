# SPDX-License-Identifier: AGPL-3.0-only
"""The subscription mutants that tests/test_frontdesk_llm_subscription.py must catch (tests/frontdesk_mutants.py): each
breaks one rule of desk-llm-proxy on the owner's Claude subscription (frontdesk/llmproxy.py) in a copy of frontdesk/,
and the named tests must then fail."""
from frontdesk_mutants import harness

TESTS = "test_frontdesk_llm_subscription.py"
SENT = "test_the_subscription_sends_its_token_the_beta_and_the_identity_before_the_pinned_prompt"
HOLD = "test_while_the_cap_holds_nothing_is_sent_and_the_provider_refuses"
R429 = "test_a_429_holds_every_caller_and_this_one_until_its_time_and_is_never_tried_again"
UNWRITABLE = "test_a_cap_that_cannot_be_written_still_answers_and_still_holds_a_429"
ACCESS = "test_the_subscription_unless_a_key_of_its_own_is_set"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ("the identity goes after the pinned prompt", "llmproxy.py",
     '"system": [{"type": "text", "text": identity}, {"type": "text", "text": body["system"]}]}',
     '"system": [{"type": "text", "text": body["system"]}, {"type": "text", "text": identity}]}', [SENT]),
    ("the pinned prompt is changed on the subscription", "llmproxy.py",
     '{"type": "text", "text": body["system"]}]}', '{"type": "text", "text": body["system"] + " "}]}', [SENT]),
    ("the oauth beta is left out", "llmproxy.py",
     '{"authorization": f"Bearer {token}", "anthropic-beta": OAUTH_BETA}', '{"authorization": f"Bearer {token}"}',
     [SENT]),
    ("the cap is not asked before a call", "llmproxy.py",
     "        held = self.cap.paused(share=False)", "        held = None", [HOLD]),
    ("the desk stops at the graph's share", "llmproxy.py",
     "        held = self.cap.paused(share=False)", "        held = self.cap.paused(share=True)", [SENT]),
    ("this process's own 429 hold is not looked at", "llmproxy.py",
     "        if self.clock() < self.held_until:", "        if False:", [R429, UNWRITABLE]),
    ("a 429 is not told to the cap", "llmproxy.py",
     'until = self.cap.record_429(headers).get("backoff_until")', "until = 0", [R429]),
    ("this process forgets a 429", "llmproxy.py",
     "                self.held_until = max(self.held_until, float(until or 0))", "                pass", [R429]),
    ("a cap that cannot be written loses the answer", "llmproxy.py",
     "        except OSError as e:\n            if not self.unwritable:",
     "        except ValueError as e:\n            if not self.unwritable:", [UNWRITABLE]),
    ("a cap that cannot be written forgets a 429", "llmproxy.py",
     "                self.held_until = max(self.held_until, self.clock() + retry_after(headers))",
     "                pass", [UNWRITABLE]),
    ("a 429's own wait is ignored", "llmproxy.py",
     "    return wait if 0 < wait < 7 * 86400 else HELD_429_S", "    return HELD_429_S",
     [UNWRITABLE, "test_a_429_that_names_no_time_holds_for_the_default"]),
    ("no token goes out all the same", "llmproxy.py",
     "        if not token:\n            self._refuse(", "        if False:\n            self._refuse(",
     ["test_without_a_token_nothing_is_sent"]),
    ("a hold is said at every ask", "llmproxy.py", "        if why != self.waiting:", "        if True:", [HOLD]),
    ("the token is read once for ever", "llmproxy.py", "        token = self.tokens.token()\n",
     '        token = getattr(self, "_once", None) or self.tokens.token()\n        self._once = token\n',
     ["test_a_token_openclaw_changed_is_the_one_sent_next"]),
    ("an error with the subscription's status is not counted", "llmproxy.py",
     "            elif status == 200 or headers.get(H_STATUS):", "            elif status == 200:",
     ["test_what_the_cap_is_told_of_an_answer_that_is_not_one"]),
    ("every answer is counted", "llmproxy.py",
     "            elif status == 200 or headers.get(H_STATUS):", "            elif True:",
     ["test_what_the_cap_is_told_of_an_answer_that_is_not_one"]),
    ("a 429 is counted as an answer", "llmproxy.py",
     "            if status == 429:\n                until", "            if False:\n                until", [R429]),
    ("its own key does not win", "llmproxy.py", '    if key:\n        return "key"\n', "", [ACCESS]),
    ("an installation from before AI_PROVIDER is not on the subscription", "llmproxy.py",
     '((ai_provider or "").strip().lower(), (graph_provider or "").strip().lower())',
     '((ai_provider or "").strip().lower(),)', [ACCESS]),
    ("every installation without a key is on the subscription", "llmproxy.py",
     '    raise SystemExit("desk-llm-proxy: nothing to read questions with',
     '    return "subscription"; ("desk-llm-proxy: nothing to read questions with', [ACCESS]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
