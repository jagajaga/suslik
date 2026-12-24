# Module `tailnet`: the browser through an exit node

Some sites treat traffic from a data-centre address as automated. This module adds a Tailscale sidecar with
a SOCKS proxy; the assistant's browser (and only the browser) can be routed through an exit
node of yours, for example a machine at home.

```
./install module add tailnet
./install module login tailnet           # prints a login address; approve the node
```

Then set `EXIT_NODE_HOST` in `config/instance.env` to the exit node's tailnet name and tell
the assistant "use the exit node" (skill `exit-node`). The sidecar runs Tailscale in
userspace mode: no kernel module, no extra privileges, and it is not a route into your
tailnet for anything but the browser's proxy connections and those of a module of yours that says `exitNode`
([owner-modules.md](owner-modules.md)). The exit node is one switch for all of them.

**State on a new install: not proven** (needs a tailnet).
