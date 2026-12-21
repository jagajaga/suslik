# SPDX-License-Identifier: AGPL-3.0-only
"""The real day signer inside the asker page's stand (tests/asker-page/stand.py, control `cosig`): the owner's
calendar, circle and policy as the day signer reads them, its own signed rows, flag statement and head
(frontdesk/daysign.py `run`), and its co-signature over desk-core's bind (`cosign`, through the senders'
`cosign_check`), so the automatic answer a compromised desk-gate tampers with carries the cosig the real service
wrote, not one a test signed for it. Invented calendar, people and keys only.

The co-signing service is #147's (feat/circles-auto-cosign, 5784b2a7). Until this branch carries it, `require` raises
and the leg fails, never skips; it was checked against #147's daysign.py, sender.py and release_world.py merged
three-way over this branch (base 17769019), which keeps the committed forms of #140."""
import datetime as dt
import json
import os
import time

import chains as CH
import compkey
import daysign as DS
import draft_schema as DSC
import proto as P
import reader as RD
import sender as S

CIRCLE, PERSON, ASKER = "ci_friends", "pe_dana", "as_dana"
CAL = "cal-mine@example.test"
NEEDS = "the day signer's co-signing service (frontdesk/daysign.py `cosign`, sender.py `cosign_check`; #147)"


def require() -> None:
    if not hasattr(DS, "cosign") or not hasattr(S, "cosign_check"):
        raise RuntimeError(f"the real-cosig leg needs {NEEDS}, which this branch does not carry yet")


class RealDay:
    """The day signer of the stand's owner (gate_kit.World `w`), with his switch `switch` (a record hash) on."""

    def __init__(self, w, switch: str):
        require()
        self.w, self.switch, self.n = w, switch, 0
        self.dir = w.circles
        self.state_dir = os.path.join(w.tmp, "day-signer")
        kpath, _ = compkey.key_paths(self.dir, "day-signer")         # the key the genesis enrolled for it
        CH.write_atomic(kpath, w.owner.comp_keys["day-signer"].private_numbers().private_value.to_bytes(32, "big")
                        .hex().encode(), mode=0o600)
        o = w.owner
        o.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
             "deleted": False}]})
        o.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
            "intents": {"availability": "free_busy_day"}})
        o.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        o.commit("changes", "home.set", "home", {"sha": self._content(json.dumps({"tz": "UTC", "days": {}}))})
        o.commit("changes", "calendar.classify", "calendar", {"calendar": DS.calendar_hash(CAL), "class": "mine"})
        o.commit("changes", "calendar.seen", "seen", {"items": []})
        self.approved = None
        # its first start: no marks yet, so it waits for the owner to sign the heads after that moment (§4)
        now = int(w.clock.t * 1000)
        try:
            RD.open_logs(self.dir, "day-signer", now)
        except RD.NotReady:
            st = o.state()
            o.commit("release", "heads.accept", "heads", {"heads": dict(st.heads),
                                                         "seqs": {c: st.seq(c) for c in P.CHAINS}},
                     ts=max(now + 1, int(time.time() * 1000)))
            RD.open_logs(self.dir, "day-signer", now)

    def _content(self, text: str) -> str:
        raw = P.dcbor({"salt": P.salt(), "text": text})
        h = P.hx(raw)
        CH.write_atomic(os.path.join(self.dir, "log", "content", f"{h}.cbor"), raw)
        return h

    def _days(self, *parts):
        with open(os.path.join(self.dir, "days", *parts), encoding="utf-8") as f:
            return json.load(f)

    def answer(self, ask_id: str, slot_at: int, text: str | None = None) -> tuple[dict, str]:
        """The automatic answer to the gate's stored ask `ask_id` as desk-core hands it over: Suslik's written answer
        (never a template), desk-llm-proxy's draft written from the day signer's own rows and draft-check's verdict
        over its text, desk-core's bind, and the cosig `cosign` wrote. Each ask asks about its own day, and its text
        says so, unless `text` is given. Returns (item, body)."""
        w = self.w
        now = int(w.clock.t * 1000)
        asker, cred, h, ask, received = w.gate.store.one(
            "SELECT asker, cred, ask_sha256, ask, received FROM asks WHERE id=?", (ask_id,))
        ask = json.loads(ask)
        self.n += 1
        today = dt.datetime.fromtimestamp(now / 1000, dt.timezone.utc).date()
        day = (today + dt.timedelta(days=self.n)).isoformat()
        cal = os.path.join(self.dir, "calendar")
        RD.write_json(os.path.join(cal, "calendars.json"), {
            "calendars": [{"account": "personal", "id": CAL, "name": "Mine", "access_role": "owner"}],
            "fetched_at": now, "until": (today + dt.timedelta(days=60)).isoformat()})
        CH.write_atomic(os.path.join(cal, "events.jsonl"), b"")
        os.makedirs(os.path.join(self.dir, "check-in", "flags"), exist_ok=True)
        open(os.path.join(self.dir, "check-in", "flags", f"{PERSON}_{day}_{day}"), "w").close()
        DS.run(self.dir, now, state_dir=self.state_dir)
        if self.approved is None:                                     # the owner answered Dana once before
            d = w.answer("ak_before", {"text": "Hello?", "owner_only": False, "lang": "en", "tz": ask["tz"]})
            self.approved = {k: d["decision"][k] for k in ("C", "env", "sender", "sig")}
        dp = w.owner.comp_keys["desk-llm-proxy"]
        parse = {"v": 1, "k": "parse", "ask_sha256": h, "asker": asker, "cred_sha256": cred,
                 "ask_lang": ask["lang"], "ask_tz": ask["tz"], "translations": [], "model": "stand-in", "at": now,
                 "parse": {"asks": [{"intent": "availability", "range": {"from": day, "to": day}, "slot": None,
                                     "topic": None}], "about": "owner", "lang": "en"}}
        row = self._days(PERSON, f"{day}.json")
        item = {"type": "auto", "ask": ask_id, "switches": [self.switch],
                "rows": [row], "manifest": self._days(PERSON, "manifest.json"),
                "flag": self._days("flags", f"{PERSON}_{day}_{day}.json"),
                "parse": compkey.sign_obj(dp, "desk-llm-proxy", "parse", parse), "slot_at": slot_at,
                "approved": self.approved}
        rel = S.release_state(w.owner.state())
        pol = S._auto_policy(item, rel, PERSON, parse)[2]
        body = text or f"I'm {row['obj']['state']} on {day}."
        item["draft"] = compkey.sign_obj(dp, "desk-llm-proxy", "draft", {
            "v": 1, "k": "draft", "ask_sha256": h, "asker": asker,
            "context_sha256": DSC.context_sha256([row["obj"]], None, DSC.not_ticked(pol)), "dropped": 0,
            "kind": "answer", "why": None, "text": body, "preview": None, "lang": "en", "used": [row["obj"]["id"]],
            "missing": [], "model": "stand-in", "at": now})
        item["verdict"] = compkey.sign_obj(w.owner.comp_keys["draft-check"], "draft-check", "verdict", {
            "v": 1, "k": "verdict", "body_sha256": P.dhash({"text": body}), "class": "proceed", "detail": "",
            "at": now})
        obj = {"v": 1, "k": "auto", "ask": ask_id, "ask_sha256": h,
               "to": {"channel": "link", "asker": asker, "person": PERSON}, "body_sha256": P.dhash({"text": body}),
               "at": int(received * 1000) + 1}                        # desk-core binds as the ask comes in
        bind = compkey.sign_obj(w.owner.comp_keys["desk-core"], "desk-core", "bind", obj)
        RD.write_json(os.path.join(self.dir, "check-in", "auto", f"{ask_id}.json"), {"item": item, "bind": bind})
        done = DS.cosign(self.dir, now, state_dir=self.state_dir)
        if done["signed"] != 1:
            raise RuntimeError(f"the day signer did not co-sign: {done}")
        cos = self._days("auto", f"{ask_id}.json")
        if cos["obj"] != obj or cos["by"] != "day-signer":
            raise RuntimeError("the day signer co-signed something else")
        return {**item, "bind": bind, "cosig": {"sig": cos["sig"], "by": cos["by"]}}, body
