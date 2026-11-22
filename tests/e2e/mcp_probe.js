// SPDX-License-Identifier: AGPL-3.0-only

// Run inside the gateway container: do the assistant's two tool servers answer an MCP
// "initialize"? Prints one line per address; exits 1 unless all answer with serverInfo.
const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize",
  params: { protocolVersion: "2025-03-26", capabilities: {}, clientInfo: { name: "install-test", version: "0" } } });
const headers = { "Content-Type": "application/json", Accept: "application/json, text/event-stream" };
(async () => {
  let ok = true;
  for (const url of process.argv.slice(2)) {
    try {
      const r = await fetch(url, { method: "POST", headers, body });
      const good = r.status === 200 && /serverInfo/.test(await r.text());
      console.log(url, r.status, good ? "ok" : "unexpected answer");
      ok = ok && good;
    } catch (e) {
      console.log(url, "unreachable", (e.cause && e.cause.code) || "");
      ok = false;
    }
  }
  process.exit(ok ? 0 : 1);
})();
