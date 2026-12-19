---
name: mcp-oauth-connect
description: "Connect a remote MCP server with OAuth from chat, including Google Gmail and Drive, Notion and DocSend."
user-invocable: false
---

# Connect an account

For an owner request to add a Google MCP account, use the bundled helper once with the service prefix, email and
minimum approved scope names. For example, `python3 {baseDir}/google.py gmail owner@example.org gmail.readonly`
or `python3 {baseDir}/google.py drive owner@example.org drive.readonly`. Use the printed server name.
Each account gets a separate entry. Never read or request a client secret. If registration fails, report the
error and stop. A 409 means the server needs a Google MCP web client.

For other remote OAuth services, add the approved endpoint with
`openclaw config set mcp.servers.<name> '{"url":"<url>","transport":"streamable-http","auth":"oauth","oauth":{"identity":"per-requester"}}'`.
Never stop the gateway.

On the next turn, use that server's connect tool. Present its authorization URL unchanged as a clickable
[Sign in](URL) link in the requesting owner's chat only. Check that the redirect goes to the public HTTPS
Suslik host at /oauth/mcp/callback. If the tool is missing, the redirect is local or the origin is missing,
report that issue and stop. Never request a pasted redirect URL or code. Once the owner returns, use a read-only
tool to verify the account before reporting success.
