# SPDX-License-Identifier: AGPL-3.0-only
"""Liked posts log: the likes in each new export folder of the owner's Google Drive, one note per day. Every like is
kept once in ctx.state, so an export that repeats earlier days, or a day split over two exports, adds nothing twice."""
import datetime as dt
import json


def run(ctx):
    kept = ctx.state / "likes.json"
    likes = json.loads(kept.read_text(encoding="utf-8")) if kept.exists() else {}
    before, days = len(likes), set()
    for file in ctx.inputs.get("files", []):
        for item in file.records("likes"):              # one at a time: an export may be larger than the memory
            if item["href"] in likes:
                continue
            likes[item["href"]] = [item["timestamp"], item["title"]]
            days.add(day(item["timestamp"]))
    for d in sorted(days):
        rows = sorted((at, title, href) for href, (at, title) in likes.items() if day(at) == d)
        ctx.write(f"{d[:4]}/{d}.md", f"# Liked on {d}\n\n" + "".join(f"- [{t}]({h})\n" for _, t, h in rows))
    kept.write_text(json.dumps(likes), encoding="utf-8")
    n = len(likes) - before
    ctx.did(f"Saved {n} liked post{'' if n == 1 else 's'} from {len(days)} day{'' if len(days) == 1 else 's'}." if n
            else "No new liked posts.", likes=n)


def day(at):
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).date().isoformat()
