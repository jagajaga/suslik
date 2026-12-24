---
name: exit-node
description: "Make the bot's web browsing appear to come from the user's home connection (their Tailscale exit node at home) instead of the server, on demand — or switch it back. Use when the user asks to 'use my exit node', 'browse as if from home', 'route the browser through home', 'change/hide my IP for searches', or to turn it back off. Affects ONLY the headless browser's web traffic; the bot itself stays fast."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["tailscale", "curl"] }
      }
  }
---

# exit-node

Toggle whether the bot's **headless browser** reaches the web through the user's
**home Tailscale exit node** instead of the server. Only the
browser's traffic is affected — it routes through a Tailscale SOCKS5 proxy whose
exit node this flips. The bot's own connections (Telegram, the LLM) always stay
direct, so the bot stays responsive whether this is on or off.

## How to run

```bash
sh {baseDir}/exit-node.sh on       # browsing appears from home (the exit node)
sh {baseDir}/exit-node.sh off      # browsing appears from the server
sh {baseDir}/exit-node.sh status   # current state + the IP the browser appears as
```

## When to use

- "use my exit node" / "browse as if from home" / "search as home" → `on`
- "stop / go back to normal / turn it off" → `off`
- "what IP does the browser show" / "is it on" → `status`

- a Camoucat tool says its traffic leaves from the wrong country → tell the user, and turn it `on` if they agree.
  The switch is shared: it moves your usual browser too

## Using the result

- The script prints the state and the **IP the browser appears as** (home IP when
  on, server IP when off). Relay it so the user can confirm.
- If a line starts with `⚠️`, the toggle failed (sidecar down or the home exit node
  offline) — say so plainly; don't claim success.
- Turning it on adds some latency to page loads (browsing is relayed through home)
  — that's expected, not an error. It does NOT slow the bot's chat responses.
