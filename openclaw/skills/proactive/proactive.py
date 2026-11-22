#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Owner controls for the proactive messages. Prints one short line per change.

  proactive.py status
  proactive.py pause  <brief|promises|nudges|digest|all>
  proactive.py resume <brief|promises|nudges|digest|all>
  proactive.py brief-at <time>             e.g. 8, 8:30, 7am
  proactive.py evening-at <time>           when an early first meeting moves the brief to the evening before
  proactive.py nudges-at <day> <time>      e.g. sun 18
  proactive.py tz <auto|Area/City>
  proactive.py never-nudge <person id>     (p_...; resolve names with the people-registry skill)
"""
import sys

import proactive_config as C

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

LABEL = {"brief": "morning brief", "promises": "promise tracking", "nudges": "weekly reconnect nudges",
         "digest": "after-meeting digest"}


def status(cfg):
    out = []
    for f in C.FEATURES:
        on = "on" if cfg[f]["enabled"] else "paused"
        extra = ""
        if f == "brief":
            extra = (", " + cfg["brief"]["time"] + " (the evening before at " + cfg["brief"]["evening_time"] +
                     " when the first meeting is earlier)")
        elif f == "nudges":
            extra = ", " + cfg["nudges"]["day"] + " " + cfg["nudges"]["time"]
        out.append("- " + LABEL[f] + ": " + on + extra)
    out.append("- time zone: " + cfg["tz"])
    return "\n".join(out)


def features(arg):
    a = arg.strip().lower()
    alias = {"nudge": "nudges", "reconnect": "nudges", "brief": "brief", "morning": "brief",
             "promise": "promises", "promises": "promises", "digest": "digest", "meetings": "digest",
             "meeting": "digest", "nudges": "nudges"}
    if a == "all":
        return list(C.FEATURES)
    if a not in alias:
        raise ValueError("unknown feature " + repr(arg) + " (brief, promises, nudges, digest, all)")
    return [alias[a]]


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "status":
            print(status(C.load()))
        elif cmd in ("pause", "resume"):
            fs = features(rest[0] if rest else "")
            cfg = C.update({f: {"enabled": cmd == "resume"} for f in fs})
            print(("Resumed " if cmd == "resume" else "Paused ") + ", ".join(LABEL[f] for f in fs) + ".")
        elif cmd == "brief-at":
            t = C.parse_time(" ".join(rest))
            C.update({"brief": {"time": t, "enabled": True}})
            print("Morning brief at " + t + ".")
        elif cmd == "evening-at":
            t = C.parse_time(" ".join(rest))
            C.update({"brief": {"evening_time": t}})
            print("Early-start days: brief the evening before at " + t + ".")
        elif cmd == "nudges-at":
            if len(rest) < 2 or rest[0][:3].lower() not in C.DAYS:
                raise ValueError("usage: nudges-at <mon..sun> <time>")
            t = C.parse_time(" ".join(rest[1:]))
            C.update({"nudges": {"day": rest[0][:3].lower(), "time": t}})
            print("Reconnect nudges on " + rest[0][:3].lower() + " at " + t + ".")
        elif cmd == "tz":
            z = (rest[0] if rest else "").strip()
            if z != "auto":
                if ZoneInfo is None:
                    raise ValueError("zoneinfo unavailable")
                ZoneInfo(z)  # raises on an unknown zone
            C.update({"tz": z})
            print("Time zone: " + z + ".")
        elif cmd == "never-nudge":
            pid = (rest[0] if rest else "").strip()
            if not pid.startswith("p_"):
                raise ValueError("give a person id (p_...)")
            cfg = C.load()
            ex = sorted(set(cfg["nudge_exclude"]) | {pid})
            C.update({"nudge_exclude": ex})
            print("Won't suggest " + pid + " again.")
        else:
            raise ValueError("unknown command " + repr(cmd))
    except (ValueError, IndexError, KeyError) as e:
        print("⚠️ " + str(e))
        return 1
    except Exception as e:  # ZoneInfoNotFoundError etc.
        print("⚠️ " + type(e).__name__ + ": " + str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
