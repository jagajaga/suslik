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
ACCESS = "test_the_subscription_first_and_its_own_key_as_its_fallback"
# the key as the subscription's fallback (Providers)
FIRST = "test_the_subscription_answers_and_the_key_is_not_asked"
HELD = "test_while_the_cap_holds_the_key_answers_the_same_request"
F429 = "test_a_429_from_the_subscription_is_answered_by_the_key_once"
NO_TOKEN = "test_without_a_token_the_key_answers"
BOTH_REFUSE = "test_when_the_key_refuses_too_nothing_is_served_and_nothing_is_asked_again"
NO_SWITCH = "test_any_other_refusal_or_fault_of_the_subscription_is_not_switched"
KEY_ALONE = "test_its_own_key_alone_as_before"
SUB_ALONE = "test_the_subscription_alone_as_before"
BUILT = "test_the_proxy_is_built_with_the_subscription_first_then_the_key"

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
    ("an installation from before AI_PROVIDER is not on the subscription", "llmproxy.py",
     '((ai_provider or "").strip().lower(), (graph_provider or "").strip().lower())',
     '((ai_provider or "").strip().lower(),)', [ACCESS]),
    ("every installation without a key is on the subscription", "llmproxy.py",
     '    raise SystemExit("desk-llm-proxy: nothing to read questions with',
     '    return ("subscription",); ("desk-llm-proxy: nothing to read questions with', [ACCESS]),
    # the key as the subscription's fallback
    ("the key is asked first when both are set", "llmproxy.py",
     '    access = (("subscription",) if on else ()) + (("key",) if key else ())',
     '    access = (("key",) if key else ()) + (("subscription",) if on else ())', [ACCESS, BUILT]),
    ("the key wins when set, as it used to", "llmproxy.py",
     '    access = (("subscription",) if on else ()) + (("key",) if key else ())',
     '    access = ("key",) if key else (("subscription",) if on else ())', [ACCESS, BUILT]),
    ("a key without the subscription is not used", "llmproxy.py",
     '    access = (("subscription",) if on else ()) + (("key",) if key else ())',
     '    access = (("subscription",) + (("key",) if key else ())) if on else ()', [ACCESS, BUILT]),
    ("an answer is not the end: the key is asked too", "llmproxy.py",
     "            return answer\n        raise Refused", "            continue\n        raise Refused", [FIRST]),
    ("a cap hold or no token is a plain refusal: the key is not asked", "llmproxy.py",
     '            H._log(f"desk-llm-proxy: {why}; {self.then}")\n        raise Unavailable()',
     '            H._log(f"desk-llm-proxy: {why}; {self.then}")\n        raise Refused("provider")', [HELD, NO_TOKEN]),
    ("a 429 from the subscription is a plain refusal", "llmproxy.py",
     "        if r.status == 429 or (r.status != 200 and limited(headers.get(H_STATUS))):",
     "        if r.status != 200 and limited(headers.get(H_STATUS)):", [F429]),
    ("a rejected status from the subscription is a plain refusal", "llmproxy.py",
     "        if r.status == 429 or (r.status != 200 and limited(headers.get(H_STATUS))):",
     "        if r.status == 429:", [F429]),
    ("a status that allows calls switches all the same", "llmproxy.py",
     '    return s not in ("", "allowed", "allowed_warning") and (s.startswith("rejected") or "limit" in s)',
     '    return s != ""', [NO_SWITCH]),
    ("every refusal of the subscription switches to the key", "llmproxy.py",
     "            except Unavailable:\n                continue", "            except Refused:\n                continue",
     [NO_SWITCH]),
    ("a fault or a timeout of the subscription switches to the key", "llmproxy.py",
     "            except Unavailable:\n                continue",
     "            except (Unavailable, *NO_ANSWER):\n                continue", [NO_SWITCH]),
    ("each refused, and an answer of nothing is served", "llmproxy.py",
     '        raise Refused("provider")               # each refused', '        return {}  # each refused',
     [BOTH_REFUSE]),
    ("each refused, and they are asked again", "llmproxy.py",
     '        raise Refused("provider")               # each refused',
     '        return self(body, timeout)  # each refused', [BOTH_REFUSE]),
    ("the key is sent the subscription's request (its identity block)", "llmproxy.py",
     '    return {**body, "system": [{"type": "text", "text": identity}, {"type": "text", "text": body["system"]}]}',
     '    body["system"] = [{"type": "text", "text": identity}, {"type": "text", "text": body["system"]}]\n'
     '    return body', [F429]),
    ("the fallback is not named when the subscription refuses", "llmproxy.py",
     '                p.then = f"{after} is asked instead"', "                pass", [HELD, NO_TOKEN, BUILT]),
    ("the subscription alone says the key is asked", "llmproxy.py",
     '        for (_, p), (after, _) in zip(self.chain, self.chain[1:]):',
     '        for (_, p), (after, _) in zip(self.chain, self.chain[1:] + [("DESK_LLM_API_KEY", None)]):',
     [BOTH_REFUSE, SUB_ALONE, BUILT]),
    ("who answered is not said", "llmproxy.py",
     "            H._log(f\"desk-llm-proxy: {body.get('model')} answered on {name}\")", "            pass",
     [FIRST, HELD, SUB_ALONE]),
    ("the key goes into the log", "llmproxy.py",
     "            H._log(f\"desk-llm-proxy: {body.get('model')} answered on {name}\")",
     "            H._log(f\"desk-llm-proxy: {body.get('model')} answered on {name} {getattr(p, 'key', '')}\")",
     [HELD, KEY_ALONE]),
    ("the key alone goes on the subscription's provider", "llmproxy.py",
     '        p = subscription_provider(s, egress, egress_bearer) if which == "subscription" else \\',
     '        p = subscription_provider(s, egress, egress_bearer) if which else \\', [BUILT]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
