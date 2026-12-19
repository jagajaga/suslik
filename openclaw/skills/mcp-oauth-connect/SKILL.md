---
name: mcp-oauth-connect
description: "Connect a remote MCP server with OAuth from chat, including Google Gmail and Drive, Notion and DocSend."
user-invocable: false
---

# Connect an account

For an owner request to add a Google MCP account, use the bundled helper once with the service prefix, email and
minimum approved scope names. For example, `python3 {baseDir}/google.py gmail owner@example.org gmail.readonly`
or `python3 {baseDir}/google.py drive owner@example.org drive.readonly`. For a different Google API, pass its
official HTTPS MCP endpoint on a single googleapis.com subdomain in place of the prefix. Use the printed server name.
Each account gets a separate entry. Never read or request a client secret. If registration fails, report the
error and stop. A 409 means the server needs a Google MCP web client.

For other remote OAuth services, add the approved endpoint with
`openclaw config set mcp.servers.<name> '{"url":"<url>","transport":"streamable-http","auth":"oauth","oauth":{"identity":"per-requester"}}'`.
Never stop the gateway.

On the next turn, use that server's connect tool. Check that the authorization link uses HTTPS (for Google,
accounts.google.com) and its redirect_uri goes to the public HTTPS Suslik host at /oauth/mcp/callback.
If the tool is missing, the redirect is local or the origin is missing, report that issue and stop.
Never request a pasted redirect URL or code.

In the requesting owner's private Suslik chat, call `suslik_card` with this template. Substitute the exact
authorization URL for AUTHORIZATION_URL. Do not echo it in the message or send it to any other chat.

```json
{"kind":"buttons","title":"Connect your account?","options":[{"id":"signin","label":"Sign in","style":"primary","url":"AUTHORIZATION_URL"},{"id":"check","label":"Check connection"},{"id":"cancel","label":"Cancel"}]}
```

Ask the owner to return after sign-in and tap Check connection. Stop and wait. On Check connection,
use a read-only tool to verify the account before reporting success. On Cancel, stop.
