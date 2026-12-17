# SPDX-License-Identifier: AGPL-3.0-only
"""The two-Suslik test's port forwards (tests/federation-e2e/run.py), stdlib only:

    relay.py forward LISTEN=TARGET:PORT...
        Plain TCP forwards from the one network with published ports to services on internal networks only: the test
        driver on the host reaches each federation's local interface and Caddy through these, as desk-core would.
"""
import asyncio
import sys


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
    if len(argv) >= 2 and argv[0] == "forward":
        asyncio.run(forwards(parse_pairs(argv[1:], "=")))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
