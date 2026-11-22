// SPDX-License-Identifier: AGPL-3.0-only

// Run inside a container: can it open a TCP connection to any of host:port ...?
// Exits 0 when at least one connects, 1 when none does (the wanted answer for isolation checks).
const net = require("net");
const targets = process.argv.slice(2).map((t) => t.split(":"));
let left = targets.length;
for (const [host, port] of targets) {
  const s = net.connect({ host, port: Number(port), timeout: 3000 });
  const done = () => { s.destroy(); if (--left === 0) process.exit(1); };
  s.on("connect", () => { console.log("reachable:", host, port); process.exit(0); });
  s.on("error", done);
  s.on("timeout", done);
}
