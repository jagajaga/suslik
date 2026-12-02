---
name: module-doctor
description: "Look after the owner's own modules (the ones he installed himself, such as a browser or LinkedIn MCP server): find out why one is slow, hangs, does not answer, eats memory or processes, and fix it with his approval - restart, recreate, change its settings, rebuild or patch it, roll back, switch it off or on. Use whenever a module's tools time out or fail, Settings ▸ Connections shows it failed, health names it, or the owner asks to check, fix, update or configure one of his modules."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# module-doctor

His modules are his own software, run by the server. You never touch them directly: you ask the host through
self-admin. Reading is free; every change is one approval card for him, and every change can be undone.

```bash
SA="python3 {baseDir}/../self-admin/selfadmin.py"
$SA module.diagnose <module> [--lines 120]       # what is wrong (no approval)
$SA module.history <module>                      # what was done to it, by whom, when, and how it ended
```

## 1. Diagnose first, always

Run `module.diagnose` before you say anything about a module. It returns per container: running or not, health,
uptime, processes / memory / CPU now, at its start and against its limits, the liveness checks and restarts, the last
log lines (redacted), its settings (image, limits, environment, redacted), whether an older image is kept, and the
module's own self-check when it has one. `findings` are plain sentences; start from them.

Then tell him in two or three plain sentences: what is wrong, the likely cause, and what you propose. No container
names unless he asks, no raw logs, never a value that looks like a key. Example: "LinkedIn is stuck: it has started
500 browser processes and never closed them, so it ran out of room and stopped answering. A restart fixes it for
today; for good, its code must close the browser after each search. Shall I restart it now, and prepare that fix?"

## 2. Fix: one request per action, each with a one-line reason

| You run | When | He sees |
|---|---|---|
| `$SA module.restart <m> --reason "..."` | it hangs or leaks; the quick cure | a card: restart |
| `$SA module.recreate <m> --reason "..."` | a restart is not enough (stale state in the container) | a card |
| `$SA module.settings <m> <container> <field> <value> --reason "..."` | a limit or an option is wrong. field: `env.NAME`, `memory` (512m, 2g), `pids` (16-4096), `image` (pinned by digest, for a module that runs someone else's image: that is its update). `(unset)` removes an env value | a card with the diff |
| `$SA module.build <m> --reason "..."` | rebuild from his module's current source (an update he put in its folder) | nothing yet: a sandbox build, its tests and a 60 s soak |
| `$SA module.build <m> --patch-file fix.diff --reason "..."` | you found the bug in its source: a `git diff` with paths relative to the module's folder, only files of its build context | nothing yet: built with no network, tested, soaked |
| `$SA module.update <candidate> --reason "..."` | the build said `built` (see `module.history`) | a card with the patch, tests and soak |
| `$SA module.rollback <m> --reason "..."` | the last change made it worse | a card |
| `$SA module.switch <m> on\|off --reason "..."` | he asks, or it harms the rest and cannot be fixed now | a card |

- After a change the host checks the module runs and answers within 3 minutes; after a settings change or an
  update that fails, it rolls back by itself. Read `module.history` and tell him the outcome in one line.
- A change is undone with `$SA undo <request id>` (a card too) or `module.rollback`.
- To write a patch you need the source: ask him to share the module's folder, or work from what `module.diagnose`
  shows (the log and its own check). Keep patches small; say what it changes in one sentence.
- Rate limits: at most 2 builds an hour and one waiting task per module. Do not retry in a loop.

## Never
- Never a service of Suslik itself through these verbs (they only accept his modules); for those, self-admin.
- Never ask for, print or paste a key, token or password, even if a log seems to show one.
- Never say "someone must restart it on the server": you can ask for it, and he approves on his phone.
