# SPDX-License-Identifier: AGPL-3.0-only
"""An opt-in circle over the same account ids as the manual switch."""
import json
import time
from pathlib import Path

import ai_switch as ai

FILE = Path(ai.host.STATE_DIR) / "switch-circle.json"


def read():
    if not FILE.exists():
        return dict(enabled=False, order=[], paid=False, limits=True, outages=False)
    return json.loads(FILE.read_text())


def valid(rule):
    if not isinstance(rule, dict) or set(rule) != {"enabled", "order", "paid", "limits", "outages"}:
        return False
    order = rule["order"]
    if not isinstance(order, list) or not all(isinstance(m, str) and m in ai.MODES for m in order):
        return False
    if len(set(order)) != len(order) or any(type(v) is not bool for k, v in rule.items() if k != "order"):
        return False
    return not rule["enabled"] or (
        len(order) >= 2 and (rule["limits"] or rule["outages"])
        and (rule["paid"] or not any(m.endswith("-key") for m in order)))


def save(rule, status):
    if not valid(rule):
        return False
    if rule["enabled"] and (status["selected"] not in rule["order"]
                            or not set(rule["order"]).issubset(status["ready"])):
        return False
    ai.save(FILE, json.dumps(rule))
    return True


def reasons(stats, now):
    return {stats.get(field + "Reason") for field in ("disabled", "blocked", "cooldown")
            if (stats.get(field + "Until") or 0) > now * 1000}


def next_mode(rule, status, usage, now):
    if not valid(rule) or not rule["enabled"]:
        return None
    current = status["selected"]
    order = rule["order"]
    if current not in order:
        return None
    stats = usage.get(current, {})
    blocked = reasons(stats, now)
    limited = ai.host.limit_in_usage(stats, now) or "rate_limit" in blocked or "subscription_limit" in blocked
    outage = "overloaded" in blocked or "server_error" in blocked
    if not ((limited and rule["limits"]) or (outage and rule["outages"])):
        return None
    start = order.index(current)
    for mode in order[start+1:] + order[:start]:
        if mode not in status["ready"]:
            continue
        stats = usage.get(mode, {})
        if not reasons(stats, now) and not ai.host.limit_in_usage(stats, now):
            return mode
    return None


def target(rule, status):
    bot = ai.host.Bot()
    profiles = bot.profiles()
    usage = {}
    for mode in rule["order"]:
        if mode not in status["ready"]:
            continue
        profile = ai.choose_profile(profiles, mode)
        if profile:
            usage[mode] = bot.usage(profile)
    return next_mode(rule, status, usage, time.time())
