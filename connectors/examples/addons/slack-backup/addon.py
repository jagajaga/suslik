# SPDX-License-Identifier: AGPL-3.0-only
"""Slack text backup: one note per channel per day, <workspace>/<channel>/<YYYY-MM-DD>.md, in the vault's message
format (docs/VAULT_FORMAT.md "The message block"). The Slack reader hands over whole days, so a day's note is
rewritten whole each time it has something new."""
import re

HEADER = re.compile(r"^\*\*\d{4}-\d{2}-\d{2} \d{2}:\d{2} · .+\*\* *$")


def safe(name):
    """A channel or workspace name as one folder name."""
    name = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", " ", str(name)).strip(" .") or "unnamed"
    return name[:80]


def note(channel, day, messages):
    lines = [f"# {channel['channel']} · {day}", "",
             f"> Slack · {channel['workspace']} · {len(messages)} message{'' if len(messages) == 1 else 's'}", ""]
    for m in messages:
        lines.append(f"**{m['day']} {m['time']} · {m['user']}**  ")
        for line in (m["text"] or "").splitlines() or [""]:
            lines.append("\\" + line if HEADER.match(line) else line)
        lines.append("")
    return "\n".join(lines)


def run(ctx):
    channels = ctx.inputs.get("slack", [])
    saved, touched = 0, set()
    for ch in channels:
        days = {}
        for m in ch.get("messages", []):
            days.setdefault(m["day"], []).append(m)
        for day, msgs in sorted(days.items()):
            msgs.sort(key=lambda m: float(m["ts"]))
            ctx.write(f"{safe(ch['workspace'])}/{safe(ch['channel'])}/{day}.md", note(ch, day, msgs))
            saved += len(msgs)
            touched.add((ch["workspace"], ch["id"]))
    n = len(touched)
    ctx.did(f"Saved {saved:,} Slack message{'' if saved == 1 else 's'} from {n} channel{'' if n == 1 else 's'}.",
            messages=saved, channels=n)
