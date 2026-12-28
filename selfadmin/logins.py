# SPDX-License-Identifier: AGPL-3.0-only
"""Logging in with the owner's saved passwords, and pressing "Pay" only with the owner's code.

Three verbs, all answered by the host (docs/modules/logins.md):

  login <origin>        The host finds the one login of the `Bot` vault (of the password manager
                        LOGINS_PROVIDER selects) whose address belongs to
                        exactly the site of <origin>, and fills it into the assistant's tab on
                        that origin through the DevTools protocol. The assistant never receives
                        the user name, password or code; it is told "logged in as j***@e***.com"
                        or why not. First use per site: the owner's code, with "always allow this
                        site" offered. Every use is audited.
  purchase.confirm      Before any final Pay / Book / Order / Reserve. The host looks at the page
                        itself: the button the assistant names must be the only match, visible,
                        with exactly that text. It sends the owner a screenshot with the button
                        outlined, the site as the host saw it, and the amount; the owner approves
                        with a code EVERY time (no "always"). Then the host - not the assistant -
                        presses that very button, if it is still byte-for-byte the same, returns
                        the resulting page, and logs the browser out of the site.
  site.logout <origin>  Clears the site's cookies and storage. Only reduces; runs at once.

The switch is LOGINS=on in config/instance.env (off by default, not writable by the assistant).
"""
from __future__ import annotations

import base64
import os
import re
import time

from . import approval, browser, domains, passvault, payrecords, store, vaults, verbs
from .execute import PAYMENT_UNCERTAIN, Refused, layout

WHY = {
    "no_tab_on_origin": "no tab of the browser is open on that page; open it first",
    "no_matching_tab": "the open tab on that site shows no login form",
    "several_tabs_on_origin": "several tabs are open on that site; close the extra ones",
    "origin_changed": "the page moved to another site before anything was typed; nothing was filled",
    "not_https": "the page is not https; nothing was filled",
    "framed": "the login form is inside a frame; nothing was filled",
    "no_login_form": "no login form was found on the page",
    "form_posts_elsewhere": "the login form sends to another site; nothing was filled",
    "form_uses_get": "the login form would put the password in the address; nothing was filled",
    "no_submit": "the form has no button to submit",
    "otp_needed_but_none": "the site asks for a one-time code and the vault item has none",
    "not_accepted": "the site did not accept the login (still on the login form): wrong password, captcha or a block",
    "too_many_steps": "the login took more steps than expected; check the page",
    "script_error": "the page could not be read",
    "browser_not_running": "the browser is not running; open the page first",
    "browser_timeout": "the browser did not answer in time",
    "docker_unavailable": "the host cannot reach the browser (docker)",
    "filler_failed": "the host's browser helper failed",
    "cdp_error": "the browser refused a command",
    "bad_selector": "the selector is not valid CSS",
    "selector_not_unique": "the selector matches more than one element; name the button exactly",
    "no_such_element": "no element matches the selector",
    "element_hidden": "the button is not visible",
    "text_differs": "the button's text is not what you said",
    "tab_closed": "the tab was closed",
    "page_changed": "the page changed since the owner saw it; nothing was clicked",
    "button_changed": "the button changed since the owner saw it; nothing was clicked",
}


# A failed click with exactly one of these codes is answered in the words above; any other with PAYMENT_UNCERTAIN.
# The code alone doesn't show whether anything was clicked or paid. docker_unavailable and bad_command: the browser
# never started.
CLICK_WORDS = frozenset({"tab_closed", "not_https", "origin_changed", "page_changed", "selector_not_unique",
                         "button_changed", "browser_not_running", "docker_unavailable", "bad_command"})


def enabled() -> bool:
    return store.cfg("LOGINS", "off") == "on"


def _why(r: dict) -> str:
    return WHY.get(str(r.get("why")), "it did not work") + (f" (the button says \"{r['shown']}\")" if r.get("shown") else "")


def origin_site(origin: str) -> tuple[str, str]:
    try:
        o, host = domains.parse_origin(origin)
        return o, domains.site_of(host)
    except domains.Refused as e:
        raise Refused(f"not a page I may log in to or pay on: {e}") from None


PROTON_KEY = "PROTON_PASS_TOKEN"


def proton_addon() -> bool:
    return (enabled() and bool(os.environ.get("SUSLIK_PROTON_HOME"))
            and vaults.selected_name() == "protonpass")


def proton_field() -> dict | None:
    if not proton_addon():
        return None
    provider = passvault.provider()
    return {"key": PROTON_KEY, "label": "Proton Pass", "kind": "secret", "required": False,
            "description": f"Use a personal access token with Viewer access only to the {provider.vault()} vault. "
                           "Remove it here to disconnect.",
            "format": {"hint": "pst_…::…", "pattern": ""}, "restartsAssistant": False,
            "last4": None, "changed": None, "set": os.path.isfile(provider.pat_path())}


def change_proton(ops, token: str | None, *, from_link: bool = False) -> str:
    if not proton_addon():
        raise ValueError("Proton Pass is not enabled on this install.")
    if not from_link:
        from . import proton_link
        proton_link.login.cancel()
    try:
        passvault.provider().replace_token(token)
    except (vaults.ProviderError, OSError):
        raise ValueError("Could not check or update Proton Pass. Check the vault name and Viewer access.") from None
    for grant in approval.grants():
        if grant["kind"].startswith("login:"):
            approval.revoke_grant(grant["id"])
    for rec in store.records():
        if rec.get("verb") == "login" and rec.get("state") == "pending":
            ops.finish(rec, "denied", False, "Proton Pass access changed. Request this login again.")
    return "Proton Pass connected." if token else "Proton Pass disconnected."


def _gate(*, purchase: bool = False) -> None:
    if not enabled():
        raise Refused("Logins and payments are switched off on this installation. Only the owner can switch "
                      "them on, on the host (docs/modules/logins.md). Tell them plainly; do not look for another way.")
    if purchase and proton_addon():
        raise Refused("The Proton Pass add-on only handles logins.")
    if layout() != "legacy" and not (proton_addon() and os.environ.get("DOCKER_HOST") == "tcp://docker-proxy:2375"):
        raise Refused("logins are not available on this layout yet (docs/modules/logins.md)")
    if proton_addon() and not os.path.isfile(passvault.provider().pat_path()):
        raise Refused("Connect Proton Pass in Suslik under API keys & secrets → Proton Pass. "
                      "Never send the token or a password in chat.")


def _vault(fn, *a):
    try:
        return fn(*a)
    except passvault.VaultError as e:
        raise Refused(str(e)) from None


# ----------------------------------------------------------------------------- purchase limits

def limits() -> dict:
    return store.load_json(store.spath("purchase-limits.json"), {})


def set_limit(site: str, amount: str | None, currency: str = "") -> None:
    cur = limits()
    if amount is None:
        cur.pop(site, None)
    else:
        cur[site] = {"max": amount, "currency": currency}
    store.save_json(store.spath("purchase-limits.json"), cur)


AMOUNT = re.compile(r"(?<![\d.,])(\d{1,3}(?:[ ,.  ]\d{3})*|\d+)(?:[.,](\d{2}))?(?![\d])")


def amounts_on(page: str) -> list[str]:
    """Money-looking numbers on the page, normalised to 12.50, for the owner to compare."""
    out = []
    for m in AMOUNT.finditer(page or ""):
        whole = re.sub(r"[ ,.  ]", "", m.group(1))
        if not whole or len(whole) > 7:
            continue
        val = f"{int(whole)}.{m.group(2) or '00'}"
        if val not in out:
            out.append(val)
    return out


def _norm_amount(a: str) -> str:
    whole, _, cents = a.partition(".")
    return f"{int(whole)}.{(cents + '00')[:2]}"


def under_limit(args: dict, evidence: dict) -> bool:
    """True only when the owner set a limit for this site and currency, the amount is within it,
    and the amount the assistant gave is printed on the page the host looked at."""
    _, site = origin_site(args["origin"])
    lim = limits().get(site)
    if not lim or lim.get("currency") != args["currency"]:
        return False
    try:
        within = float(_norm_amount(args["amount"])) <= float(lim["max"])
    except (ValueError, KeyError):
        return False
    return within and evidence.get("amount_seen") is True


# ----------------------------------------------------------------------------- prechecks

def precheck_login(args: dict) -> None:
    _gate()
    origin, site = origin_site(args["origin"])
    _vault(passvault.item_for, site, args.get("account", ""))
    tabs = browser.run({"op": "tabs"}, timeout=60)
    if not tabs.get("ok"):
        raise Refused(_why(tabs))
    from .cdpfill import origin_of
    if not any(origin_of(t.get("url", "")) == origin for t in tabs.get("tabs", [])):
        raise Refused(WHY["no_tab_on_origin"])


def evidence_path(rid: str) -> str:
    return store.spath("purchases", f"{rid}.json")


def shot_path(rid: str) -> str:
    return os.path.join(store.panel_dir(), "shots", f"{rid}.png")


def precheck_purchase(rid: str, args: dict) -> dict:
    """Look at the page before the owner is asked. Stores what the host saw (not the assistant's
    words) and the screenshot; returns that evidence."""
    _gate(purchase=True)
    origin, site = origin_site(args["origin"])
    r = browser.run({"op": "inspect", "origin": origin, "site": site, "selector": args["selector"],
                     "text": args["button_text"]}, timeout=90)
    if not r.get("ok"):
        raise Refused(f"cannot ask the owner yet: {_why(r)}")
    try:
        seen_origin, seen_host = domains.parse_origin(r.get("url", ""))
        seen_site = domains.site_of(seen_host)
    except domains.Refused as e:
        raise Refused(f"the page is not one I may pay on: {e}") from None
    if seen_site != site:
        raise Refused("the page belongs to another site than the one named")
    page_amounts = amounts_on(r.get("page", ""))
    ev = {"url": r["url"], "site": site, "target": r.get("target", ""), "outer": r.get("outer", ""),
          "text": r.get("text", ""), "amounts": page_amounts[:12],
          "amount_seen": _norm_amount(args["amount"]) in page_amounts, "at": int(time.time())}
    os.makedirs(store.spath("purchases"), mode=0o700, exist_ok=True)
    store.save_json(evidence_path(rid), ev)
    if r.get("shot"):       # the panel's copy goes when the request is decided; the state's stays
        png = base64.b64decode(r["shot"])
        os.makedirs(os.path.dirname(shot_path(rid)), mode=0o700, exist_ok=True)
        for path in (shot_path(rid), store.spath("purchases", f"{rid}.png")):
            with open(path, "wb") as f:
                f.write(png)
    return ev


def _plain(s: str, n: int) -> str:
    s = " ".join("".join(ch if ch.isprintable() else " " for ch in str(s)).split())
    return verbs.LINK.sub("[link removed]", s)[:n]


def owner_message(name: str, rec: dict, ev: dict) -> str:
    a = rec["args"]
    seen = "yes" if ev.get("amount_seen") else "NO - compare with the screenshot"
    return "\n".join([
        f"💳 {name} asks to PAY / BOOK on {ev.get('site')}",
        f"Page (seen by the host): {ev.get('url', '')[:200]}",
        f"Button the host will press: \"{_plain(ev.get('text', ''), 80)}\" (outlined red in the screenshot)",
        f"What (the assistant's words): {_plain(a.get('what', ''), 200)}",
        *( [f"When (the assistant's words): {_plain(a['when'], 80)}"] if a.get("when") else []),
        f"Amount (the assistant's words): {a['amount']} {a['currency']}; printed on the page: {seen}",
        f"Amounts on the page: {', '.join(ev.get('amounts', [])[:8]) or 'none found'}",
        f"Why (not verified): “{rec.get('reason', '')[:200]}”",
        *([w] if (w := open_warning(ev.get("site", ""))) else []),
        f"Needs your code every time. {approval.expires_in(rec['expires'])}. Id {rec['id'][:8]}.",
    ])


def open_warning(site: str) -> str:
    """With payment records on: the warning about an earlier payment or purchase on this site that may have gone
    through ("" when none, or records are off)."""
    try:
        return payrecords.warning_for(site) if site and payrecords.is_on() else ""
    except OSError:
        return "⚠️ The payment records couldn't be read: an earlier payment here may have gone through."


# ----------------------------------------------------------------------------- verbs

SITES_LISTED = 60

def v_sites(ops, args):
    _gate()
    items = _vault(passvault.index, True)
    if args.get("site"):
        try:
            site = domains.site_of(args["site"])
        except domains.Refused as e:
            raise Refused(str(e)) from None
        items = [i for i in items if site in i["sites"]]
    elif len(items) > SITES_LISTED:           # more than an answer holds
        return (f"There are {len(items)} logins: ask about one site, logins.sites --site example.com",
                {"vault": passvault.vault_name(), "provider": passvault.provider().title, "logins": len(items)}, None)
    grants = {g["kind"] for g in approval.grants()}
    return "", {"vault": passvault.vault_name(), "provider": passvault.provider().title,
                "sites": [{"sites": i["sites"], "user": i["user_masked"], "has_one_time_code": i["totp"],
                           "always_allowed": any({f"login:{s}", f"login:{s}:{i['user_masked']}"} & grants for s in i["sites"])} for i in items],
                "note": "login <https://page-origin> logs in on the open tab; you never see the password"}, None


def v_login(ops, args):
    _gate()
    origin, site = origin_site(args["origin"])
    entry = _vault(passvault.item_for, site, args.get("account", ""))
    secret = _vault(passvault.secrets_for, entry)
    ops.redactor.literals = sorted(set(ops.redactor.literals) | secret.literals(), key=len, reverse=True)
    try:
        r = browser.run({"op": "login", "origin": origin, "site": site, **secret.fill()}, timeout=120)
    finally:
        secret.clear()
    rid = (ops.current or {}).get("id", "-")
    ops.audit(rid, "host", "login_result", "login", f"site={site} result={r.get('why') or ('logged_in' if r.get('ok') else 'failed')}")
    if not r.get("ok"):
        if r.get("landed"):
            raise Refused(f"login on {site} stopped: the page went to {r['landed']} (another site); nothing was typed there")
        raise Refused(f"login on {site} failed: {_why(r)}")
    by = (ops.current or {}).get("approved_by", "")
    if by.startswith("grant:") and store.cfg("LOGINS_NOTIFY_ALWAYS", "on") != "off":
        ops.notify(f"🔑 FYI: logged in to {site} as {entry['user_masked']} (you allowed this site always; "
                   f"revoke with `scripts/selfadmin revoke {by[6:]}` or on the panel).", [])
    return (f"Logged in to {site} as {entry['user_masked']}. Continue in the same tab. When the task is done, "
            f"call site.logout {origin}."), {"site": site, "user": entry["user_masked"], "steps": r.get("steps", [])}, None


def v_purchase(ops, args):
    _gate(purchase=True)
    rid = ops.current["id"]
    ev = store.load_json(evidence_path(rid), None)
    if not ev:
        raise Refused("the host has no record of the page the owner approved")
    origin, site = origin_site(args["origin"])
    records = payrecords.is_on()
    entry = payrecords.purchase_entry(rid, site, args["amount"], args["currency"])
    if records:
        if payrecords.purchase_started(rid, ops.current.get("created", 0)):
            raise Refused("Not pressed again: this purchase was started once already. " + PAYMENT_UNCERTAIN)
        try:                                        # synced before the click that could buy
            payrecords.append({**entry, "event": "started", "chat": ops.current.get("approved_by", "")}, ops.now())
        except OSError:
            try:
                payrecords.append({**entry, "event": "outcome", "result": "refused", "why": "record_unsaved"}, ops.now())
            except OSError:
                pass
            raise Refused("nothing was clicked: the payment record could not be saved, so the host did not start. "
                          "Tell the owner briefly.") from None
    r = browser.run({"op": "click", "origin": origin, "site": site, "target": ev["target"], "url": ev["url"],
                     "selector": args["selector"], "text": args["button_text"], "outer": ev["outer"]}, timeout=120)
    why = r.get("why")
    definite = r.get("ok") or (isinstance(why, str) and why in CLICK_WORDS)
    if records and definite:                        # right away: the screenshot and logout below can still fail
        try:
            payrecords.append({**entry, "event": "outcome", "result": "clicked" if r.get("ok") else "refused",
                               "why": "" if r.get("ok") else why}, ops.now())
        except OSError:
            pass                                    # no outcome: the purchase stays unclear, which is true
    ops.audit(rid, "host", "purchase_click", "purchase.confirm",
              f"site={site} amount={args['amount']} {args['currency']} result={r.get('why') or ('clicked' if r.get('ok') else 'failed')}")
    if not r.get("ok"):
        if not definite:
            raise Refused(PAYMENT_UNCERTAIN)
        raise Refused(f"nothing was clicked: {_why(r)}")
    if r.get("shot"):
        with open(store.spath("purchases", f"{rid}-after.png"), "wb") as f:
            f.write(base64.b64decode(r["shot"]))
    data = {"site": site, "url": r.get("url", ""), "page": (r.get("page") or "")[:4000]}
    msg = (f"The host pressed \"{args['button_text']}\" on {site}. The resulting page is in data.page: read it to "
           "confirm the booking or order, then tell the owner the details.")
    if store.cfg("LOGINS_LOGOUT_AFTER_PURCHASE", "on") != "off":
        c = browser.run({"op": "clear", "site": site}, timeout=60)
        data["logged_out"] = bool(c.get("ok"))
        msg += " The browser was logged out of the site afterwards (cookies cleared)."
    return msg, data, None


def v_site_logout(ops, args):
    origin, site = origin_site(args["origin"])
    r = browser.run({"op": "clear", "site": site}, timeout=60)
    if not r.get("ok"):
        raise Refused(_why(r))
    return f"Logged out of {site}: {r.get('cookies', 0)} cookie(s) and the site's storage cleared.", {"site": site}, None


TABLE = {"logins.sites": v_sites, "login": v_login, "purchase.confirm": v_purchase, "site.logout": v_site_logout}
