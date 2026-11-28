# SPDX-License-Identifier: AGPL-3.0-only
"""Feed connector episodes into Graphiti (the connector framework's memory feed, spec §8).

A connector (scripts/connectors_registry.py) runs in a sandbox and writes what it fetched to
`<root>/<id>/out/episodes/*.jsonl`, one JSON object per line: {key, name, body, when}. Nothing there is memory until
the owner turns the connector's memory on (Memory ▸ the source): this feeder reads `registry.json` and takes only
the connectors whose `memory_on` is true, one `text` episode per record in the connector's own namespace
(`cx_<id>`), with `when` as reference_time.

The sandbox is UNTRUSTED, so everything read from it is checked before it is trusted:
  * the feeder opens only `registry.json` and `<id>/out/episodes`; it never looks in `sealed/` (the vault) or
    `state/` (the connector's own cursors), and it is mounted read-only anyway;
  * every directory on the way is opened without following links, and a file that is not a regular file (a symlink,
    a device, a pipe) is refused; files, lines and the whole read are size-capped;
  * every record is checked (name <= 200, body <= 8000 characters, key <= 200, `when` a date or date-time, no NUL);
    a bad one is skipped and counted, never sent.
Files written by the sandbox cannot be deleted by the host user, so nothing is deleted or moved: progress is the
feeder's own state, `connectors-feeder-state-<id>.json` in the feeder state volume, {"fed": {key: sha256}}.

Idempotent by (connector id, key): a key already fed with the same text is skipped. The engine re-emits a record whose
body changed under the same key; Graphiti cannot replace an episode, so the new version is added as a further episode
and its hash recorded (the older one stays in memory; the facts of both are merged by Graphiti as usual).

  docker-compose --profile feeder run --rm connectors-feeder --dry-run
  docker-compose --profile feeder run --rm connectors-feeder --connector oura --max-episodes 50
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # reuse: _make_sink, load_state, save_state, _gid_sanitize

ROOT_DIR = os.environ.get("CONNECTORS_DIR", "/connectors")
STATE_DIR = os.environ.get("CONNECTORS_STATE_DIR", "/state")
NAME_MAX, BODY_MAX, KEY_MAX = 200, 8000, 200
FILE_MAX = 16 * 1024 * 1024         # one episodes file
READ_MAX = 128 * 1024 * 1024        # everything read from one connector in a run
LINE_MAX = 64 * 1024                # one record (8000 characters of body is at most ~32 KB in UTF-8 plus the rest)
REGISTRY_MAX = 1024 * 1024
ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
NS_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.jsonl$")
FED_MAX = 100_000                   # keys kept per connector in its state (the newest): hygiene, the file stays small
SAVE_EVERY = 2                      # state saved after this many sends: a kill re-sends at most this many
FUTURE_DAYS = 1                     # a `when` later than now + this is refused
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BREAKER = 5                         # consecutive failed sends that abort the run (the graph or the AI is down)


# ----------------------------------------------------------------------------- reading the untrusted tree

def _open_dir(name, dir_fd=None):
    """A directory opened without following a link (a link in the way is an error, not a detour)."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def _read_regular(name, dir_fd, limit):
    """The bytes of a regular file in dir_fd, or None when it is anything else or too big."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
        return data if len(data) <= limit else None
    finally:
        os.close(fd)


def load_registry(root=None):
    """[{id, title, namespace, memory_on}] from registry.json, each entry checked; [] when there is none. The file is
    v2 ({v, extensions, connectors}: these are its `connectors`) or, from an older connector service, the bare list."""
    root = root or ROOT_DIR
    try:
        rfd = _open_dir(root)
    except OSError:
        return []
    try:
        raw = _read_regular("registry.json", rfd, REGISTRY_MAX)
    finally:
        os.close(rfd)
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    if isinstance(items, dict):
        items = items.get("connectors")
    out = []
    for e in items if isinstance(items, list) else []:
        if not isinstance(e, dict):
            continue
        cid, ns, title = e.get("id"), e.get("namespace"), e.get("title")
        if (isinstance(cid, str) and len(cid) <= 40 and ID_RE.match(cid) and isinstance(ns, str) and NS_RE.match(ns)
                and ns.startswith("cx_")
                and isinstance(title, str) and title.strip() and "\0" not in title):
            out.append({"id": cid, "title": title.strip()[:80], "namespace": ns, "memory_on": e.get("memory_on") is True})
    return out


def episode_files(cid, root=None):
    """[(name, bytes)] of the regular `*.jsonl` files in <root>/<id>/out/episodes, in name order. Only those three
    directories are ever opened; none may be a link."""
    root = root or ROOT_DIR
    fds = []
    try:
        fds.append(_open_dir(root))
        for part in (cid, "out", "episodes"):
            fds.append(_open_dir(part, fds[-1]))
        names = sorted(n for n in os.listdir(fds[-1]) if FILE_RE.match(n))
        out, total = [], 0
        for n in names:
            data = _read_regular(n, fds[-1], FILE_MAX)
            if data is None:
                print(f"  ! {cid}: refused {n} (not a regular file, or too big)", file=sys.stderr)
                continue
            total += len(data)
            if total > READ_MAX:
                print(f"  ! {cid}: stopped reading at {n} (more than {READ_MAX >> 20} MB)", file=sys.stderr)
                break
            out.append((n, data))
        return out
    except OSError:
        return []
    finally:
        for fd in fds:
            os.close(fd)


def _when(v):
    """A date (YYYY-MM-DD, taken at noon UTC so every timezone reads the same day) or an ISO date-time; else None."""
    if not isinstance(v, str) or len(v) > 40:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            d = date.fromisoformat(v)
            t = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
            return t if EPOCH <= t <= datetime.now(timezone.utc) + timedelta(days=FUTURE_DAYS) else None
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return t if EPOCH <= t <= datetime.now(timezone.utc) + timedelta(days=FUTURE_DAYS) else None


def check_record(rec):
    """(key, name, body, when) of a valid record, or None."""
    if not isinstance(rec, dict):
        return None
    key, name, body = rec.get("key"), rec.get("name"), rec.get("body")
    if not all(isinstance(x, str) for x in (key, name, body)):
        return None
    if not (0 < len(key) <= KEY_MAX and 0 < len(name) <= NAME_MAX and 0 < len(body.strip()) and len(body) <= BODY_MAX):
        return None
    if "\0" in key or "\0" in name or "\0" in body:
        return None
    when = _when(rec.get("when"))
    return (key, name, body, when) if when else None


def records(cid, root=None):
    """(valid, invalid): valid = {key: (name, body, when)} (a later file or line replaces an earlier one with the same
    key: that is the engine's re-emit of a changed body), invalid = how many lines were refused."""
    valid, bad = {}, 0
    for _, data in episode_files(cid, root):
        for line in data.split(b"\n"):
            if not line.strip():
                continue
            if len(line) > LINE_MAX:
                bad += 1
                continue
            try:
                rec = check_record(json.loads(line))
            except (ValueError, RecursionError):
                rec = None
            if rec is None:
                bad += 1
                continue
            valid[rec[0]] = rec[1:]
    return valid, bad


def digest(name, body, when):
    return hashlib.sha256("\0".join((name, body, when.isoformat())).encode("utf-8")).hexdigest()


def state_file(cid):
    return os.path.join(STATE_DIR, f"connectors-feeder-state-{cid}.json")


def _paused(sink):
    """The subscription cap's reason while it holds the feeders, else None (only the real sink has one)."""
    paused = getattr(sink, "paused", None)
    why = paused() if paused is not None else None
    return why[0] if why else None


# ----------------------------------------------------------------------------- the run

def main(argv=None):
    p = argparse.ArgumentParser(prog="connectors-feeder", description="Feed connector episodes into Graphiti.")
    p.add_argument("--connector", default=None, help="Only this connector (its id).")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (the import cap's grant).")
    p.add_argument("--dry-run", action="store_true", help="Count what is left to send, send nothing.")
    args = p.parse_args(argv)

    entries = [e for e in load_registry() if args.connector in (None, e["id"])]
    if args.connector and not entries:
        print(f"connectors-feeder: no connector {args.connector!r} in the registry", file=sys.stderr)
    on = [e for e in entries if e["memory_on"]]
    for e in entries:
        if not e["memory_on"]:
            print(f"connector {e['id']}: memory is off, nothing fed", flush=True)
    print(f"connectors-feeder: {len(on)} connector(s) with memory on; {'DRY-RUN' if args.dry_run else 'INGEST'}", flush=True)

    sink, sent, skipped, in_graph, failed, run_failures, stopped = None, 0, 0, 0, 0, 0, False
    try:
        for e in on:
            cid, group = e["id"], F._gid_sanitize(e["namespace"])
            valid, bad = records(cid)
            state = F.load_state(state_file(cid))
            fed = state.setdefault("fed", {})
            todo = [(k, v) for k, v in valid.items() if fed.get(k) != digest(v[0], v[1], v[2])]
            done_here = len(valid) - len(todo)
            in_graph += len(fed)
            skipped += bad
            todo.sort(key=lambda kv: (kv[1][2], kv[0]))
            print(f"connector {cid}: {len(todo)} to send, {done_here} already fed, {bad} invalid record(s) skipped", flush=True)
            if args.dry_run:
                sent += len(todo)
                continue
            n_here = 0
            for key, (name, body, when) in todo:
                if args.max_episodes is not None and sent >= args.max_episodes:
                    stopped = True
                    break
                if sink is None:
                    sink = F._make_sink(os.environ)
                try:
                    sink.add(name, body, f"{e['title']} connector", when, group, source_type="text")
                except Exception as exc:  # noqa: BLE001 - an unmarked record retries next run
                    why = _paused(sink)
                    if why:
                        print(f"  ~ paused at {name}: {why}", file=sys.stderr, flush=True)
                        stopped = True
                        break
                    print(f"  ! deferred {name}: {type(exc).__name__}: {str(exc)[:90]}", file=sys.stderr)
                    failed += 1
                    run_failures += 1
                    if run_failures >= BREAKER:
                        F.save_state(state_file(cid), state)
                        print(f"aborted: stopped after {sent} ingested / {skipped} skipped (sustained-failure circuit breaker)",
                              file=sys.stderr)
                        return 3
                    continue
                run_failures = 0
                fed[key] = digest(name, body, when)
                sent += 1
                n_here += 1
                if n_here % SAVE_EVERY == 0:
                    F.save_state(state_file(cid), state)
                    print(f"  … {sent} ingested", flush=True)
            if len(fed) > FED_MAX:          # forget the oldest: a dict keeps the order keys were first fed in
                for k in list(fed)[:len(fed) - FED_MAX]:
                    del fed[k]
            if n_here:
                F.save_state(state_file(cid), state)
            if stopped:
                break
    finally:
        if sink is not None:
            sink.close()

    if args.dry_run:
        print(f"already: {in_graph} episode(s) in the graph")
        print(f"done: {sent} episode(s) (dry-run)")
        return 0
    suffix = f"ingested ({skipped} skipped)" + (f", {failed} failed" if failed else "")
    if stopped:
        suffix += "; stopped early, more to send"
    print(f"done: {sent} episode(s) {suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
