---
name: mcp-oauth-connect
description: "Connecting any service he names (Dropbox, Notion, DocSend, etc.) from chat. Read this BEFORE you say a service is not connected, before you offer ways to connect it, and before you add or sign in to an MCP server: it shows what is already signed in and whether the service lets Suslik in at all."
user-invocable: false
---

# Connecting a remote MCP server that uses OAuth (Notion, DocSend, etc.)

Do the whole thing yourself, from chat. The owner never has to touch the server.

- **First look at what is there**, before you say "not connected" or offer anything:
  `python3 {baseDir}/connections.py list`. If Suslik has that connection ready, answer in one line with its link from
  the list, such as "Your server is signed in to Dropbox already: open [Dropbox](suslik://settings/ext-dropbox-files)
  and tap Turn on". That is all he does; do not add an MCP server for it. If it is not ready there but the server is already signed in to the service, say so in your first
  answer ("your server is signed in to Dropbox for the backup") and ask whether you may use that sign-in. If he says
  yes, that is a change of the server: propose it with the `self-admin` skill. Never look for the sign-in's keys
  yourself, and never make him export, paste or create something the server already has.
- **Then check the door:** `python3 {baseDir}/connections.py check <url>`. On `REFUSED`, stop: tell him in one line that
  the service only takes apps it has approved, and offer what does work. Do not add it, do not ask him to approve it.
- **Add it**, one field at a time, the address first (the whole object at once is saved as plain text and shows him
  "<redacted>"). With the `openclaw` tool, in this order:
  `config set mcp.servers.<name>.url <url>`
  `config set mcp.servers.<name>.transport streamable-http`
  `config set mcp.servers.<name>.auth oauth`
  `config set mcp.servers.<name>.oauth.identity per-requester`
  `openclaw mcp add` / `mcp set` / `mcp login` need the Gateway stopped: never use them.
- **He approves once, in this chat.** Suslik shows him Approve and Deny here and on his phone, and his one tap covers
  the rest of that server's setup. Never send him to the OpenClaw app or the Control UI for it, never ask him to
  "resend". If a change comes back denied at once, Suslik refused it because the service does not let it in: run `check`.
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
