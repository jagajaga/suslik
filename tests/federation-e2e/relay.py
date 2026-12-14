# SPDX-License-Identifier: AGPL-3.0-only
"""The two-Suslik test's network pieces (tests/federation-e2e/run.py), stdlib only:

    relay.py connect LISTEN --token NAME=FILE... --map HOST=TARGET:PORT...
        A minimal stand-in for desk-egress's static mode (stack/cxegress/proxy.py, jagajaga/suslik#129): HTTP CONNECT
        only, to port 443 of a mapped name only, for a client whose Proxy-Authorization is Basic NAME:<token in FILE>.
        The map is the test's resolver: each allowed name goes to one fixed address (Caddy). Logs one line per tunnel.

    relay.py forward LISTEN=TARGET:PORT...
        Plain TCP forwards from the one network with published ports to services on internal networks only: the test
        driver on the host reaches each federation's local interface and Caddy through these, as desk-core would.
"""
import asyncio
import base64
import hmac
import sys

MAX_HEAD = 8192


def log(*a):
    print(*a, flush=True)


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            w.close()
        except Exception:  # noqa: BLE001 - already gone
            pass


async def splice(r1, w1, r2, w2):
    await asyncio.gather(pipe(r1, w2), pipe(r2, w1))


def parse_pairs(items, sep):
    out = {}
    for item in items:
        k, _, v = item.partition(sep)
        if not k or not v:
            raise SystemExit(f"relay: not {sep}-separated: {item!r}")
        out[k] = v
    return out


async def connect_proxy(listen, tokens, mapping):
    async def refuse(w, code, why, who):
        log(f"refused {code} {why} ({who})")
        w.write(f"HTTP/1.1 {code} {why}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await w.drain()
        w.close()

    async def handle(r, w):
        peer = w.get_extra_info("peername")
        who = f"{peer[0]}" if peer else "?"
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
            w.close()
            return
        if len(head) > MAX_HEAD:
            return await refuse(w, 431, "Request Header Fields Too Large", who)
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or parts[0] != "CONNECT":
            return await refuse(w, 405, "Method Not Allowed", who)
        host, _, port = parts[1].rpartition(":")
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            if k:
                headers[k.strip().lower()] = v.strip()
        name = None
        auth = headers.get("proxy-authorization", "")
        if auth.startswith("Basic "):
            try:
                user, _, secret = base64.b64decode(auth[6:], validate=True).decode().partition(":")
            except ValueError:
                user, secret = "", ""
            for n, t in tokens.items():
                if user == "federation" and hmac.compare_digest(secret.encode(), t.encode()):
                    name = n
        if name is None:
            return await refuse(w, 407, "Proxy Authentication Required", who)
        if port != "443":
            return await refuse(w, 403, "Forbidden (port)", name)
        if host not in mapping:
            return await refuse(w, 403, "Forbidden (host)", name)
        thost, _, tport = mapping[host].rpartition(":")
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(thost, int(tport)), 10)
        except (OSError, asyncio.TimeoutError) as e:
            return await refuse(w, 502, f"Bad Gateway ({type(e).__name__})", name)
        log(f"CONNECT {host}:443 by {name}: tunnel to {mapping[host]}")
        w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await w.drain()
        await splice(r, w, ur, uw)

    h, _, p = listen.rpartition(":")
    srv = await asyncio.start_server(handle, h or "0.0.0.0", int(p), limit=MAX_HEAD * 2)
    log(f"connect proxy on {listen}: {', '.join(sorted(mapping))} for {', '.join(sorted(tokens))}")
    async with srv:
        await srv.serve_forever()


async def forwards(pairs):
    servers = []
    for listen, target in pairs.items():
        thost, _, tport = target.rpartition(":")

        def make(thost=thost, tport=int(tport)):
            async def handle(r, w):
                try:
                    ur, uw = await asyncio.wait_for(asyncio.open_connection(thost, tport), 10)
                except (OSError, asyncio.TimeoutError):
                    w.close()
                    return
                await splice(r, w, ur, uw)
            return handle

        servers.append(await asyncio.start_server(make(), "0.0.0.0", int(listen)))
        log(f"forward :{listen} -> {target}")
    await asyncio.gather(*(s.serve_forever() for s in servers))


def main(argv):
    if len(argv) >= 2 and argv[0] == "connect":
        listen, rest = argv[1], argv[2:]
        tokens, mapping, i = {}, {}, 0
        while i < len(rest):
            flag, value = rest[i], rest[i + 1] if i + 1 < len(rest) else ""
            if flag == "--token":
                n, f = parse_pairs([value], "=").popitem()
                with open(f, encoding="utf-8") as fh:
                    tokens[n] = fh.read().strip()
            elif flag == "--map":
                mapping.update(parse_pairs([value], "="))
            else:
                raise SystemExit(f"relay: unknown option {flag}")
            i += 2
        if not tokens or not mapping:
            raise SystemExit("relay connect needs --token and --map")
        asyncio.run(connect_proxy(listen, tokens, mapping))
    elif len(argv) >= 2 and argv[0] == "forward":
        asyncio.run(forwards(parse_pairs(argv[1:], "=")))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
