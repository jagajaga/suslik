# SPDX-License-Identifier: AGPL-3.0-only
"""Formats a Meeting Sync API response (body + status on stdin) as one line per item."""
import json
import sys

kind = sys.argv[1]
raw = sys.stdin.read().rstrip("\n")
body, _, status = raw.rpartition("\n")
try:
    data = json.loads(body) if body else {}
except ValueError:
    data = {"detail": body[:200]}
if not status.startswith("2"):
    detail = data.get("detail", data) if isinstance(data, dict) else data
    print("⚠️ Meeting Sync said %s: %s" % (status, detail))
    sys.exit(1)
if kind == "name":
    merged = " (merged with the person already known by that name)" if data.get("merged_into") else ""
    print("✅ Saved: %s is %s%s; relabelled %s meeting(s)." % (data["person"], data["name"], merged, data["meetings"]))
elif kind == "merge":
    print("✅ United: now one person (%s, %s), relabelled %s meeting(s)." % (data.get("name") or "unnamed", data["person"], data["meetings"]))
elif kind == "not":
    print("✅ Noted: %s is not %s; it will not be matched to them again." % (data["person"], data.get("not_name") or data["not"]))
elif kind == "skip":
    print("✅ Skipped %s: I will not ask about this voice for a month." % data["skipped"])
else:
    rows = data.get("voices", [])
    if not rows:
        print("No voices." if kind == "list" else "No unknown voices worth naming right now.")
    for v in rows:
        who = "you" if v.get("owner") else (v.get("name") or "unknown")
        hint = ""
        sug = v.get("suggestions") or []
        if sug:
            hint = "; suggestion: %s (%s)" % (sug[0]["name"], sug[0]["confidence"])
        print("- %s (%s): %s, %s meeting(s), %s s of speech%s" % (v["label"], v["id"], who, v["meetings"], round(v["seconds"]), hint))
