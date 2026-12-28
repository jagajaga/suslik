# SPDX-License-Identifier: AGPL-3.0-only
"""One add-on step: what executes inside the sandbox for an add-on (docs/modules/connectors.md "Add-ons").

    python -m connectors.engine.run --def /def/connector.json --state /state --out /out \
        --addon /def/addon.py --in /in                                     # a run
    python -m connectors.engine.run --def /def/connector.json --state /state --out /out \
        --addon /def/addon.py --proof /def/addon_test.py --in /def/samples # the proof before approval

An add-on is the owner's own small program (`def run(ctx)` in addon.py, written by the assistant and shown to him in
full). It gets only what Suslik's trusted readers copied into /in (its inputs, read-only), its own /state, and, when
its description names hosts, GET requests to those hosts through cx-egress (and its one pasted key on stdin). It never
writes anywhere itself: `ctx.write`, `ctx.message` and `ctx.did` are collected, checked here, and left in /out for
Suslik's trusted writers, which check them again and put them only where the description says.

/out/addon.json = {"writes": [{"path", "sha256", "bytes"}], "messages": [text], "forwards": [email id], "did": sentence,
"counts": {name: n}}
with each written file under /out/addon/<path>. A proof leaves /out/proof.json = {"tests": {"passed", "failed",
"names", "failure"}, "dryRun": {"ok", "did", "files", "messages", "why"}} and the trial's notes as a run leaves them
(the trusted side lists those itself: what the code reports about itself is not taken as proof).

Errors are sentences of this module, plus the exception's class; an add-on's own message only for a test that failed
(the samples are invented data, and the assistant needs the reason to fix its code)."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import traceback
from pathlib import Path, PurePosixPath

from connectors.engine import out
from connectors.engine.definition import ADDON_INPUTS as INPUTS
from connectors.engine.fetch import Client, Failed, NeedsSignin, proxy_hostport  # noqa: F401  (NeedsSignin re-exported)

MAX_FILES = 2000                  # notes a run may write
MAX_FILE = 1024 * 1024            # bytes of one note
MAX_TOTAL = 64 * 1024 * 1024      # bytes of a run's notes together
MAX_MESSAGES = 3
MAX_MESSAGE = 4000
MAX_FORWARDS = 50                 # emails a run may ask to forward (the trusted side also keeps the cap a day)
MAX_DID = 200
MAX_COUNTS = 6
MAX_PART = 120
MAX_DEPTH = 6
MAX_PATH = 300
MAX_TESTS = 50
MAX_REQUESTS = 2000
SUFFIXES = (".md", ".txt", ".json")
_PART = re.compile(r"[^\x00-\x1f/\\:*?\"<>|]+")
_COUNT = re.compile(r"[a-z][a-z0-9_]{0,31}")


def clean_path(path) -> str | None:
    """`path` as a relative POSIX path inside the add-on's folder, or None when it is not one: no absolute path, no
    . or .., no hidden part, no backslash or control character, at most MAX_DEPTH parts, a .md, .txt or .json name."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH or path.startswith("/"):
        return None
    parts = path.split("/")
    if len(parts) > MAX_DEPTH:
        return None
    for p in parts:
        if not p or p in (".", "..") or p.startswith(".") or p != p.strip() or len(p) > MAX_PART \
                or not _PART.fullmatch(p):
            return None
    if not parts[-1].lower().endswith(SUFFIXES) or len(parts[-1]) <= 3:
        return None
    return str(PurePosixPath(*parts))


def _not_json(name: str):
    raise ValueError(f"{name} is Python's, not JSON's")


def broken_json(path: str, text: str) -> bool:
    """Whether a .json file is not the JSON its reader (a widget) takes."""
    if not path.lower().endswith(".json"):
        return False
    try:
        json.loads(text, parse_constant=_not_json)          # NaN, Infinity
    except (ValueError, RecursionError):
        return True
    return False


class Context:
    """What `run(ctx)` gets. Everything it asks to be written is held here and checked when asked."""

    def __init__(self, defn: dict, inputs: dict, state: Path, *, secret: dict | None = None, client: Client | None = None):
        a = defn["addon"]
        self.params = json.loads(json.dumps(a.get("params") or {}))
        self.inputs = inputs
        self.state = state
        self.title = defn["title"]
        self._secret = dict(secret or {})
        self._client = client
        self._token = any(x["kind"] == "token" for x in defn.get("auth", []))
        self._vault = next((o["vault"]["folder"] for o in a["outputs"] if "vault" in o), None)
        self._message = any("message" in o for o in a["outputs"])
        self._forward = any("mailForward" in o for o in a["outputs"])
        self.written: dict[str, str] = {}
        self.messages: list[str] = []
        self.forwards: list[str] = []
        self.said: str = ""
        self.counts: dict[str, int] = {}
        self._bytes = 0

    # -- what it may read
    def folder(self) -> Path:
        """ctx.inputs["files"] as a folder, each file at its path: for a library that reads an export from disk."""
        top = Path(tempfile.mkdtemp())
        for f in self.inputs.get("files") or []:
            p = top.joinpath(*("_" if x in ("", ".", "..") else x for x in f["path"].split("/")))
            while p.exists() or p.is_symlink():                  # Drive lets two files share a name
                p = p.with_name("_" + p.name)
            p.parent.mkdir(parents=True, exist_ok=True)
            if f._place is None:
                p.write_text(f._sample, encoding="utf-8")
            else:
                p.symlink_to(f._place.resolve())
        return top

    def secret(self) -> str:
        """The one key the owner pasted for it (auth token), or a failed run when it has none."""
        if not self._token or not self._secret.get("token"):
            raise Failed("the add-on asked for a key it does not have.")
        return self._secret["token"]

    def get_json(self, url: str, headers: dict | None = None):
        """GET `url` (https, inside the description's domains, through cx-egress); its JSON answer."""
        if self._client is None:
            raise Failed("the add-on tried to reach the internet, which its description does not allow.")
        if self._client.requests >= MAX_REQUESTS:
            raise Failed(f"the add-on made more than {MAX_REQUESTS} requests in one run.")
        extra = {str(k): str(v) for k, v in (headers or {}).items()}
        saved = self._client.headers
        self._client.headers = {**saved, **extra}
        try:
            return self._client.get(url, "a request of the add-on")
        finally:
            self._client.headers = saved

    # -- what it asks Suslik to do
    def write(self, path: str, text: str) -> None:
        """A note in its vault folder, at `path` relative to that folder (a.md, or Sub/Folder/b.md), or a .json file
        with data for a widget (json.dumps)."""
        if self._vault is None:
            raise Failed("the add-on wrote a note, but its description names no vault folder.")
        rel = clean_path(path)
        if rel is None:
            raise Failed("the add-on wrote to a path that is not a plain .md, .txt or .json name inside its folder.")
        if not isinstance(text, str):
            raise Failed("the add-on wrote something other than text.")
        if broken_json(rel, text):
            raise Failed("the add-on wrote a .json file that is not JSON.")
        size = len(text.encode("utf-8"))
        if size > MAX_FILE:
            raise Failed(f"the add-on wrote a note larger than {MAX_FILE // 1024} KB.")
        old = len(self.written[rel].encode("utf-8")) if rel in self.written else 0
        if rel not in self.written and len(self.written) >= MAX_FILES:
            raise Failed(f"the add-on wrote more than {MAX_FILES} notes in one run.")
        if self._bytes - old + size > MAX_TOTAL:
            raise Failed(f"the add-on wrote more than {MAX_TOTAL // (1024 * 1024)} MB in one run.")
        self._bytes += size - old
        self.written[rel] = text

    def message(self, text: str) -> None:
        """A short message to the owner."""
        if not self._message:
            raise Failed("the add-on sent a message, but its description does not say it sends any.")
        if not isinstance(text, str) or not text.strip():
            raise Failed("the add-on sent an empty message.")
        if len(self.messages) >= MAX_MESSAGES:
            raise Failed(f"the add-on sent more than {MAX_MESSAGES} messages in one run.")
        self.messages.append(text.strip()[:MAX_MESSAGE])

    def forward(self, email) -> None:
        """Forward one email Suslik read for it (an item of ctx.inputs["gmail"], or its id), whole with its
        attachments, to the addresses its description names. Suslik forwards each email once, whatever runs ask."""
        if not self._forward:
            raise Failed("the add-on forwarded an email, but its description does not say it forwards any.")
        mid = email.get("id") if isinstance(email, dict) else email
        given = {m.get("id") for m in self.inputs.get("gmail") or [] if isinstance(m, dict)}
        if not isinstance(mid, str) or mid not in given:
            raise Failed("the add-on forwarded an email Suslik did not read for it in this run.")
        if mid in self.forwards:
            return
        if len(self.forwards) >= MAX_FORWARDS:
            raise Failed(f"the add-on forwarded more than {MAX_FORWARDS} emails in one run.")
        self.forwards.append(mid)

    def did(self, sentence: str, **counts) -> None:
        """What this run did, in one plain sentence ("Saved 1,240 messages from 14 channels."), and its numbers."""
        if not isinstance(sentence, str) or not sentence.strip():
            raise Failed("the add-on said what it did with something other than a sentence.")
        self.said = " ".join(sentence.split())[:MAX_DID]
        for k, v in list(counts.items())[:MAX_COUNTS]:
            if _COUNT.fullmatch(k) and isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10 ** 12:
                self.counts[k] = v

    def fail(self, sentence: str) -> None:
        raise Failed(str(sentence)[:MAX_DID])


# ── inputs ───────────────────────────────────────────────────────────────────────────────────────
class File(dict):
    """One file of ctx.inputs["files"]: {path, name, mimeType, size, modified, id, account}, and its content. A file may
    be larger than the memory a run has: read it with open() or records(), not text()."""

    def __init__(self, about: dict, place: Path | None, sample: str | None = None):
        super().__init__(about)
        self._place, self._sample = place, sample

    def open(self):
        """Its bytes, as a file opened for reading (zipfile and csv take it too)."""
        return io.BytesIO(self._sample.encode("utf-8")) if self._place is None else self._place.open("rb")

    def text(self) -> str:
        with self.open() as f:
            return f.read().decode("utf-8", "replace")

    def records(self, key: str | None = None):
        """Each item of a JSON file's list, one at a time without holding the file in memory: the file's own list, or the
        list at `key` when the file is an object. An object read without a key is one record."""
        with self.open() as f:
            yield from _records(io.TextIOWrapper(f, encoding="utf-8-sig"), key)


def _records(f, key: str | None):
    decoder, buf, at, ended = json.JSONDecoder(), "", 0, False

    def more() -> None:
        nonlocal buf, at, ended
        chunk = f.read(max(1024 * 1024, len(buf) - at))      # doubling: one long record is not parsed over and over
        ended = not chunk
        buf, at = buf[at:] + chunk, 0

    def peek() -> str:
        nonlocal at
        while True:
            while at < len(buf) and buf[at] in " \t\r\n":
                at += 1
            if at < len(buf) or ended:
                return buf[at:at + 1]
            more()

    def value():
        nonlocal at
        peek()
        while True:
            try:
                got, end = decoder.raw_decode(buf, at)
                if end < len(buf) or ended:                  # a number at the very end may go on in the next chunk
                    at = end
                    return got
            except ValueError:
                if ended:
                    raise
            more()

    def take(ch: str) -> None:
        nonlocal at
        if peek() != ch:
            raise ValueError("not the JSON this file was read as")
        at += 1

    if peek() == "{":
        if key is None:
            yield value()
            return
        take("{")
        while peek() != "}":
            name = value()
            take(":")
            if name == key:
                break
            value()
            if peek() == ",":
                take(",")
        else:
            return
    take("[")
    while peek() != "]":
        yield value()
        if peek() != "]":
            take(",")


def _files(items, directory: Path, defn: dict) -> tuple[list[File], list[dict]]:
    """(the files with their content, the ones it gets only the name of: the description's `list`)."""
    if not isinstance(items, list) or not all(isinstance(x, dict) and isinstance(x.get("path"), str) for x in items):
        raise Failed("the files input is not a list of files.")
    account = next(e["files"]["account"] for e in defn["addon"]["inputs"] if "files" in e)
    got, listed = [], []
    for n, x in enumerate(items):
        sample = x.get("text") if isinstance(x.get("text"), str) else None
        about = {"id": str(n), "name": x["path"].rsplit("/", 1)[-1], "mimeType": "", "modified": "", "account": account,
                 "size": len((sample or "").encode("utf-8")), **{k: v for k, v in x.items() if k not in ("file", "text")}}
        if sample is None and "file" not in x:
            listed.append(about)
        else:
            got.append(File(about, None if sample is not None else directory / str(x["file"]), sample))
    return got, listed


def load_inputs(directory: Path, defn: dict) -> dict:
    """The inputs as `run(ctx)` reads them: ctx.inputs["slack"] a list of channels, ["vault"] {path: text},
    ["files"] a list of File, ["list"] the files it gets only {id, path, name, mimeType, size, modified, account} of, and `seen`, what is to be seen in it, once Suslik has looked, ["gmail"] a list of emails ({id, from, sender, to, cc, subject, date, at, text, attachments, account}). Each is /in/<name>.json (written by Suslik's reader, or a proof's sample); only the
    inputs the description names are read."""
    names = [k for e in defn["addon"].get("inputs", []) for k in e]
    got = {}
    for name in names:
        if name not in INPUTS:
            continue
        p = directory / f"{name}.json"
        try:
            got[name] = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            got[name] = {} if name == "vault" else []
        except (OSError, ValueError):
            raise Failed(f"the {name} input could not be read.") from None
        if name == "gmail" and not (isinstance(got[name], list) and all(isinstance(m, dict) for m in got[name])):
            raise Failed("the gmail input is not a list of emails.")
        if name == "files":
            got[name], got["list"] = _files(got[name], directory, defn)
    return got


# ── running it ───────────────────────────────────────────────────────────────────────────────────
def _module(path: str, name: str):
    here = str(Path(path).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module                 # so its tests can `import addon`
    spec.loader.exec_module(module)
    return module


def step(code: str, ctx: Context, *, trial: bool = False) -> None:
    """The add-on's run(ctx). What it raises other than Failed ends the run naming the exception's class and the line of
    addon.py; its message too in the `trial` (invented data), never in a run: it could carry what it read."""
    try:
        module = _module(code, "addon")
        module.run(ctx)
    except Failed:
        raise
    except (Exception, SystemExit) as e:
        raise Failed(f"the add-on stopped on an unexpected {_short(e) if trial else type(e).__name__}"
                     f"{_where_failed(e, code)}.") from None
    if not ctx.said:
        n = len(ctx.written)
        ctx.said = f"Wrote {n} note{'' if n == 1 else 's'}." if n else "Ran; nothing new."


def refuse_secret(ctx: Context, needles: tuple[str, ...]) -> None:
    """Fail the run when anything it asked to be written holds its key or the egress token."""
    texts = list(ctx.written.values()) + list(ctx.written) + ctx.messages + [ctx.said]
    if any(n and n in t for t in texts for n in needles):
        raise Failed("what the add-on made held its key, so nothing was written.")


def leave(outdir: Path, ctx: Context) -> None:
    """The run's results for Suslik's writers: the notes under /out/addon/, and /out/addon.json last (its presence
    means the run finished)."""
    base = outdir / "addon"
    writes = []
    for rel, text in sorted(ctx.written.items()):
        out.write_text(base / rel, text)
        writes.append({"path": rel, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                       "bytes": len(text.encode("utf-8"))})
    out.write_json(outdir / "addon.json", {"writes": writes, "messages": ctx.messages, "forwards": ctx.forwards,
                                           "did": ctx.said, "counts": ctx.counts})


def read_secret(stream, defn: dict) -> dict:
    """The key on stdin ({"token": …}) when the add-on takes one; an empty line otherwise."""
    line = stream.readline()
    if not any(a["kind"] == "token" for a in defn.get("auth", [])):
        return {}
    try:
        secret = json.loads(line) if line.strip() else {}
    except ValueError:
        raise Failed("the key on stdin is not one line of JSON.") from None
    if not isinstance(secret, dict) or not isinstance(secret.get("token", ""), str):
        raise Failed("the key on stdin is not a JSON object of text.")
    return {"token": secret["token"]} if secret.get("token") else {}


def run(args, defn: dict) -> tuple[int, str, dict]:
    """A scheduled run: (exit code, result, counts for status.json)."""
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    secret = read_secret(sys.stdin, defn)
    proxy_token = os.environ.pop("CX_PROXY_TOKEN", "")       # the add-on must not find it in its environment
    needles = tuple(v for v in (secret.get("token"), proxy_token) if v)
    client = None
    if defn.get("domains"):
        if not proxy:
            raise Failed("HTTPS_PROXY is not set; the engine never connects directly.")
        headers = {}
        client = Client(proxy=proxy, proxy_token=proxy_token, domains=defn["domains"], headers=headers,
                        title=defn["title"], cafile=os.environ.get("CX_CA_FILE") or None)
    proxy_token = None
    ctx = Context(defn, load_inputs(Path(args.inputs), defn), Path(args.state), secret=secret, client=client)
    secret = None
    try:
        step(args.addon, ctx)
    finally:
        requests = client.requests if client else 0
        ctx._client = client = None
        ctx._secret = {}
    refuse_secret(ctx, needles)
    leave(Path(args.out), ctx)
    return 0, "ok", {"requests": requests, "items": len(ctx.written), "episodes": 0, "ready": 0}


# ── the proof ────────────────────────────────────────────────────────────────────────────────────
def _short(e: BaseException) -> str:
    text = " ".join(str(e).split())[:200]
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def _where_failed(e: BaseException, test_file: str) -> str:
    """The line of the tests (or the add-on) the failure came from, by line number only."""
    for frame in reversed(traceback.extract_tb(e.__traceback__)):
        name = os.path.basename(frame.filename)
        if name in (os.path.basename(test_file), "addon.py"):
            return f" ({name} line {frame.lineno})"
    return ""


def proof(args, defn: dict) -> dict:
    """Its tests, each with a fresh context over the samples, then a dry run of run(ctx) on the samples. Nothing
    reaches the internet (no grant, no client) and nothing is written but /out/proof.json."""
    samples = Path(args.inputs)
    result = {"tests": {"passed": 0, "failed": 0, "names": [], "failure": ""},
              "dryRun": {"ok": False, "did": "", "files": [], "messages": 0, "why": ""}}
    t = result["tests"]

    def fresh() -> Context:
        state = Path(tempfile.mkdtemp())           # its own: what one test keeps is not there for the next, or the trial
        return Context(defn, load_inputs(samples, defn), state, secret={"token": "sample-key"}, client=None)

    sys.stdin = io.StringIO("")
    try:
        _module(args.addon, "addon")
        tests = _module(args.proof, "addon_test")
    except (Exception, SystemExit) as e:
        t["failure"] = f"the code could not be loaded: {_short(e)}{_where_failed(e, args.proof)}"
        return result
    names = [n for n in sorted(vars(tests)) if n.startswith("test_") and callable(getattr(tests, n))][:MAX_TESTS]
    if not names:
        t["failure"] = "addon_test.py has no test_ functions."
    for n in names:
        try:
            getattr(tests, n)(fresh())
            t["passed"] += 1
            t["names"].append(n)
        except (Exception, SystemExit) as e:
            t["failed"] += 1
            if not t["failure"]:
                t["failure"] = f"{n} failed: {_short(e)}{_where_failed(e, args.proof)}"
    d = result["dryRun"]
    ctx = fresh()
    try:
        step(args.addon, ctx, trial=True)
        refuse_secret(ctx, ("sample-key",))
        leave(Path(args.out), ctx)             # the trusted side lists the trial's notes from these files itself
        d.update(ok=True, did=ctx.said, files=sorted(ctx.written)[:5], messages=len(ctx.messages),
                 count=len(ctx.written), forwards=len(ctx.forwards))
        if ctx.messages:
            d["message"] = ctx.messages[0][:400]
    except Failed as e:
        d["why"] = e.sentence
    return result


def clear(outdir: Path) -> None:
    """What an earlier run left in /out (its notes, its report, a link it planted), removed before this run's code is
    even loaded. The trusted side walks /out without following links anyway; this keeps one run's leftovers from
    being read as the next run's."""
    for name in ("addon.json", "proof.json"):
        try:
            os.unlink(outdir / name)
        except FileNotFoundError:
            pass
    base = outdir / "addon"
    if base.is_symlink() or base.is_file():
        base.unlink()
    elif base.is_dir():
        for d, dirs, files in os.walk(base, topdown=False, followlinks=False):
            for f in files:
                os.unlink(os.path.join(d, f))
            for x in dirs:
                p = os.path.join(d, x)
                os.unlink(p) if os.path.islink(p) else os.rmdir(p)
        os.rmdir(base)


def main(args, defn: dict, counts) -> tuple[int, str]:
    """run.py's add-on branch: (exit code, result)."""
    clear(Path(args.out))
    if args.packages:
        sys.path.append(args.packages)         # last: a library never stands in for Python's own or the engine's
    if args.proof:
        out.write_json(Path(args.out) / "proof.json", proof(args, defn))
        return 0, "ok"
    code, result, numbers = run(args, defn)
    counts.requests, counts.items = numbers["requests"], numbers["items"]
    return code, result
