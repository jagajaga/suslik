# SPDX-License-Identifier: AGPL-3.0-only
"""draft-check (docs/CIRCLES.md §7.6): owner-written bodies are checked by code, not a model.

desk-core writes `check-in/<ask>.json` = {signed: {env, leaves, sig}, text, lang, owner_lang, asker_lang, ask, at}; the
envelope is the owner's, op `draft.check`, with one `text` leaf whose sha256 is the body's `body_sha256`
(PROTOCOL.md §13). draft-check:

- **accepts only** texts an approver signed (valid at the head he signed against and now), or the text of a written
  answer desk-llm-proxy signed (`draft`, `kind: "answer"`: the one an automatic circle sends if the owner does not
  answer first, which desk-core asks about as `check-in/<ask>.auto.json`), so desk-core cannot use it to look
  anything up: anything else gets no verdict at all;
- **detects other people** by the registry's folded names and the graph's person nodes (frontdesk/desk_people.py);
- **scores overlap** with the owner's own data: the body's word 3-grams that hold at least two rare words (words not
  common in his notes, by graph-tools/lexicon.py's CorpusStats, so no word list) are looked up in his labelled facts,
  his vault notes and his calendar entries. An item sharing at least TOUCH_MIN such 3-grams is touched;
- **signs a verdict** `{v, k: "verdict", body_sha256, class, detail, at}` to `check-out/<ask>.json`: `held` when the
  body names someone else or touches a never_out or unsorted item, `failed` when the check cannot run (the body is not
  in canonical form, no registry snapshot), else `proceed`. `detail` (which contours, which names, how many items) is
  sealed to the owner's audit key; the overlapping text itself is never returned or kept. An ask has one verdict file,
  so a request is skipped only when the verdict there answers it (`answered`): an edited text, or the same one asked
  for again, is checked afresh. The file takes its request's mtime, so scripts/circles-jobs.sh starts a run only for a
  request whose verdict has another, and reads neither.

The threshold is stated, not tuned per call: TOUCH_MIN 3-grams of RARE_IN_GRAM rare words. Its false-hold rate is
measured on the owner's own sent answers (tests/test_frontdesk_draftcheck.py measures it on an invented corpus).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys

import canonical as CN
import chains as CH
import compkey
import desk_digest as DG
import desk_people as PE
import job_status as JS
import proto as P
import reader as RD

NAME = "draft-check"
GRAM = 3
RARE_IN_GRAM = 2
TOUCH_MIN = 1
MIN_LETTERS = 3
MAX_NOTES = 50_000
_WORD = re.compile(r"[^\W\d_][\w'’\-]*")
_SAFE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


# ------------------------------------------------------------------------------------------------ the signature

def answered(path: str, text: str, at: int, pub: str) -> bool:
    """Whether the verdict at `path` answers this very request: this draft-check signed it, over this text, and not
    before desk-core wrote the request (`at`)."""
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        obj = v["obj"]
        return bool(P.component_verify(pub, NAME, "verdict", obj, v["sig"])) and \
            obj["body_sha256"] == CN.body_sha256(text) and obj["at"] >= at
    except (OSError, ValueError, KeyError, TypeError):
        return False


def accepted(signed: dict, text: str, st: CH.State) -> bool:
    """Only a text the owner signed with op draft.check: one text leaf over exactly this body's hash."""
    try:
        env, leaves, sig = signed["env"], signed["leaves"], signed["sig"]
        P.check_env(env)
        if env["op"] != "draft.check" or len(leaves) != 1:
            return False
        item = leaves[0]
        leaf = item["leaf"]
        if leaf.get("t") != "text" or set(leaf) != {"t", "salt", "sha256"} or leaf["sha256"] != CN.body_sha256(text):
            return False
        pos = st.positions["approvers"].get(env["heads"]["approvers"])
        if pos is None or not st.key_valid(env["key"], pos) or not st.key_valid(env["key"]):
            return False
        return P.verify_leaf(env, leaf, item["index"], item["path"], sig, st.approvers[env["key"]].pub)
    except (KeyError, TypeError, P.ProtoError):
        return False


def drafted(draft, text: str, st: CH.State) -> bool:
    """Or a written answer desk-llm-proxy signed (frontdesk/draft_schema.py), under its key in the approver chain,
    whose text is exactly this body: desk-core cannot make one say what it likes, only ask about Suslik's own words."""
    try:
        pub = st.components.get("desk-llm-proxy")
        if not pub or not isinstance(draft, dict) or not compkey.verify_obj(draft, "desk-llm-proxy", "draft", pub):
            return False
        o = draft["obj"]
        return o.get("v") == P.VERSION and o.get("k") == "draft" and o.get("kind") == "answer" and o.get("text") == text
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


# ------------------------------------------------------------------------------------------------ overlap

class Corpus:
    """The owner's items to compare against: (kind, key, text). Facts come from the graph, notes from the vault,
    entries from the calendar fetch; labels say which contours each carries."""

    def __init__(self, items: list[tuple[str, str, str]], stats=None):
        self.items = items
        self.stats = stats
        self.low = [(k, key, " ".join(w.casefold() for w in _WORD.findall(t))) for k, key, t in items]

    def rare(self, word: str) -> bool:
        if len(word) < MIN_LETTERS:
            return False
        return not (self.stats is not None and self.stats.common(word))

    def grams(self, text: str) -> list[str]:
        words = [w.casefold() for w in _WORD.findall(text)]
        out = []
        for i in range(len(words) - GRAM + 1):
            g = words[i:i + GRAM]
            if sum(1 for w in g if self.rare(w)) >= RARE_IN_GRAM:
                out.append(" ".join(g))
        return out

    def touched(self, text: str) -> list[tuple[str, str]]:
        grams = set(self.grams(text))
        if not grams:
            return []
        out = []
        for kind, key, low in self.low:
            padded = f" {low} "
            if sum(1 for g in grams if f" {g} " in padded) >= TOUCH_MIN:
                out.append((kind, key))
        return out


def load_labels(circles_dir: str) -> dict:
    """(kind, key) -> {contours, conf, mentions_others}; a vault note's units are gathered under its path."""
    path = os.path.join(circles_dir, "labels", "labels.db")
    out: dict = {}
    if not os.path.exists(path):
        return out
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        db.execute("PRAGMA trusted_schema=OFF")
        for kind, key, contours, conf, mo in db.execute(
                "SELECT kind, key, contours, conf, mentions_others FROM label"):
            try:
                cs = json.loads(contours or "[]")
            except ValueError:
                cs = []
            if kind == "unit":
                kind, key = "note", key.split("#", 1)[0]
                prev = out.get((kind, key))
                if prev:
                    prev["contours"] = sorted(set(prev["contours"]) | set(cs))
                    prev["mentions_others"] = prev["mentions_others"] or bool(mo)
                    prev["conf"] = min(prev["conf"] if prev["conf"] is not None else 1.0, conf if conf is not None
                                       else 1.0)
                    continue
            out[(kind, key)] = {"contours": cs, "conf": conf, "mentions_others": bool(mo)}
        db.close()
    except sqlite3.Error:
        return {}
    return out


def vault_notes(vault: str | None) -> list[tuple[str, str, str]]:
    if not vault or not os.path.isdir(vault):
        return []
    out = []
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in files:
            if n.endswith(".md") and len(out) < MAX_NOTES:
                p = os.path.join(root, n)
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        out.append(("note", os.path.relpath(p, vault), f.read(200_000)))
                except OSError:
                    continue
    return out


def calendar_entries(circles_dir: str) -> list[tuple[str, str, str]]:
    out = []
    try:
        with open(os.path.join(circles_dir, "calendar", "events.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                text = " ".join(str(e.get(k) or "") for k in ("summary", "location"))
                if text.strip():
                    out.append(("event", str(e.get("id")), text))
    except FileNotFoundError:
        pass
    return out


def graph_facts(driver) -> list[tuple[str, str, str]]:
    if driver is None:
        return []
    with driver.session() as s:
        return [("edge", r["uuid"], r["fact"] or "") for r in
                s.run("MATCH ()-[e:RELATES_TO]->() WHERE e.fact IS NOT NULL RETURN e.uuid AS uuid, e.fact AS fact")]


# ------------------------------------------------------------------------------------------------ the verdict

def verdict(text: str, langs: tuple, check: PE.PersonCheck | None, corpus: Corpus, labels: dict,
            contours: dict, missing: str | None = None) -> tuple[str, dict]:
    """(class, detail). detail is sealed before it leaves; it holds ids and folded names, never the overlap. Without
    the data it compares against (`missing`: the graph, the vault or the calendar) it cannot say a body is clean: `failed`."""
    if missing:
        return "failed", {"reason": missing}
    try:
        if CN.canonical(text, langs) != text:
            return "failed", {"reason": "not_canonical"}
    except CN.Refused as e:
        return "failed", {"reason": f"canonical_{e.code}"}
    if check is None:
        return "failed", {"reason": "no_registry"}
    names = check.which(text)
    touched = corpus.touched(text)
    hit_contours, hidden = set(), 0
    for kind, key in touched:
        lab = labels.get((kind, key))
        cs = (lab or {}).get("contours") or []
        bad = lab is None or not cs or lab.get("mentions_others") or (lab.get("conf") is not None and
                                                                       lab["conf"] < 0.7)
        for c in cs:
            d = contours.get(c)
            if d is None or d.get("deleted") or d.get("never_out"):
                bad = True
            hit_contours.add(c)
        hidden += bool(bad)
    detail = {"names": names, "contours": sorted(hit_contours), "touched": len(touched), "hidden": hidden}
    return ("held" if names or hidden else "proceed"), detail


def run(circles_dir: str, driver=None, vault: str | None = None, now: int | None = None, stats=None) -> dict:
    import sender as S
    fixed, now = now is not None, now or RD.now_ms()
    priv = compkey.load_or_make(circles_dir, NAME)
    st = RD.open_logs(circles_dir, NAME, now)
    if st.components.get(NAME) != P.pub_of(priv):
        raise RD.NotReady("draft-check's key is not enrolled")
    rel = S.release_state(st)
    missing = None if driver is not None else "no_graph"
    if not vault or not os.path.isdir(vault):
        missing = missing or "no_vault"
    if not os.path.isdir(os.path.join(circles_dir, "calendar")):       # made at every install, empty until a fetch
        missing = missing or "no_calendar"
    try:
        registry = PE.load_registry(circles_dir)
        others, owner = PE.graph_person_names(driver) if driver is not None else (set(), set())
        check = PE.PersonCheck(registry, others, owner)
    except PE.NoSnapshot:
        check = None
    except Exception:                    # noqa: BLE001 - the graph is down or refused: nothing is clean without it
        check, missing = None, missing or "no_graph"
    inbox = os.path.join(circles_dir, "check-in")
    names = sorted(n for n in os.listdir(inbox) if n.endswith(".json")) if os.path.isdir(inbox) else []
    todo = []
    for n in names:
        ask = n[:-5]
        if not _SAFE.match(ask):
            continue
        try:
            with open(os.path.join(inbox, n), encoding="utf-8") as f:
                stamp = os.fstat(f.fileno()).st_mtime_ns
                req = json.load(f)
            text, at = req["text"], int(req.get("at") or 0)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if not isinstance(text, str) or answered(os.path.join(circles_dir, "check-out", n), text, at, P.pub_of(priv)):
            continue
        if accepted(req.get("signed") or {}, text, st) or drafted(req.get("draft"), text, st):
            todo.append((ask, req, text, stamp))
    read_at = now if fixed else RD.now_ms()      # the verdicts' time: after the requests were read, never before one
    if not todo:
        RD.sign_mark(circles_dir, NAME, priv, st, now)
        return {"checked": 0, "skipped": len(names)}
    try:
        facts = graph_facts(driver)
    except Exception:                    # noqa: BLE001 - as above
        facts, missing = [], missing or "no_graph"
    corpus = Corpus(facts + vault_notes(vault) + calendar_entries(circles_dir), stats)
    labels = load_labels(circles_dir)
    pub = DG.audit_pub(st, now)
    for ask, req, text, stamp in todo:
        langs = tuple(x for x in (req.get("owner_lang"), req.get("asker_lang"), req.get("lang")) if isinstance(x, str))
        cls, detail = verdict(text, langs, check, corpus, labels, rel.contours, missing)
        obj = {"v": P.VERSION, "k": "verdict", "body_sha256": CN.body_sha256(text), "class": cls,
               "detail": P.seal(pub, "verdict", P.dcbor(detail)), "at": read_at}
        out = os.path.join(circles_dir, "check-out", f"{ask}.json")
        RD.write_json(out, compkey.sign_obj(priv, NAME, "verdict", obj))
        os.utime(out, ns=(stamp, stamp))
    RD.sign_mark(circles_dir, NAME, priv, st, now)
    return {"checked": len(todo), "skipped": len(names) - len(todo)}


def look(circles_dir: str, now: int | None = None) -> None:
    """Read the logs once and keep the marks, with no text to check: a reader's first look after the set-up must not
    wait for the owner's first text (chains.check_marks)."""
    RD.open_logs(circles_dir, NAME, now or RD.now_ms())


def _stats(vault: str | None):
    """graph-tools/lexicon.py's CorpusStats over the vault (copied into the image beside this module)."""
    if not vault:
        return None
    try:
        import lexicon
    except ModuleNotFoundError:
        here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "graph-tools")
        sys.path.insert(0, here)
        try:
            import lexicon
        except ModuleNotFoundError:
            return None
    from pathlib import Path
    s = lexicon.CorpusStats(Path(vault))
    s.build()
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="draftcheck", description="draft-check: sign verdicts on owner-written bodies.")
    ap.add_argument("--circles", default=os.environ.get("CIRCLES_DIR", "/circles"))
    ap.add_argument("--vault", default=os.environ.get("VAULT_DIR", "/vault"))
    ap.add_argument("--look", action="store_true", help="only read the logs and keep the marks")
    a = ap.parse_args(argv)
    if a.look:
        try:
            look(a.circles)
        except RD.NotReady as e:
            print(f"draft-check: {e}")
            return JS.WAITING
        return 0
    driver = RD.graph_driver()
    try:
        r = run(a.circles, driver, a.vault, stats=_stats(a.vault))
    except RD.NotReady as e:
        print(f"draft-check: nothing signed: {e}")
        return JS.WAITING
    finally:
        if driver is not None:
            driver.close()
    print(f"draft-check: {r['checked']} verdicts, {r['skipped']} not accepted or done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
