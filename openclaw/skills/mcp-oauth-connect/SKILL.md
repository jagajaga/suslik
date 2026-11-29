---
name: mcp-oauth-connect
description: "Connecting a remote MCP server that uses OAuth (Notion, DocSend, etc.) entirely from chat: openclaw config set with per-requester identity, the sign-in link, finishing with the pasted callback address. Read before adding or signing in to an MCP server."
user-invocable: false
---

# Connecting a remote MCP server that uses OAuth (Notion, DocSend, etc.)

Do the whole thing yourself, from chat. The owner never has to touch the server.

- **Add it** with per-requester sign-in, through config (works while the Gateway runs; `openclaw mcp add` /
  `mcp set` / `mcp login` do NOT: they need the Gateway stopped, never use them):
  `openclaw config set mcp.servers.<name> '{"url":"<url>","transport":"streamable-http","auth":"oauth","oauth":{"identity":"per-requester"}}'`
  For a server that is already there: `openclaw config set mcp.servers.<name>.oauth '{"identity":"per-requester"}'`.
- **Sign in:** on your next turn call any tool of that server. Not yet signed in, OpenClaw answers with a
  sign-in link instead of running it. Send the owner that link as is, and say in one line: after signing in
  the page ends on an error at `<gateway.publicOrigin>/oauth/mcp/callback?…` (on this stack
  `http://localhost:18789/oauth/mcp/callback?…`); that is expected; paste that whole address back here.
- **Finish:** when he pastes it, open it on the server exactly as given: `curl -s "<the pasted address>"`
  (with `gateway.publicOrigin` at `http://localhost:18789` it reaches the Gateway directly). OpenClaw's page
  answers whether the sign-in worked. Then call the tool again: it works. A page saying the link expired
  means it was already used or too old: call the tool again for a fresh link.
- Never send him to a terminal, the Control UI or the host, never ask for anything but that one address,
  and never stop the Gateway for this.
- If the sign-in result says `gateway.publicOrigin` is missing or the pasted address fails, say exactly that
  in one line; don't improvise another route.
- Never suggest `/update` (it does nothing here); to update yourself see the `self-admin` skill
  ("Updating yourself").
