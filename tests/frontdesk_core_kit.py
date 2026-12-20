# SPDX-License-Identifier: AGPL-3.0-only
"""A desk-core under test: the kit's owner with every phase-2 component key, a Desk on a temporary circles directory,
a stand-in parser signed with desk-llm-proxy's key, a stand-in template renderer, an asker with a passkey, and the
release store written as the day signer would. Invented names, ids and keys only."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import sqlite3

import assertion as AS
import chains as CH
import compkey
import core_routes as R
import daysign as DS
import draftcheck as DC
import export as EX
import proto as P
import reader as RD
import sender as SND
from core_desk import Desk
from core_release import ReleaseStore
from fdhttp import HttpError
from frontdesk_kit import Owner

HOST = "ask.example.test"
COMPONENTS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check")
NOW = 1_800_000_000_000                       # 2027-01-15, an invented now


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def _write_key(d, component, priv):
    scalar = priv.private_numbers().private_value.to_bytes(32, "big").hex()
    CH.write_atomic(os.path.join(d, "keys", component, "key"), scalar.encode(), mode=0o600)


class _NoGraph:
    """The graph's Bolt session with no facts and no person nodes: desk-export writes empty quote manifests."""

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        return []


# the lines the app itself fills, each from the field beside it (suslik/docs/API.md, "A `line` or `text` the server
# returns is already filled, except these three"): (the object it is in, the placeholder, the field)
APP_FILLS = {("decided", "{time}", "slot_at"), ("invites", "{date}", "opened_at"), ("collapsed", "{person}", "person"),
             ("declined", "{person}", "person"), ("to_confirm", "{person}", "person")}
_FILLS = {"{time}": "slot_at", "{date}": "opened_at", "{person}": "person"}


def unfilled(x, where=None) -> list:
    """Every placeholder left in a worded field of an answer: (the object it is in, the placeholder, the field beside
    it that fills it, None when that field is missing or null). The words map, wording templates and what people wrote
    (cards, bodies) are not lines of the server's."""
    if isinstance(x, list):
        return [y for v in x for y in unfilled(v, where)]
    if not isinstance(x, dict):
        return []
    out = []
    for k, v in x.items():
        if k in ("line", "text", "title", "empty", "explainer", "send_now_line", "invite_refused", "error") \
                and isinstance(v, str):
            for ph in re.findall(r"{\w+}", v):
                f = _FILLS.get(ph)
                out.append((where, ph, f if f and x.get(f) is not None else None))
        elif k not in ("words", "wording", "card", "refusal", "partial", "body", "preview", "item"):
            out += unfilled(v, k)
    return out


DRAFT = {"kind": "answer", "text": "I'm busy on those days, my time.", "preview": "", "used": ["d1"], "missing": []}


class DraftModel:
    """The model's stand-in for the drafter: each of `answers` in turn, then `answer` (a dict), as structured output."""

    def __init__(self, answer=None):
        self.answer, self.answers, self.calls = answer or DRAFT, [], 0

    def __call__(self, body, timeout=None):
        self.calls += 1
        a = self.answers.pop(0) if self.answers else self.answer
        if isinstance(a, BaseException):
            raise a
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(a, ensure_ascii=False)}]}


class Kit:
    def __init__(self, tmp, parse=None, genesis_ms=NOW - 86400_000):
        self.dir = str(tmp / "circles")
        self.clock = Clock()
        self.owner = Owner(self.dir, components=COMPONENTS, now_ms=genesis_ms)
        self.owner.clock = self.clock     # the genesis a day back unless told; every envelope signed at the test's own time
        _write_key(self.dir, "desk-core", self.owner.comp_keys["desk-core"])
        self.parse = parse or {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-22"},
                                         "slot": None, "topic": None}], "about": "owner", "lang": "en"}
        self.llm_calls = []
        self.cred_id = "Y3JlZA"                    # the WebAuthn credential id the asker's assertions name
        # the day signer looks at check-in/hisdays/ every few seconds: here it answers a request at once, so a card
        # is drafted from its statement as soon as there is one (his_days_waits keeps the request unanswered). A desk
        # made again (a restart) gets the same (the setter below)
        self.his_days_waits = False
        self.flags_wait = False                    # True: the flag statement that run makes too is not there yet
        self.desk = Desk(self.dir, host=HOST, llm=self.llm, clock=self.clock, auto_answers=True)     # as no deployment
        self.router = R.owner_router(self.desk)
        self.gate = R.gate_router(self.desk)
        self.state = str(tmp / "state")
        self.ds_state = os.path.join(self.state, "ds")     # the day signer's own state: a harness with its own sets it
        self.accepted = {}
        for c in ("day-signer", "desk-export"):
            _write_key(self.dir, c, self.owner.comp_keys[c])
        RD.write_json(os.path.join(self.dir, "registry", "names.json"),
                      {"v": 1, "at": NOW, "owner": ["alex"], "others": [], "merged": {}})
        RD.write_json(os.path.join(self.dir, "defs", "defs.json"), {"v": 1, "contours": []})    # the gateway's, at its start
        os.makedirs(os.path.join(self.dir, "calendar"), exist_ok=True)                          # stack-init's
        if genesis_ms < NOW:
            self.gate_has_run()

    def gate_has_run(self):
        """desk-gate's marks, as one that has run since a set-up days ago keeps them."""
        st = self.owner.state()
        for c in ("approvers", "askers", "release"):
            RD.write_json(os.path.join(self.dir, "marks", "desk-gate", f"{c}.json"),
                          {"seq": st.seq(c), "head": st.heads[c]})

    def gate_looks(self):
        """desk-gate's look at the chains it keeps marks for (gate.Gate.view), with its own marks."""
        assert set(CH.check_marks(self.dir, "desk-gate", self.owner.state(), now_ms=self.clock(),
                                  chains=("approvers", "askers", "release")).values()) == {"ok"}

    # -- the parser stand-in: what desk-llm-proxy returns
    def llm(self, ask, signature):
        self.llm_calls.append((ask, signature))
        h = P.dhash(signature["frame"]) if signature.get("kind") == "peer" else P.ask_sha256(ask)
        kind = signature.get("kind")
        obj = {"v": 1, "k": "parse", "ask_sha256": h, "asker": signature.get("asker") if kind != "preview" else None,
               "cred_sha256": AS.cred_sha256(signature["cred_pub"]) if kind == "assertion" else None,
               "ask_lang": ask["lang"], "ask_tz": ask["tz"],
               "asked_at": signature["frame"]["at"] * 60_000 if kind == "peer" else signature["assertion"]["ts"]
               if kind == "assertion" else signature["signed"]["env"]["ts"], "parse": self.parse, "translations": [],
               "model": "stand-in", "at": self.clock()}
        return compkey.sign_obj(self.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", obj)

    # -- routes as the gateway calls them
    def call(self, method, path, body=None, query=None, router=None, headers=None):
        h, params, _ = (router or self.router).match(method, path)
        try:
            out = h({"method": method, "path": path, "params": params, "query": query or {}, "body": body,
                     "headers": headers or {}})
        except HttpError as e:
            out = e.status, e.body()
        left = [x for x in unfilled(out[1]) if x not in APP_FILLS]
        assert not left, f"{method} {path} answers a line with a placeholder nobody fills: {left}"
        return out

    def signed(self, op_leaves, content=None, key=None, **kw):
        st = self.owner.state()
        leaves = [self.owner.change(chain, op, obj, body, st=st) for chain, op, obj, body in op_leaves]
        s = self.owner.sign(op_leaves[0][1], leaves, key=key, **kw)
        if content:
            s["content"] = content
        for x in leaves:                            # the device key and the wraps go beside the signed envelope
            s.update(self.owner.beside.get(x["body"].get("wraps_sha256"), {}))
        return s

    # -- what desk-gate tells desk-core of an answer it stored
    def commitment(self, ask):
        """Which decision desk-core holds for the ask, as desk-gate names it in a notice."""
        d = self.desk.db.one("SELECT payload FROM decisions WHERE ask=?", ask)
        return json.loads(d["payload"])["C"] if d is not None else "0" * 64

    def notice(self, kind, ask, **more):
        """One notice of desk-gate's about the ask's answer: the decision desk-core holds now, or the `C` given."""
        return self.call("POST", "/v1/inbound", {"type": kind, "ask": ask, "C": self.commitment(ask), **more},
                         router=self.gate)

    def slot_drawn(self, ask, after_ms=20 * 60_000):
        """desk-gate drew a time for the answer: its notice, and that time."""
        at = self.clock() + after_ms
        s, out = self.notice("slot", ask, slot_at=at)
        assert s == 200 and out["state"] == "queued", out
        return at

    # -- an owner-written body, through the real draft-check
    def draft_check_ready(self):
        """draft-check's first start (its marks are missing, so it refuses), then the owner's heads.accept after it."""
        _write_key(self.dir, "draft-check", self.owner.comp_keys["draft-check"])
        with contextlib.suppress(RD.NotReady):
            self.draft_check()
        self.clock.t += 1
        st = self.owner.state()
        s, out = self.call("POST", "/v1/circles/changes", self.signed([
            ("release", "heads.accept", "heads.accept",
             {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}})], ts=self.clock()))
        assert s == 200, out

    def draft_check(self, driver=_NoGraph):
        """One run of the real draft-check job over an empty graph and vault; `driver=None`: the graph is down."""
        vault = os.path.join(os.path.dirname(self.dir), "vault")
        os.makedirs(vault, exist_ok=True)
        return DC.run(self.dir, driver() if driver else None, vault, self.clock())

    def ask_check(self, ask, text):
        s, out = self.call("POST", f"/v1/asks/{ask}/check",
                           {**self.text_signed("draft.check", P.dhash({"text": text})), "text": text})
        assert s == 200 and out["state"] == "checking", out

    def check_state(self, ask):
        s, out = self.call("GET", f"/v1/asks/{ask}/check")
        assert s == 200, out
        return out["state"], ((out["verdict"] or {}).get("obj") or {}).get("class")

    def text_signed(self, op, sha, key=None):
        leaf = {"t": "text", "salt": P.salt(), "sha256": sha}
        return self.owner.sign(op, [leaf], key=key)

    # -- a circle, a person, an invited and confirmed asker with a passkey
    def setup_person(self, person="pe_AAAAAAAA", circle="tc_AAAAAAAA", intents=None, asker="as_AAAAAAAA",
                     confirm=True):
        intents = intents if intents is not None else {"availability": "free_busy_day"}
        if self.owner.state().versions.get(("release", "owner.name"), 0) == 0:
            s, out = self.call("POST", "/v1/circles/changes", self.signed([
                ("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})]))
            assert s == 200, out
        h, row = CH.content_row("Inner circle")
        s, out = self.call("POST", "/v1/trust-circles", self.signed([
            ("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
            ("release", "policy.set", f"policy:{circle}", {"circle": circle, "contours": [], "intents": intents,
                                                           "trip_lead_days": 3, "quotes_auto": False}),
        ], content={h: P.dcbor_decode(row)}))
        assert s == 200, out
        h, row = CH.content_row("Dana Example")
        s, out = self.call("POST", "/v1/circles/people", self.signed([
            ("changes", "person.name", f"person:{person}", {"person": person, "name_sha": h}),
            ("release", "circle.members", f"members:{circle}", {"circle": circle, "people": [person]}),
        ], content={h: P.dcbor_decode(row)}))
        assert s == 200, out
        token = os.urandom(16)
        s, out = self.call("POST", "/v1/askers/invites", self.signed([
            ("askers", "asker.invite", asker, {"asker": asker, "person": person,
                                               "token_sha256": P.hx(token), "expires_at": NOW + 7 * 86400_000,
                                               "fingerprint": self.owner.state().fingerprint})]))
        assert s == 200, out
        self.cred = P.new_key()
        self.cred_pub = P.pub_of(self.cred)
        s, out = self.call("POST", "/v1/inbound", {"type": "register", "asker": asker, "cred": "Y3JlZA",
                                                   "cred_pub": self.cred_pub}, router=self.gate)
        assert s == 200, out
        sha = AS.cred_sha256(self.cred_pub)
        nonce = P.b64u(os.urandom(8))
        s, out = self.call("POST", f"/v1/askers/{asker}/nonce", self.signed([
            ("askers", "asker.pending", asker, {"asker": asker, "cred_sha256": sha})]))
        assert s == 200, out
        s, out = self.call("POST", f"/v1/askers/{asker}/nonce", self.signed([
            ("askers", "asker.nonce", asker, {"asker": asker, "cred_sha256": sha, "nonce": nonce,
                                              "ts": self.clock()})]))
        assert s == 200, out
        if confirm:
            s, out = self.call("POST", f"/v1/askers/{asker}/confirm", self.signed([
                ("askers", "asker.confirm", asker, {"asker": asker, "cred_sha256": sha})]))
            assert s == 200, out
        self.person, self.asker, self.circle = person, asker, circle
        return person

    def ask(self, text="Is Alex free on the 21st?", owner_only=False, ts=None, ask_id=None, tamper=None,
            tz="Europe/Lisbon", lang="en"):
        ask = {"text": text, "owner_only": owner_only, "lang": lang, "tz": tz}
        a = AS.make(self.cred, ask, HOST, P.b64u(os.urandom(16)), ts or self.clock(), cred=self.cred_id)
        sent = dict(ask)
        if tamper:
            sent.update(tamper)
        ask_id = ask_id or ("ak_" + "".join(P.B32[b % 32] for b in os.urandom(16)))
        s, out = self.call("POST", "/v1/inbound", {"type": "ask", "ask_id": ask_id, "asker": self.asker,
                                                   "ask": sent, "assertion": a, "received_at": self.clock()},
                           router=self.gate)
        return ask_id, s, out

    # -- the release store, written by the real writers (frontdesk/daysign.py, frontdesk/export.py) so it cannot drift
    CAL = "cal-mine@example.test"

    home_zone = "UTC"

    def _calendar(self, busy: list, until: str, at: int, labelled_by: str = "owner") -> None:
        """The owner's calendar as scripts/calendar-export.py writes it, classified and looked at: an event of his own
        over the morning and afternoon of each busy day (busy, but no run of fully busy days for the flag rule)."""
        evs = [{"account": "personal", "calendar_id": self.CAL, "id": f"ev-{d}", "uid": f"ev-{d}", "start": f"{d}T08:00:00Z",
                "end": f"{d}T18:00:00Z", "all_day": False,
                "status": "confirmed", "organizer_self": True, "event_type": "default", "transparency": "opaque",
                "self_response": "accepted", "updated": "1", "assistant": False, "others": 0,
                "summary": "Invented event", "location": "", "time_zone": "UTC"} for d in busy]
        d = os.path.join(self.dir, "calendar")
        RD.write_json(os.path.join(d, "calendars.json"), {
            "calendars": [{"account": "personal", "id": self.CAL, "name": "Mine", "access_role": "owner",
                           "primary": True}],                    # his own: no one asks whose it is
            "fetched_at": at, "until": until})
        CH.write_atomic(os.path.join(d, "events.jsonl"), "".join(json.dumps(e) + "\n" for e in evs).encode())
        st = self.owner.state()
        ch = DS.changes_state(st, self.dir)
        if not ch.get("home"):
            self.owner.commit("changes", "home.set", "home", {"sha": self._content(json.dumps({"tz": self.home_zone,
                                                                                                 "days": {}}))})
        # contour-label's snapshot: the owner himself put each event in an open contour, so no pattern holds back
        # an automatic answer (daysign.model_labelled)
        if "ct_open" not in SND.release_state(self.owner.state()).contours:
            self.owner.commit("release", "contours.set", "contours", {"contours": [
                {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
                 "deleted": False}]})
        path = os.path.join(self.dir, "labels", "labels.db")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE IF NOT EXISTS label(kind TEXT, key TEXT, contours TEXT, conf REAL, "
                   "mentions_others INTEGER, by TEXT)")
        db.execute("DELETE FROM label")
        db.executemany("INSERT INTO label VALUES('event', ?, '[\"ct_open\"]', 1.0, 0, ?)",
                       [(e["id"], labelled_by) for e in evs])
        db.commit()
        db.close()

    def _content(self, text: str) -> str:
        raw = P.dcbor({"salt": P.b64u(os.urandom(16)), "text": text})
        h = P.hx(raw)
        CH.write_atomic(os.path.join(self.dir, "log", "content", f"{h}.cbor"), raw)
        return h

    def _accept_heads(self) -> None:
        """A first run finds no marks; the owner's app signs the current heads once (PROTOCOL.md §4), after the
        readers found them missing. The clock moves to it: desk-core takes no change signed before it."""
        st = self.owner.state()
        self.clock.t = max(self.clock.t, self._restored_at() + 1)
        self.owner.commit("release", "heads.accept", "heads.accept",
                          {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}}, ts=self.clock())

    def _restored_at(self) -> int:
        """When the first reader found its marks missing (marks/<reader>/restored.json), or 0."""
        at = 0
        for name in ("day-signer", "desk-export"):
            try:
                with open(os.path.join(self.dir, "marks", name, "restored.json"), encoding="utf-8") as f:
                    at = max(at, int(json.load(f)["at"]))
            except FileNotFoundError:
                pass
        return at

    def release_run(self, at: int | None = None) -> None:
        """One day-signer run and one desk-export run at `at` (default now), as their timers start them."""
        at = at or self.clock()
        for name, run in (("day-signer", lambda: DS.run(self.dir, at, state_dir=self.ds_state)),
                          ("desk-export", lambda: EX.run(self.dir, _NoGraph(), at,
                                                         state_dir=os.path.join(self.state, "ex")))):
            try:
                run()
            except RD.NotReady:
                if os.path.exists(os.path.join(self.dir, "marks", name, "restored.json")) and \
                        not self.accepted.get(name):
                    self._accept_heads()
                    self.accepted[name] = True
                    run()
                else:
                    raise

    @property
    def desk(self):
        return self._desk

    @desk.setter
    def desk(self, desk):
        self._desk = desk
        if desk.his_statement != self._his_statement_at_once:
            self._his_statement = desk.his_statement
            desk.his_statement = self._his_statement_at_once

    def _his_statement_at_once(self, store, r, o, signed_parse):
        s = self._his_statement(store, r, o, signed_parse)
        if s is not None or signed_parse is None or self.his_days_waits:
            return s
        flags = os.path.join(self.dir, "days", "flags")
        had = set(os.listdir(flags)) if os.path.isdir(flags) else set()
        try:
            DS.run(self.dir, self.clock(), state_dir=self.ds_state)
        except RD.NotReady:
            return None                           # no rows yet: the card waits for them in any case
        if self.flags_wait:
            for name in set(os.listdir(flags)) - had:
                os.remove(os.path.join(flags, name))
        return self._his_statement(ReleaseStore(self.dir, self.desk.state().components, self.clock()), r, o,
                                   signed_parse)

    def days(self, person, start, n, state="busy", at=None, labelled_by="owner"):
        """The owner's calendar busy (state "busy") or empty ("free") from start for n days, then a
        real run: rows from today (the manifest's `from`) to start + n - 1 for every person in a circle."""
        at = at or self.clock()
        d0 = dt.date.fromisoformat(start)
        busy = [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)] if state == "busy" else []
        self._calendar(busy, (d0 + dt.timedelta(days=n - 1)).isoformat(), at, labelled_by)
        self.release_run(at)

    def quote(self, text, circle=None):
        """A statement the owner marked for the circle, in an open contour its policy allows; desk-export exports it."""
        circle = circle or self.circle
        sha = self._content(text)
        if "ct_open" not in SND.release_state(self.owner.state()).contours:
            self.owner.commit("release", "contours.set", "contours", {"contours": [
                {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
                 "deleted": False}]})
        pol = SND.release_state(self.owner.state()).policies[circle]
        if "ct_open" not in pol["contours"]:
            self.owner.commit("release", "policy.set", f"policy:{circle}", {
                "circle": circle, "contours": pol["contours"] + ["ct_open"], "intents": pol["intents"],
                "trip_lead_days": pol["trip_lead_days"], "quotes_auto": pol["quotes_auto"]})
        self.owner.commit("release", "statement.mark", f"statement:st_{sha[:8]}", {
            "sha": sha, "contours": ["ct_open"], "receivers": {"circles": [circle], "people": []}})

    def budget(self, scope, **limits):
        self.owner.commit("release", "budgets.set", f"budgets:{scope}", {"scope": scope, **limits})

    def cosign(self, mutate=None):
        """The day signer's half of each automatic answer waiting in check-in/auto/ (§12): it signs desk-core's bind
        object as it is (or as `mutate` returns it) under kind "bind" into days/auto/, and desk-core collects it."""
        import core_sched as S
        d = os.path.join(self.dir, "check-in", "auto")
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                entry = json.load(f)
            assert set(entry) == {"item", "bind"}, sorted(entry)     # the day signer refuses any other key (§10)
            obj = entry["bind"]["obj"]
            obj = mutate(obj) if mutate else obj
            CH.write_atomic(os.path.join(self.dir, "days", "auto", n), json.dumps(
                compkey.sign_obj(self.owner.comp_keys["day-signer"], "day-signer", "bind", obj)).encode())
        S.collect_cosigns(self.desk, self.clock())

    # -- Suslik's draft, and what lets it go by itself (an automatic circle)
    def drafting(self, answer=None):
        """The drafter through the real desk-llm-proxy, its model a stand-in that writes `answer` (DRAFT by default:
        an answer citing the first fact given), or each of `self.model.answers` in turn."""
        import llmproxy as LP
        from core_desk import NoReading
        _write_key(self.dir, "desk-llm-proxy", self.owner.comp_keys["desk-llm-proxy"])
        self.model = DraftModel(answer)
        proxy = LP.Proxy(self.dir, HOST, self.model, os.path.join(self.state, "proxy"), clock=self.clock)

        def drafter(ask, sig, rows, manifest, hisdays, parse=None):
            try:
                return proxy.draft({"text_obj": ask, "signature": sig, "rows": rows, "manifest": manifest,
                                    "hisdays": hisdays, "parse": parse})
            except LP.Refused as e:
                raise NoReading(e.code, final=e.code != "provider") from e
        self.desk.drafter = drafter
        return proxy

    def auto_ready(self, ask_id, verdict="proceed"):
        """Suslik's draft for the ask written now, and draft-check's verdict over its text as desk-core asks for it
        for an automatic circle (check-in/<ask>.auto.json, core_sched.auto_checks). Returns the draft's text."""
        import core_sched as S
        if self.desk.drafter is None:
            self.drafting()
        self.desk.suggest(ask_id)
        o = self.desk.read_open(ask_id)
        sug = o.get("suggestion") or {}
        if sug.get("state") != "ready":
            return None                       # held, over budget, or the model wrote no answer: nothing to check
        r = self.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id)
        S._request_auto_check(self.desk, r, sug["signed"], "en")
        text = sug["signed"]["obj"]["text"]
        if verdict is not None:
            self.auto_verdict(ask_id, text, verdict)
        return text

    def auto_verdict(self, ask_id, text, cls="proceed"):
        """draft-check's verdict over a draft desk-core asked about (its own key, as the job writes it), and desk-core's
        next look at the ask (core_sched.auto_now, as its tick takes): from now its card says whether it goes."""
        import core_sched as S
        obj = {"v": 1, "k": "verdict", "body_sha256": P.dhash({"text": text}), "class": cls, "detail": "",
               "at": self.clock()}
        CH.write_atomic(os.path.join(self.dir, "check-out", f"{ask_id}.auto.json"), json.dumps(
            compkey.sign_obj(self.owner.comp_keys["draft-check"], "draft-check", "verdict", obj)).encode())
        r, lc = self.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id), self.desk.load_card(ask_id)
        o = self.desk.read_open(ask_id) if lc is not None else None
        if r is not None and o is not None and r["state"] == "open":
            S.auto_now(self.desk, r, lc[0], o)

    def flag(self, person, rng, at=None):
        """desk-core's flag request for a range, and the day signer's next run answering it (`flag`, `auto`)."""
        CH.write_atomic(os.path.join(self.dir, "check-in", "flags", f"{person}_{rng['from']}_{rng['to']}"), b"")
        self.release_run(at)

    def card(self, ask_id):
        card, _, sha = self.desk.load_card(ask_id)
        return card, sha

    def decision_leaves(self, ask_id, kind="template", body_text=None, preview_text=None, extra=None):
        card, sha = self.card(ask_id)
        to = {"channel": "link", "asker": card["asker"], "person": card["person"]}
        body_text = body_text if body_text is not None else card["body"]["text"]
        preview_text = preview_text if preview_text is not None else card["body"]["preview"]
        bsha = P.dhash({"text": body_text})
        page = {"t": "decision.page", "salt": P.salt(), "ask": ask_id, "ask_sha256": card["question"]["ask_sha256"],
                "body_sha256": bsha, "to": to, "heads_approvers": self.owner.state().heads["approvers"]}
        sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_id,
                  "ask_sha256": card["question"]["ask_sha256"], "do": "send", "kind": kind, "card_sha256": sha,
                  "to": to, "body_sha256": bsha, "preview_sha256": P.dhash({"text": preview_text}),
                  "page_leaf": P.leaf_hash(page).hex()}
        sender.update(extra or {})
        return [page, sender]

    def decide(self, leaves, key=None, **kw):
        op = kw.pop("op", None) or (P.DECIDE_ONE if sum(x["t"] == "decision.sender" for x in leaves) == 1
                                    else P.DECIDE_BATCH)
        s = self.owner.sign(op, leaves, key=key, **kw)
        return self.call("POST", "/v1/asks/decisions", s), s
