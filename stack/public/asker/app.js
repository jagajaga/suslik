// SPDX-License-Identifier: AGPL-3.0-only
// The asker page (the circles design, §7.1 and §9.1). Static and hash-pinned: every word is in words.js, and the page
// takes only enums, ids and owner-signed objects from /v1/*, which it verifies itself (lib.js) against the approver
// chain from the genesis fingerprint its invite link pinned. It never labels text as the owner's unless that check
// passed.
//
// One column, in this order: the top (who this page asks), what needs the asker now (the device check, with the code
// when there is one), the thread of questions oldest first, each with one line that is true right now, and the form
// last. Every line is what the server says at this moment: a question the gate holds says so, one that never reached
// the owner says so, and "No answer yet" is shown only for a question the owner has and an answer can reach.
import * as L from "./lib.js";
import { WORDS, fill, fillParts, pickLang } from "./words.js";

const MAX = 1000;
const COUNT_FROM = 900;                  // the counter shows from here on: below it, it is noise
const KEY = "suslik-asker-v1";
// desk-gate's delivery slot (frontdesk/gate.py SLOT_S): an ask closes at most this long after its no_answer_after
const SLOT_S = 1800;
const CHECK_POLL_MS = 15000;             // while the device check waits on the owner: the start, or the confirmation
const REFRESH_MS = 30000;                // the thread
const RETRY_MS = 60000;                  // the front desk unreachable: the page tries again by itself
const COPIED_MS = 2000;
const lang = pickLang(navigator.languages || [navigator.language]);
const W = WORDS[lang];
let tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";            // none: no question can be sent
const $ = (id) => document.getElementById(id);

// ── what this browser keeps: the pin, the invite, its passkey's public key, its own questions ──
function load() {
  try {
    return JSON.parse(localStorage.getItem(KEY)) || {};
  } catch {
    return {};
  }
}
// Whether the browser took it: one that refuses storage still runs the page, for as long as it stands.
function save(s) {
  try {
    localStorage.setItem(KEY, JSON.stringify(s));
    return true;
  } catch {
    return false;
  }
}
let store = load();

let ownerName = "";
let chain = null;
let revoked = new Set();
let session = null;
let pinState = "ok";            // ok | none (never saw a fragment) | reset (a link with another fingerprint)
let otherLink = false;          // this load's link is a fresh invite for another asker than the pinned one
let codeShown = false;          // the device check's code is on the page: Copy is the screen's one solid button
let pushOn = false;             // notices turned on in this page's lifetime (the line says so where the button was)
let retryTimer = null;

function owner() {
  return ownerName || W.owner_fallback;
}
// A name (the owner's signed one, or the link's) as plain text in an isolated run: a name written right to left, or
// ending in a digit, never reorders the words around it.
function isolated(name) {
  const b = document.createElement("bdi");
  b.textContent = name;
  return b;
}
// A line of the page's words, as an element's children: {owner} isolated, everything else plain text.
function owned(text, vars = {}) {
  return fillParts(text, { owner: owner(), max: MAX, tz, ...vars }, { owner: isolated });
}
function say(key, vars = {}) {
  // a word that counts has a form per plural category, picked by the count's own language rule
  const text = typeof vars.n === "number" ? W[`${key}#${L.plural(W.lang, vars.n)}`] ?? W[`${key}#other`] : W[key];
  return owned(text, vars);
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (Array.isArray(text)) e.append(...text);
  else if (text !== undefined) e.textContent = text;
  return e;
}
// A date, with its time unless `day` (the day alone): never broken across lines (its spaces are no-break spaces).
function fmtDate(ms, day = false) {
  return new Intl.DateTimeFormat(navigator.language || lang, {
    weekday: "short", day: "numeric", month: "short", ...(day ? {} : { hour: "2-digit", minute: "2-digit" }),
  }).format(new Date(ms)).replace(/\s/g, "\u00a0");
}
function sameDay(a, b) {
  return fmtDate(a, true) === fmtDate(b, true);
}

async function api(method, path, body) {
  let r;
  try {
    r = await fetch(path, { method, credentials: "same-origin", cache: "no-store",
                            headers: body ? { "Content-Type": "application/json" } : {},
                            body: body ? JSON.stringify(body) : undefined });
  } catch {
    return { status: 0, doc: null };
  }
  let doc = null;
  if ((r.headers.get("Content-Type") || "").startsWith("application/json")) {
    try {
      doc = await r.json();
    } catch {
      doc = null;
    }
  }
  return { status: r.status, doc };
}

// A GET a load of the page stands on, asked again when nothing answered at all: a phone that changes network between
// two steps loses every request in flight. An answer, any at all, is taken as it is.
const PAUSES_MS = [300, 900, 2000];
async function getOnLoad(path) {
  let r = await api("GET", path);
  for (const ms of PAUSES_MS) {
    if (r.status !== 0) break;
    await new Promise((resolve) => setTimeout(resolve, ms));
    r = await api("GET", path);
  }
  return r;
}

// ── the invite link ──
// The link is read again on every load until the page has kept it and knows its state (dropFragment): a load that loses
// a request, or a browser that refuses storage, must not lose the invite with it.
let kept = true;
function dropFragment() {
  if (kept && location.hash) history.replaceState(null, "", location.pathname);
}

function takeFragment() {
  const inv = L.parseInvite(location.hash);
  if (!inv) {
    if (!store.fingerprint) pinState = "none";
    return;
  }
  if (store.fingerprint && store.fingerprint !== inv.fingerprint) {
    // never silently replace the pin: the owner must confirm the reset, and a fresh passkey follows
    pinState = "reset";
    store.pendingInvite = inv;
    kept = save(store);
    return;
  }
  // The asker id: a link pins it only where nothing is pinned yet (a first visit, or storage lost: the old link
  // restores the pin). Once pinned, a link naming another asker under the same fingerprint re-pins it only if its
  // token is fresh and its passkey then registers (register): a used or forged link changes nothing here.
  const fresh = !store.usedTokens?.includes(inv.token);
  if (!store.fingerprint || !store.asker) {
    store.fingerprint = inv.fingerprint;
    store.asker = inv.asker;
  }
  if (fresh) {
    store.invite = inv.token;
    if (inv.asker !== store.asker) store.inviteAsker = inv.asker;
    else delete store.inviteAsker;
    otherLink = inv.asker !== store.asker;
    if (inv.name) store.inviteName = inv.name;           // the link's word only: shown as such, until a session
    else delete store.inviteName;
  }
  kept = save(store);
}

// ── what the gate serves to verify with ──
async function loadChain() {
  const { status, doc } = await getOnLoad("/v1/approvers");
  if (status !== 200 || !doc) return false;
  try {
    const g = L.unb64u(doc.genesis);
    const c = await L.replayApprovers(g, doc.records || []);
    if (store.fingerprint && c.fingerprint !== store.fingerprint) {
      chain = null;
      return true;
    }
    chain = store.fingerprint ? c : null;
    if (chain) {
      revoked = await L.directRevocations(doc.narrowed, chain);
      // the highest approvers head this browser has seen, per genesis: a chain without it (revocations cut off, or a
      // fork that leaves them out) verifies nothing
      const keep = L.keptHead(chain, store.heads?.[chain.fingerprint] ?? null);
      if (keep === null) chain = null;
      else {
        store.heads = { ...(store.heads || {}), [chain.fingerprint]: keep };
        save(store);
      }
    }
    // only the owner's signed name: the signed holding reply is not shown, for each question's own line says where
    // it stands, and a reply written once can't
    if (chain) {
      const w = await L.ownerWords(doc.words, chain, lang, revoked);
      if (w.name) ownerName = w.name;
    }
    store.vapid = doc.vapid || null;
    return true;
  } catch {
    chain = null;
    return true;
  }
}

// ── passkeys ──
function passkeysWork() {
  return !!(window.PublicKeyCredential && navigator.credentials?.create);
}

function credJSON(c) {
  return {
    id: c.id,
    attestationObject: c.response.attestationObject ? L.b64u(new Uint8Array(c.response.attestationObject)) : undefined,
    authenticatorData: c.response.authenticatorData ? L.b64u(new Uint8Array(c.response.authenticatorData)) : undefined,
    clientDataJSON: L.b64u(new Uint8Array(c.response.clientDataJSON)),
    signature: c.response.signature ? L.b64u(new Uint8Array(c.response.signature)) : undefined,
  };
}

async function register() {
  const token = store.invite || store.pendingInvite?.token;
  const opt = await api("POST", "/v1/webauthn/register/options", { invite: token });
  if (opt.status !== 200) return fail(why(opt.status, "link_dead"));
  let c;
  try {
    // named after this page's own address and the asker's questions: never a brand the asker was not told of, and
    // never the link's name, which anyone can write
    c = await navigator.credentials.create({ publicKey: {
      challenge: L.unb64u(opt.doc.nonce), rp: { id: opt.doc.rp_id, name: location.hostname },
      user: { id: L.unb64u(opt.doc.user_id), name: W.passkey_user, displayName: W.passkey_user },
      pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      authenticatorSelection: { residentKey: "required", userVerification: "required" },
      attestation: "none", timeout: 120000 } });
  } catch {
    return fail("not_made");
  }
  const pub = L.sec1FromSpki(c.response.getPublicKey());
  const r = await api("POST", "/v1/webauthn/register", { invite: token, nonce: opt.doc.nonce, ...credJSON(c) });
  if (r.status !== 200) return fail(why(r.status, "link_dead"));
  if (store.inviteAsker) {
    store.asker = store.inviteAsker;                     // a fresh link for another asker, now registered
    delete store.inviteAsker;
  }
  if (store.pendingInvite) {
    store.fingerprint = store.pendingInvite.fingerprint;
    store.asker = store.pendingInvite.asker;
    delete store.pendingInvite;
    store.history = [];
    pinState = "ok";
  }
  store.credId = c.id;
  store.credPub = L.b64u(pub);
  store.usedTokens = [...(store.usedTokens || []), token].slice(-8);
  delete store.invite;
  save(store);
  await start();
}

function otherInvite() {
  return otherLink && !!store.inviteAsker;
}

// Sign out (DELETE /v1/session), offered only beside a fresh invite for another asker, where the session's chain and
// signed words were never loaded: the gate ends the session, and the page starts again without one, where that invite
// offers its passkey.
async function signOut() {
  const r = await api("DELETE", "/v1/session");
  if (r.status !== 200) return fail(why(r.status, "error"));
  session = null;
  await start();
}

async function signIn() {
  const opt = await api("POST", "/v1/webauthn/login/options", { x: 1 });
  if (opt.status !== 200) return fail(why(opt.status, "error"));
  let c;
  try {
    c = await navigator.credentials.get({ publicKey: { challenge: L.unb64u(opt.doc.nonce), rpId: opt.doc.rp_id,
                                                         userVerification: "required", timeout: 120000 } });
  } catch {
    return fail("signin_cancelled");
  }
  const r = await api("POST", "/v1/webauthn/login", { nonce: opt.doc.nonce, ...credJSON(c) });
  if (r.status !== 200) return fail(why(r.status, "signin_failed"));
  if (store.credId !== c.id) {
    store.credId = c.id;                    // a synced passkey: its public key is not here, so no code on this one
    delete store.credPub;
    save(store);
  }
  await start();
}

async function assertion(kind, objSha256) {
  const opt = await api("POST", kind === "ask" ? "/v1/asks/options" : "/v1/push/options", { x: 1 });
  if (opt.status !== 200) return { error: why(opt.status, kind === "ask" ? "send_error" : "error") };
  const chal = await L.webauthnChallenge(opt.doc.gate_nonce, opt.doc.ts, objSha256);
  let c;
  try {
    c = await navigator.credentials.get({ publicKey: {
      challenge: chal, rpId: location.hostname, userVerification: "required", timeout: 120000,
      allowCredentials: store.credId ? [{ type: "public-key", id: L.unb64u(store.credId) }] : [] } });
  } catch {
    return { error: "cancelled" };
  }
  const j = credJSON(c);
  return { assertion: { cred: c.id, authenticatorData: j.authenticatorData, clientDataJSON: j.clientDataJSON,
                        signature: j.signature, gate_nonce: opt.doc.gate_nonce, ts: opt.doc.ts } };
}

// ── asking ──
async function send() {
  const text = $("question").value.normalize("NFC").trim();
  if (!text) return;
  if (text.length > MAX) return fail("too_long");
  if (!tz) return fail("tz");
  const ask = { text, owner_only: $("no-ai").checked, lang, tz };
  const h = await L.askSha256(ask);
  $("send").disabled = true;
  $("send").textContent = W.sending;
  let failed = null;
  try {
    const a = await assertion("ask", h);
    if (a.error) return (failed = a.error);
    const r = await api("POST", "/v1/asks", { ask, assertion: a.assertion });
    if (r.status !== 200) {
      const error = r.doc?.error;
      if (error === "tz") {                              // a zone that does not exist: the form stops naming it too
        tz = "";
        words();
      }
      return (failed = ["too_long", "tz", "busy"].includes(error) ? error : why(r.status, "send_error"));
    }
    store.history = [...(store.history || []), { id: r.doc.ask, ask, h, at: Date.now() }].slice(-100);
    save(store);
    $("question").value = "";
    $("no-ai").checked = false;
    count();
    formLine(null);
    await refresh();
  } finally {
    $("send").disabled = false;
    $("send").textContent = W.send;
    if (failed) fail(failed);
  }
}

// A dead link and a front desk that can't be reached end the page: their heading and its note alone, with no owner
// name (§9.1); a dead link offers the sign-in a passkey made with it still has, and the front desk down a way to
// try again (the page tries by itself as well).
const FINAL = new Set(["link_dead", "down"]);
// The page's panels, each shown by the state it belongs to.
const PANELS = ["top", "message", "invite", "signin", "again", "other", "reset", "nopasskey", "device", "confirmed",
                "history", "ask", "foot"];
// The line for a failed request: the front desk unreachable, or a rate limit, the edge's and desk-gate's alike (both
// answer 429 {"error":"rate"}, and the page shows one line for both, §9.1); otherwise the caller's own.
function why(status, otherwise) {
  return status === 0 ? "down" : status === 429 ? "rate" : otherwise;
}

// The page shows something of its own: the line for one whose scripts never came goes.
function ready() {
  $("stuck").hidden = true;
}

function hideAll() {
  for (const id of PANELS) $(id).hidden = true;
}

function fail(key) {
  ready();
  if (FINAL.has(key)) {
    hideAll();
    heading(key);
    if (key === "down") {
      $("again").hidden = false;
      retryLater();
    } else {
      $("signin-why").replaceChildren(...say("link_dead_why"));
      $("signin").hidden = false;
      foot("link_dead_foot");
    }
    return;
  }
  // a question that was not sent says so in the form, beside its text; anything else in a card of its own
  if (!$("ask").hidden) return formLine(key);
  $("message").querySelector("p").replaceChildren(...say(key));
  $("message").hidden = false;
}

// The form's own line: why the question in it was not sent (the text is still there), or nothing.
function formLine(key) {
  const p = $("form-message");
  p.hidden = !key;
  if (key) p.replaceChildren(...say(key));
  $("ask").classList.toggle("notice", !!key && key !== "tz");
  $("send").dataset.w = key && !["tz", "too_long"].includes(key) ? "try_again" : "send";
  $("send").textContent = W[$("send").dataset.w];
}

// The page's one heading, the state's own, and under it the line its words pair with it (`<key>_note`), if any. Only
// the form's heading names the owner by the signed name, and only then with its initial beside it.
function heading(key) {
  $("top").hidden = false;
  const h = $("intro");
  const note = $("intro-note");
  h.dataset.w = key;
  h.replaceChildren(...say(key));
  note.hidden = !(`${key}_note` in W);
  if (!note.hidden) {
    note.dataset.w = `${key}_note`;
    note.replaceChildren(...say(note.dataset.w));
  }
  const named = key === "intro" && !!ownerName;
  $("avatar").hidden = !named;
  $("avatar").textContent = named ? initial(ownerName) : "";
  document.title = named ? fill(W.title_owner, { owner: ownerName }) : W.title;
}

// The first character a reader sees of a name (a whole grapheme cluster: an accent or a flag stays whole).
function initial(name) {
  const first = typeof Intl.Segmenter === "function"
    ? new Intl.Segmenter(lang, { granularity: "grapheme" }).segment(name)[Symbol.iterator]().next().value?.segment
    : [...name][0];
  return (first || "").toLocaleUpperCase(lang);
}

function foot(key) {
  $("foot").replaceChildren(...say(key));
  $("foot").hidden = false;
}

// The name an invite link carries (lib.js decodeInviteName cleaned it), as plain text in an isolated run, labelled as
// the link's: anyone can forge a link, so it never stands for the owner's signed name.
function linkName(name) {
  const p = $("link-name");
  p.replaceChildren();
  p.hidden = !name;
  if (!name) return;
  const [before, after = ""] = W.name_from_link.split("{name}");
  const b = el("b");
  b.append(isolated(name));
  p.append(before, b, after);
}

function count() {
  const n = $("question").value.length;
  const c = $("counter");
  c.hidden = n < COUNT_FROM;
  c.replaceChildren(...say("counter", { n }));
  c.classList.toggle("warn", n > MAX);
}

// Copies text, and says so on the button for a moment. A browser without the clipboard API (an app's own browser,
// some of them) gets the old way: a selection and the copy command.
async function copy(text, button) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    const t = el("textarea");
    t.value = text;
    t.readOnly = true;
    document.body.append(t);
    t.select();
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    t.remove();
  }
  if (!ok) return;
  const key = button.dataset.w;
  button.textContent = W.copied;
  setTimeout(() => (button.textContent = W[key]), COPIED_MS);
}

// ── the thread ──
function answerBox(text, auto, when) {
  const box = el("div", "answer");
  box.append(el("p", "from", say(auto ? "from_auto" : "from_owner")), el("p", "a", text));
  if (when) box.append(el("p", "when", fmtDate(when)));
  return box;
}

function line(key, cls = "", vars = {}) {
  return el("p", cls ? `state ${cls}` : "state", say(key, vars));
}

// The day an ask closes, when the page can tell it: desk-gate closes it in the slot after its no_answer_after, so the
// day is certain only when that whole slot falls on one day here.
function closeDay(noAnswerAfter) {
  return sameDay(noAnswerAfter, noAnswerAfter + SLOT_S * 1000) ? fmtDate(noAnswerAfter, true) : null;
}

// Where the page offers notices for answers: under the newest question the owner has and an answer can reach.
function noticeRow() {
  if (pushOn) return el("p", "state ok", say("notify_on"));
  if (pushWorks()) {
    if (store.pushFor === store.credId) return null;
    const b = el("button", "quiet", W.notify_turn_on);
    b.type = "button";
    b.addEventListener("click", () => notifyOptIn(b));
    const row = el("div", "row");
    row.append(el("p", "muted", say("notify_answer")), b);
    return row;
  }
  // an iPhone's Safari shows notices only for a page added to the Home Screen
  if (/iPhone|iPad/.test(navigator.userAgent) && !navigator.standalone) {
    const row = el("div", "row");
    row.append(el("p", "muted", say("notify_ios")));
    return row;
  }
  return null;
}

async function renderAsk(item) {
  // matched by id alone, and checked against the hash this page kept when it asked: never the gate's ask_sha256
  const mine = (store.history || []).find((x) => x.id === item.id);
  const card = el("section", "card qa");
  const at = Number.isFinite(item.received_at) ? item.received_at : mine?.at;
  // an ask this browser didn't send came from another device of the same asker: the gate keeps no question text
  card.append(el("p", "label", say(mine ? "you_asked" : "asked_elsewhere", { date: at ? fmtDate(at) : "" })));
  if (mine) card.append(el("p", "q", mine.ask.text));
  card.dataset.state = item.state;
  if (item.state === "answered") {
    let why = "missing";
    // an automatic answer carries its envelope instead of the owner's signature (phase 3), and says so
    const auto = item.answer?.auto === true;
    const credSha256 = store.credPub ? L.hex(await L.sha256(L.unb64u(store.credPub))) : null;
    const opts = { chain, askId: mine?.id, askSha256: mine?.h, ask: mine?.ask, asker: store.asker, credSha256,
                   seenHead: store.heads?.[chain?.fingerprint] ?? null, revoked };
    if (chain && store.asker && pinState !== "none") {
      if (mine) why = auto ? await L.verifyAuto(item.answer, opts) : await L.verifyAnswer(item.answer, opts);
      // asked on another device: checked against the id and hash the gate lists, which the owner's signature binds;
      // an automatic answer is checked only where it was asked (its parse needs that browser's key); here its line says
      // only that one may have come, for "automatic" is the gate's word, unchecked
      else {
        const ownIds = new Set((store.history || []).map((x) => x.id));
        why = await L.verifyOtherDevice(item, { chain, asker: store.asker, ownIds, seenHead: opts.seenHead, revoked });
      }
    }
    if (!mine && why === "auto") {
      card.append(line("auto_elsewhere"));
    } else if (why === "") {
      card.append(answerBox(item.answer.body.text, auto, item.answered_at));
      if (mine && !mine.answer) {
        mine.answer = { text: item.answer.body.text, at: item.answered_at, auto };
        save(store);
      }
    } else {
      card.append(line(pinState === "none" ? "new_device" : "unchecked"));
    }
  } else if (item.state === "failed") {
    // never pending: it did not reach the owner, and nothing will answer it. Its text, if this browser has it, goes
    // back into the form
    card.append(line("failed", "bad"));
    if (mine) {
      const b = el("button", "quiet", W.send_again);
      b.type = "button";
      b.addEventListener("click", () => {
        $("question").value = mine.ask.text;
        $("no-ai").checked = mine.ask.owner_only;
        count();
        $("question").focus();
      });
      card.append(b);
    }
  } else if (item.state === "held") {
    card.append(line("held"));
  } else if (item.state === "closed") {
    const day = Number.isFinite(item.no_answer_after) ? closeDay(item.no_answer_after) : null;
    card.append(day ? line("closed", "closed", { date: day }) : line("closed_plain", "closed"));
  } else if (session?.device !== "confirmed") {
    // the owner has it, but no answer can reach a device the owner has not confirmed (and such a device is
    // shown only its own asks)
    card.append(line("unconfirmed"));
  } else {
    const naa = item.no_answer_after;
    const day = Number.isFinite(naa) ? closeDay(naa) : null;
    card.append(day ? line("waiting", "", { date: day })
      : line("waiting_late", "", { date: Number.isFinite(naa) ? fmtDate(naa) : "" }));
    card.dataset.open = "1";
  }
  return card;
}

async function refresh() {
  const { status, doc } = await api("GET", "/v1/asks");
  if (status !== 200) return;
  // each ask once: a gate listing an id twice must not show one signed answer as two
  const seen = new Set();
  const asks = (doc.asks || []).filter((a) => !seen.has(a.id) && seen.add(a.id));
  const cards = await Promise.all(asks.map(renderAsk));                       // oldest first, as the gate lists them
  // answers this browser verified before, now past the gate's 7 days, stay in its own history, before the rest
  const shown = new Set(asks.map((a) => a.id));
  const old = [];
  for (const o of store.history || []) {
    if (shown.has(o.id) || !o.answer) continue;
    const card = el("section", "card qa");
    card.append(el("p", "label", say("you_asked", { date: fmtDate(o.at) })), el("p", "q", o.ask.text),
                answerBox(o.answer.text, o.answer.auto, o.answer.at));
    old.push(card);
  }
  const all = [...old, ...cards];
  const open = cards.filter((c) => c.dataset.open).pop();
  const row = open && noticeRow();
  if (row) open.append(row);
  $("asks").replaceChildren(...all);
  $("history").hidden = all.length === 0;
  $("question").placeholder = fill(all.length ? W.placeholder_more : W.placeholder, { owner: owner() });
}

// ── the device check: the passkey made, the owner's start (the signed nonce), the code back ──
function step(id, cls, title, note) {
  const li = $(id);
  li.className = cls;
  li.querySelector("b").replaceChildren(...title);
  const span = li.querySelector(":scope > span");
  span.hidden = !note;
  span.replaceChildren(...(note || []));
}

async function device() {
  const box = $("device");
  codeShown = false;
  if (session.device === "confirmed") {
    box.hidden = true;
    // said once: on the load that sees the check this browser waited on come through
    if (store.checking && store.checking === store.credId) {
      $("confirmed").hidden = false;
      delete store.checking;
      save(store);
    }
    $("send").classList.remove("quiet");
    return;
  }
  if (store.checking !== store.credId) {
    store.checking = store.credId;
    save(store);
  }
  box.hidden = false;
  box.classList.remove("now");
  $("check-note").replaceChildren(...say("check_note_wait"));
  $("check-note").hidden = false;
  step("step-start", "now", say("check_wait"), say("check_wait_note"));
  step("step-code", "next", say("check_code_next"), null);
  $("code-row").hidden = true;
  const offer = pushWorks() && store.pushFor !== store.credId && !pushOn;
  $("notify-code").hidden = !offer;
  $("notify-code-state").hidden = !pushOn;
  if (pushOn) $("notify-code-state").replaceChildren(...say("notify_on"));
  let nonce = null;
  // the session says whether the owner's signed nonce is there (a gate from before it said so: always asked)
  const pf = session.nonce === false ? null : (await getOnLoad("/v1/nonce")).doc?.nonce;
  if (pf && chain) {
    if (store.credPub) {
      const mine = L.hex(await L.sha256(L.unb64u(store.credPub)));
      nonce = await L.confirmNonce(pf, chain, store.asker, mine, revoked);
    } else if (await L.ownerChange(pf, chain, "askers", "asker.nonce", revoked)) {
      // the owner's signed nonce came, but this browser lost the key the code is made from
      step("step-start", "done", say("check_started"), null);
      step("step-code", "now", say("confirm_code"), say("storage_lost"));
      $("check-note").hidden = true;
      $("notify-code").hidden = true;
      $("notify-code-state").hidden = true;
    }
  }
  if (nonce) {
    const digits = await L.confirmationCode(L.unb64u(store.credPub), store.asker, nonce);
    step("step-start", "done", say("check_started"), null);
    step("step-code", "now", say("confirm_code"), say("confirm_code_note"));
    $("check-note").replaceChildren(...say("check_note_code"));
    $("code").textContent = `${digits.slice(0, 3)}\u00a0${digits.slice(3)}`;
    $("code").dataset.digits = digits;
    $("code-row").hidden = false;
    $("notify-code").hidden = true;
    $("notify-code-state").hidden = true;
    box.classList.add("now");
    codeShown = true;
  }
  // one solid button on the screen: while the code waits to be sent, it is Copy, and Send is quiet
  $("send").classList.toggle("quiet", codeShown);
}

// While the owner has a step to take, the page asks the gate every few seconds whether the owner took it, and when it is
// looked at again: the code shows up, and the confirmation, without a reload.
async function checkAgain() {
  if (!session || otherInvite() || document.visibilityState !== "visible" || session.device === "confirmed") return;
  const r = await api("GET", "/v1/session");
  if (r.status !== 200 || !r.doc) return;
  if (r.doc.device !== session.device || r.doc.nonce !== session.nonce) {
    session = r.doc;
    await device();
    await refresh();
  }
}

// ── notices ──
function pushWorks() {
  return !!store.vapid && "serviceWorker" in navigator && "PushManager" in window;
}

async function notifyOptIn(button) {
  button.disabled = true;
  let said = "notify_off";
  try {
    const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: L.unb64u(store.vapid) });
    const j = sub.toJSON();
    const s = { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth };
    const a = await assertion("push", await L.dhash(s));
    if (a.error === "cancelled") {
      button.disabled = false;
      return;
    }
    if (!a.error) {
      const r = await api("POST", "/v1/push", { subscription: s, assertion: a.assertion });
      if (r.status === 200) said = "notify_on";
    }
  } catch {
    said = "notify_off";
  }
  if (said === "notify_on") {
    pushOn = true;
    store.pushFor = store.credId;
    save(store);
  }
  // the line takes the button's place
  const p = el("p", said === "notify_on" ? "state ok" : "state", say(said));
  if (button.id === "notify-code") {
    button.hidden = true;
    button.disabled = false;
    $("notify-code-state").className = p.className;
    $("notify-code-state").replaceChildren(...p.childNodes);
    $("notify-code-state").hidden = false;
  } else {
    button.closest(".row").replaceWith(p);
  }
}

// ── the page ──
function words() {
  document.documentElement.lang = lang;
  for (const e of document.querySelectorAll("[data-w]")) {
    e.replaceChildren(...say(!tz && e.dataset.w === "tz_note" ? "tz" : e.dataset.w));
  }
  $("question").placeholder = fill(W.placeholder, { owner: owner() });
  $("question").setAttribute("aria-label", fill(W.placeholder, { owner: owner() }));
  $("question").maxLength = MAX + 200;
}

function retryLater() {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(tryAgain, RETRY_MS);
}

async function start() {
  clearTimeout(retryTimer);
  words();
  hideAll();
  $("message").hidden = true;
  if (pinState === "reset") {
    ready();
    heading("reset");
    $("reset").hidden = false;
    return;
  }
  if (!passkeysWork()) {
    ready();
    heading("no_passkeys");
    $("nopasskey").hidden = false;
    return;
  }
  const s = await getOnLoad("/v1/session");
  if (s.status === 0 || s.status >= 500 || s.status === 429) return fail(why(s.status, "down"));
  dropFragment();
  session = s.status === 200 ? s.doc : null;
  if (!session) {
    ready();
    if (store.invite) {
      // the invite: three steps up front, and a way in for someone who made a passkey with this link before
      heading("heading_invite");
      linkName(store.inviteName);
      $("invite").hidden = false;
    } else {
      heading("heading_signin");
      $("signin-why").replaceChildren(...say("signin_why"));
      $("signin").hidden = false;
      foot("signin_foot");
    }
    return;
  }
  // signed in, and this load's link a fresh invite for another asker: this browser is signed in to another invite.
  // It shows that line and Sign out, and nothing of the session's own: no form to ask in the other asker's name, no
  // status, no notices. It neither re-pins nor registers until signed out. A load without the link is as usual.
  if (otherInvite()) {
    ready();
    heading("other_signed_in");
    $("other").hidden = false;
    return;
  }
  // signed in: the owner's name is now only the one the owner signed, never the link's beside it
  linkName(null);
  if ("inviteName" in store) {
    delete store.inviteName;
    save(store);
  }
  // the chain and the owner's signed words come with a session only (a stranger gets the gate's 404): until then the
  // page names the owner with its fixed fallback
  if (!(await loadChain())) return fail("down");
  words();
  // the asker id is pinned from the invite link alone: a session for another asker changes nothing here, and its
  // answers then never verify (they are shown as unchecked)
  ready();
  heading("intro");
  $("ask").hidden = false;
  foot("foot");
  if (!tz) formLine("tz");
  await device();
  await refresh();
  // the box takes the focus only when nothing above it needs the asker, and nothing above it would scroll away: on a
  // phone the keyboard would cover the code
  if (session.device === "confirmed" && $("history").hidden) $("question").focus();
}

// The front desk couldn't be reached: the page stays as it is until it answers, and then starts again, with what was
// typed in the form still there. It tries by itself every minute, and at once on Try now.
async function tryAgain() {
  clearTimeout(retryTimer);
  const b = $("try-again");
  b.disabled = true;
  const { status } = await getOnLoad("/v1/session");
  b.disabled = false;
  if (status !== 0 && status < 500) await start();
  else retryLater();
}

async function main() {
  if (history.state?.tries) history.replaceState(null, "", location.href);      // the scripts came: boot.js's count ends
  document.title = W.title;
  words();
  takeFragment();
  words();
  $("question").addEventListener("input", count);
  $("send").addEventListener("click", send);
  $("create").addEventListener("click", register);
  $("have-passkey").addEventListener("click", signIn);
  $("login").addEventListener("click", signIn);
  $("reset-go").addEventListener("click", register);
  $("sign-out").addEventListener("click", signOut);
  $("notify-code").addEventListener("click", () => notifyOptIn($("notify-code")));
  $("try-again").addEventListener("click", tryAgain);
  $("copy-code").addEventListener("click", () => copy($("code").dataset.digits || "", $("copy-code")));
  $("copy-link").addEventListener("click", () => copy(location.href, $("copy-link")));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || !session || otherInvite() || $("ask").hidden) return;
    checkAgain();
    refresh();
  });
  count();
  await start();
  setInterval(() => session && !otherInvite() && !$("ask").hidden && refresh(), REFRESH_MS);
  setInterval(() => !$("ask").hidden && checkAgain(), CHECK_POLL_MS);
}

main();
