# SPDX-License-Identifier: AGPL-3.0-only
"""One connector run: what executes inside the sandbox container (spec §3, §6, §8).

    python -m connectors.engine.run --def /def/connector.json --state /state --out /out \
        [--transform /def/transform.py]

stdin carries the connector's secret as one JSON line ({"token": ...} for a pasted token,
{"access_token": ...} for OAuth); it is held in memory for the request headers and nowhere else.
HTTPS_PROXY names the egress proxy and CX_PROXY_TOKEN this run's credential for it; without
HTTPS_PROXY the engine refuses to run, because it never connects directly.

A run fetches each fetch's window (first run: backfillDays back; later: from the last complete
end minus overlapDays; always up to today, UTC), keeps the items with a day in out/days.sqlite,
turns items into episodes (or hands them to the owner's transform.py), adds the facts of complete
weeks and months, and writes only what is new or changed to out/episodes/<UTC time>.jsonl. It
always writes out/status.json, and exits 0 (ok), 1 (failed) or 3 (needs sign-in).

A catalog connector with an `adapter` (--adapter /def/adapter.py, a module next to its definition) fetches in
its own code instead: `fetch(ctx)` returns {collection: [items with a "day"]}, which then go through the same
episodes, facts and dedup as fetched items do. Its secret (a form's fields) may be absent: the adapter signs in
from what it saved in state/, and asks for needs-sign-in when that fails (spec §7)."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

from connectors.engine import addon, definition, facts, out, store, template
from connectors.engine.fetch import Client, Failed, NeedsSignin, fetch_all, proxy_hostport

EXIT_OK, EXIT_FAILED, EXIT_SIGNIN = 0, 1, 3
NAME_MAX = 200
BODY_MAX = 8000
KEY_MAX = 300
MAX_TRANSFORM_EPISODES = 20000
MAX_ADAPTER_ITEMS = 50_000
_ISO_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


def today() -> dt.date:
    """The run's today (UTC); tests replace it."""
    return out.utc_now().date()


class Counts:
    def __init__(self):
        self.requests = self.items = self.episodes = self.ready = 0


# ── small pieces ─────────────────────────────────────────────────────────────────────────────────
def iso_day(text) -> str | None:
    """The date of an ISO date or datetime (as written, in its own offset), else None."""
    if not isinstance(text, str) or not _ISO_DAY.match(text):
        return None
    try:
        if len(text) > 10:
            dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def resolved(tpl: str, data) -> str | None:
    """`tpl` rendered when every field it names exists, else None (a key must not be "unknown")."""
    if any(template.lookup(data, m.group(1)) is None for m in template.PLACEHOLDER.finditer(tpl)):
        return None
    return template.render(tpl, data)


def digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:24]


def read_secret(stream, defn: dict) -> tuple[dict[str, str], tuple[str, ...]]:
    """The request headers the secret on stdin makes, by what the secret holds, and the secret's own
    text (`needles`) so the run can refuse to write it anywhere."""
    line = stream.readline()
    kinds = defn["auth"]
    if not line.strip():
        if any(a["kind"] == "none" for a in kinds):
            return {}, ()
        raise NeedsSignin(f"{defn['title']} is not signed in.")
    try:
        secret = json.loads(line)
    except ValueError:
        raise Failed("the secret on stdin is not one line of JSON.") from None
    if not isinstance(secret, dict):
        raise Failed("the secret on stdin is not a JSON object.")

    def clean(v) -> str:
        if not isinstance(v, str) or not v or any(c in v for c in "\r\n\x00"):
            raise NeedsSignin(f"{defn['title']}'s saved sign-in is unusable; sign in again.")
        return v

    if "access_token" in secret:
        value = clean(secret["access_token"])
        return {"Authorization": f"Bearer {value}"}, (value,)
    if "token" in secret:
        for a in kinds:
            if a["kind"] == "token":
                value = clean(secret["token"])
                return {a["header"]: a["format"].replace("{token}", value)}, (value,)
        raise Failed("a token was given, but the definition has no token sign-in.")
    if any(a["kind"] == "none" for a in kinds):
        return {}, ()
    raise NeedsSignin(f"{defn['title']} is not signed in.")


class AdapterContext:
    """What an adapter's fetch(ctx) gets: its state/ and out/ directories, the stdin secret (a copy; empty when
    the run had none) and the two ways to stop."""

    def __init__(self, state: Path, outdir: Path, secret: dict, sandboxed: bool = False):
        self.state, self.out, self._secret = state, outdir, secret
        self.sandboxed = sandboxed          # True only in the sandbox container (the adapter may widen modes there)

    def secret(self) -> dict:
        return dict(self._secret)

    def needs_signin(self, sentence: str):
        raise NeedsSignin(sentence)

    def fail(self, sentence: str):
        raise Failed(sentence)


def read_adapter_secret(stream, defn: dict) -> tuple[dict, tuple[str, ...]]:
    """The secret on stdin for an adapter: one JSON object of the form's fields, or an empty line (the
    adapter then signs in from its saved session). `needles` are the values of the fields the form marks secret."""
    line = stream.readline()
    if not line.strip():
        return {}, ()
    try:
        secret = json.loads(line)
    except ValueError:
        raise Failed("the secret on stdin is not one line of JSON.") from None
    if not isinstance(secret, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in secret.items()):
        raise Failed("the secret on stdin is not a JSON object of text.")
    secret_names = {f["name"] for a in defn["auth"] if a["kind"] == "form" for f in a["fields"] if f.get("secret")}
    return secret, tuple(v for k, v in secret.items() if k in secret_names and v)


def adapter_specs(defn: dict) -> list[dict]:
    """The collections an adapter's episodes, facts and brief read: each keyed by its items' day."""
    ids = [e["from"] for e in defn.get("episodes", [])] + [f["from"] for f in defn.get("facts", [])]
    ids += defn.get("brief", {}).get("from", [])
    return [{"id": i, "key": "{day}"} for i in dict.fromkeys(ids)]


def run_adapter(path: str, ctx: AdapterContext, proxy: str, proxy_token: str) -> dict[str, list]:
    """The adapter's fetch(ctx), its collections checked. Its libraries find the egress proxy (with this run's
    credential) in the environment, as they would anywhere; whatever it raises other than the two ways to stop
    ends the run naming only the exception's class."""
    token = f"run:{proxy_token}@" if proxy_token else ""
    for name in ("HTTPS_PROXY", "https_proxy"):
        os.environ[name] = f"http://{token}{proxy_hostport(proxy)}"
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        os.environ.pop(name, None)
    here = str(Path(path).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        spec = importlib.util.spec_from_file_location("cx_adapter", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.fetch(ctx)
    except Failed:
        raise
    except (Exception, SystemExit) as e:
        raise Failed(f"the connector's adapter stopped on an unexpected {type(e).__name__}.") from None
    if not isinstance(result, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and len(v) <= MAX_ADAPTER_ITEMS and all(isinstance(i, dict) for i in v)
            for k, v in result.items()):
        raise Failed("the adapter returned something other than lists of items.")
    return result


def windows(defn: dict, cursors: dict, now: dt.date) -> dict[str, dict]:
    result = {}
    for f in defn["fetch"]:
        last = iso_day((cursors.get(f["id"]) or {}).get("end")) if isinstance(cursors.get(f["id"]), dict) else None
        if last:
            start = min(dt.date.fromisoformat(last) - dt.timedelta(days=f.get("overlapDays", 0)), now)
        else:
            start = now - dt.timedelta(days=f.get("backfillDays", 0))
        result[f["id"]] = {"start": start.isoformat(), "end": now.isoformat()}
    return result


def item_data(item, window: dict, connector: dict) -> dict:
    base = item if isinstance(item, dict) else {"value": item}
    return {**base, "window": window, "connector": connector}


def day_of(f: dict, defn: dict, data: dict) -> str | None:
    """The day an item belongs to: its episode's `when`, else its key, when either is a date."""
    for e in defn.get("episodes", []):
        if e["from"] == f["id"] and "when" in e:
            day = iso_day(resolved(e["when"], data))
            if day:
                return day
    return iso_day(resolved(f["key"], data)) if "key" in f else None


def item_key(f: dict, data: dict, item) -> str | None:
    if "key" in f:
        return resolved(f["key"], data)
    return "h" + digest(json.dumps(item, sort_keys=True, ensure_ascii=False))


# ── episodes ─────────────────────────────────────────────────────────────────────────────────────
def episode(key: str, name: str, body: str, when: str) -> dict:
    return {"key": key[:KEY_MAX], "name": name[:NAME_MAX], "body": body[:BODY_MAX], "when": when}


def from_definition(defn: dict, fetched: dict[str, list], wins: dict, connector: dict, now: dt.date,
                    specs: list[dict]) -> list[dict]:
    eps = []
    for i, e in enumerate(defn.get("episodes", [])):
        f = next(x for x in specs if x["id"] == e["from"])
        for item in fetched.get(e["from"], []):
            data = item_data(item, wins[f["id"]], connector)
            key = resolved(e["key"], data) if "key" in e else item_key(f, data, item)
            if key is None:
                continue
            when = resolved(e["when"], data) if "when" in e else None
            when = when if iso_day(when) else (day_of(f, defn, data) or now.isoformat())
            eps.append(episode(f"ep:{i}:{key}", template.render(e["name"], data), template.render(e["body"], data), when))
    return eps


def from_facts(defn: dict, days: store.Days, connector: dict, now: dt.date, since: dt.date) -> list[dict]:
    eps = []
    for i, fact in enumerate(defn.get("facts", [])):
        rows = days.rows(fact["from"])
        for s in facts.EVERY[fact["every"]](rows, fact["value"], today=now, since=since):
            if s["previous"] is None:
                continue          # a period with nothing before it has nothing to compare with: no fact yet
            data = {**s, "connector": connector}
            when = s[fact["every"]]["end"]
            eps.append(episode(f"fact:{i}:{s['period']}", template.render(fact["name"], data),
                               template.render(fact["body"], data), when))
    return eps


def check_transformed(result) -> list[dict]:
    """The transform's episodes, checked field by field; anything else fails the run."""
    if not isinstance(result, list):
        raise Failed("the script returned something other than a list of episodes.")
    if len(result) > MAX_TRANSFORM_EPISODES:
        raise Failed(f"the script returned more than {MAX_TRANSFORM_EPISODES} episodes.")
    fields = {"key": KEY_MAX, "name": NAME_MAX, "body": BODY_MAX, "when": 40}
    eps = []
    for n, e in enumerate(result, 1):
        if not isinstance(e, dict) or set(e) != set(fields):
            raise Failed(f"the script's episode {n} must have exactly key, name, body and when.")
        for k, limit in fields.items():
            if not isinstance(e[k], str) or not e[k].strip() or len(e[k]) > limit:
                raise Failed(f"the script's episode {n} has a {k} that is not text of 1 to {limit} characters.")
        if not iso_day(e["when"]):
            raise Failed(f"the script's episode {n} has a when that is not an ISO date or time.")
        eps.append(episode(e["key"], e["name"], e["body"], e["when"]))
    return eps


def run_transform(path: str, fetched: dict, wins: dict, connector: dict) -> list[dict]:
    """The owner's transform.py: transform(fetched, ctx) -> episodes. Whatever it raises fails the
    run naming only the exception's class: its message could carry anything it read."""
    try:
        spec = importlib.util.spec_from_file_location("cx_transform", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.transform(json.loads(json.dumps(fetched)), {"connector": connector, "windows": wins})
    except (Exception, SystemExit) as e:
        raise Failed(f"the script raised {type(e).__name__}.") from None
    return check_transformed(result)


def refuse_secrets(eps: list[dict], needles: tuple[str, ...]) -> None:
    """Fail the run if any episode field holds the secret: whatever the owner's script or the
    definition's templates did, the secret must not reach the memory. Says only that it happened."""
    for e in eps:
        if any(n and n in v for v in e.values() for n in needles):
            raise Failed("an episode held the connector's secret, so nothing was written.")


# ── the brief ────────────────────────────────────────────────────────────────────────────────────
def brief_data(defn: dict, days: store.Days, now: dt.date, connector: dict) -> dict | None:
    data: dict = {"connector": connector}
    found = False
    for fid in defn["brief"]["from"]:
        rows = days.rows(fid)
        value = next((fact["value"] for fact in defn.get("facts", []) if fact["from"] == fid), None)
        entry: dict = {}
        if rows:
            latest = max(r["day"] for r in rows)
            todays = [r for r in rows if r["day"] == latest]
            if value:                                       # the day's main record, as the facts count it
                todays.sort(key=lambda r: facts.number(template.lookup(r["item"], value)) or float("-inf"))
            entry = {**todays[-1]["item"], "day": latest}
            found = True
        if value and rows:
            entry.update(facts.recent(rows, value, now))
        data[fid] = entry
    return data if found else None


# ── one run ──────────────────────────────────────────────────────────────────────────────────────
def _run(args, counts: Counts) -> tuple[int, str]:
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy:
        raise Failed("HTTPS_PROXY is not set; the engine never connects directly.")
    try:
        text = Path(args.defn).read_text(encoding="utf-8")
    except OSError:
        raise Failed("the definition could not be read.") from None
    try:
        probe = json.loads(text)
        custom = isinstance(probe, dict) and str(probe.get("id", "")).startswith(definition.CUSTOM_PREFIX)
        defn = definition.load(text, custom=custom)
    except ValueError:
        raise Failed("the definition is not valid JSON.") from None
    except definition.Invalid as e:
        raise Failed(f"the definition is refused: {e.reasons[0]}") from None
    if "addon" in defn or args.addon:
        if "addon" not in defn or not args.addon or defn["addon"].get("recipe"):
            raise Failed("the definition and the run disagree about its add-on code.")
        return addon.main(args, defn, counts)
    if "fetch" not in defn and not defn.get("adapter"):
        raise Failed("this connector has nothing the engine fetches.")
    if bool(defn.get("adapter")) != bool(args.adapter):
        raise Failed("the definition and the run disagree about its adapter.")
    if bool(defn.get("transform")) != bool(args.transform):
        raise Failed("the definition and the run disagree about its transform script.")

    adapter_secret: dict = {}
    if args.adapter:
        adapter_secret, needles = read_adapter_secret(sys.stdin, defn)
        headers = {}
    else:
        headers, needles = read_secret(sys.stdin, defn)
    proxy_token = os.environ.pop("CX_PROXY_TOKEN", "")       # a transform must not find it in its environment
    needles += (proxy_token,) if proxy_token else ()
    state, outdir = Path(args.state), Path(args.out)
    now = today()
    cutoff = now - dt.timedelta(days=store.RETAIN_DAYS)
    connector = {"id": defn["id"], "title": defn["title"]}
    cursors = store.load_cursors(state / "cursors.json")
    specs = defn["fetch"] if "fetch" in defn else adapter_specs(defn)
    wins = windows(defn, cursors, now) if "fetch" in defn else {
        s["id"]: {"start": now.isoformat(), "end": now.isoformat()} for s in specs}
    fetched: dict[str, list] = {}
    complete: list[str] = []
    problems: list[str] = []
    if args.adapter:
        try:
            fetched = run_adapter(args.adapter, AdapterContext(state, outdir, adapter_secret, sandboxed=True), proxy, proxy_token)
        finally:
            proxy_token = adapter_secret = None
        counts.items = sum(len(v) for v in fetched.values())
        client = None
    else:
        client = Client(proxy=proxy, proxy_token=proxy_token, domains=defn["domains"],
                        headers=headers, title=defn["title"], cafile=os.environ.get("CX_CA_FILE") or None)
    try:
        for f in defn.get("fetch", []) if client else []:
            try:
                items, problem = fetch_all(client, f, wins[f["id"]])
            except NeedsSignin:
                raise
            except Failed as e:
                problems.append(e.sentence)
                continue
            fetched[f["id"]] = items
            counts.items += len(items)
            if problem:
                problems.append(problem)
            else:
                complete.append(f["id"])
    finally:
        counts.requests = client.requests if client else 0
        client = headers = proxy_token = None               # nothing that holds a credential outlives the fetches

    if args.transform:
        if problems:
            raise Failed(problems[0])
        eps = run_transform(args.transform, fetched, wins, connector)
    else:
        eps = from_definition(defn, fetched, wins, connector, now, specs)
    refuse_secrets(eps, needles)

    days = store.Days(outdir / "days.sqlite")
    try:
        for f in specs:
            rows = []
            for item in fetched.get(f["id"], []):
                data = item_data(item, wins[f["id"]], connector)
                key, day = item_key(f, data, item), day_of(f, defn, data)
                if key is not None and day is not None and day >= cutoff.isoformat():
                    rows.append((key, day, item if isinstance(item, dict) else {"value": item}))
            days.put(f["id"], rows)
        days.prune([f["id"] for f in specs], cutoff)
        days.commit()
        eps += from_facts(defn, days, connector, now, cutoff)
        refuse_secrets(eps, needles)
        brief = brief_data(defn, days, now, connector) if "brief" in defn else None
    finally:
        days.close()

    seen = store.Seen(state / "seen.json")
    fresh, marks, unique = [], {}, []
    for e in eps:
        if e["key"] in marks:
            continue                                         # a repeated key: the first one is the one said
        unique.append(e)
        h = digest(e["name"], e["body"], e["when"])
        marks[e["key"]] = h
        if seen.changed(e["key"], h):
            fresh.append(e)
    if fresh:
        stamp = out.utc_now().strftime("%Y%m%dT%H%M%S%fZ")
        out.write_lines(outdir / "episodes" / f"{stamp}.jsonl", fresh)
    for e in unique:
        seen.mark(e["key"], marks[e["key"]], iso_day(e["when"]) or now.isoformat())
    seen.prune(cutoff)
    seen.save()
    counts.episodes, counts.ready = len(fresh), len(seen.keys)

    if brief is not None:
        out.write_json(outdir / "brief.json", {"at": out.iso(out.utc_now()),
                                               "line": template.render(defn["brief"]["line"], brief)})
    for fid in complete:
        cursors[fid] = {"end": wins[fid]["end"], "at": out.iso(out.utc_now())}
    store.save_cursors(state / "cursors.json", cursors)

    if problems:
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        return EXIT_FAILED, f"failed: {problems[0].rstrip('.')}{more}"
    return EXIT_OK, "ok"


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="connector-run", description="Run one connector inside its sandbox.")
    ap.add_argument("--def", dest="defn", required=True, help="the connector.json to run")
    ap.add_argument("--state", required=True, help="the connector's state directory (cursors, seen keys)")
    ap.add_argument("--out", required=True, help="where episodes, the brief and the status go")
    ap.add_argument("--transform", help="the owner's transform.py, for a definition that has one")
    ap.add_argument("--adapter", help="the catalog connector's adapter module, for a definition that names one")
    ap.add_argument("--addon", help="an add-on's addon.py, for a definition with an addon block")
    ap.add_argument("--proof", help="the add-on's addon_test.py: run its tests and a dry run on the samples instead")
    ap.add_argument("--in", dest="inputs", default="/in", help="the add-on's inputs (or, with --proof, its samples)")
    ap.add_argument("--packages", help="the libraries an add-on lists, unpacked, for one that lists any")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    counts = Counts()
    try:
        code, result = _run(args, counts)
    except NeedsSignin as e:
        code, result = EXIT_SIGNIN, f"needs_signin: {e.sentence.rstrip('.')}"
    except Failed as e:
        code, result = EXIT_FAILED, f"failed: {e.sentence.rstrip('.')}"
    except Exception as e:                                   # never a traceback with data in it
        code, result = EXIT_FAILED, f"failed: the engine stopped on an unexpected {type(e).__name__}"
    out.write_json(Path(args.out) / "status.json", {
        "at": out.iso(out.utc_now()), "result": result, "requests": counts.requests,
        "items": counts.items, "episodes": counts.episodes, "ready": counts.ready,
    })
    return code


if __name__ == "__main__":
    sys.exit(main())
