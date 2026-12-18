// SPDX-License-Identifier: AGPL-3.0-only
// The asker page (the circles design, §7.1 and §9.1). Static and hash-pinned: every word is in words.js, and the page
// takes only enums, ids and owner-signed objects from /v1/*, which it verifies itself (lib.js) against the approver
// chain from the genesis fingerprint its invite link pinned. It never labels text as the owner's unless that check
// passed.
import * as L from "./lib.js";
import { WORDS, fillParts, pickLang } from "./words.js";

const MAX = 1000;
const KEY = "suslik-asker-v1";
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
let holdingText = "";
let chain = null;
let revoked = new Set();
let session = null;
let pinState = "ok";            // ok | none (never saw a fragment) | reset (a link with another fingerprint)
let otherLink = false;          // this load's link is a fresh invite for another asker than the pinned one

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
function fmtDate(ms) {
  return new Intl.DateTimeFormat(navigator.language || lang, { weekday: "short", day: "numeric", month: "short", hour: "2-digit",
                                         minute: "2-digit" }).format(new Date(ms));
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

// a panel's line: the parts of a line of words (say), or nothing to hide it
function show(id, parts) {
  const e = $(id);
  e.hidden = !parts?.length;
  if (!e.hidden) e.querySelector("p").replaceChildren(...parts);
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
    if (chain) {
      const w = await L.ownerWords(doc.words, chain, lang, revoked);
      if (w.name) ownerName = w.name;
      if (w.holding !== null) holdingText = w.holding;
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
    c = await navigator.credentials.create({ publicKey: {
      challenge: L.unb64u(opt.doc.nonce), rp: { id: opt.doc.rp_id, name: "Suslik" },
      user: { id: L.unb64u(opt.doc.user_id), name: `Suslik ${ownerName || ""}`.trim(), displayName: "Suslik" },
      pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      authenticatorSelection: { residentKey: "required", userVerification: "required" },
      attestation: "none", timeout: 120000 } });
  } catch {
    return fail("cancelled");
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
  if (opt.status !== 200) return fail(why(opt.status, "link_dead"));
  let c;
  try {
    c = await navigator.credentials.get({ publicKey: { challenge: L.unb64u(opt.doc.nonce), rpId: opt.doc.rp_id,
                                                         userVerification: "required", timeout: 120000 } });
  } catch {
    return fail("cancelled");
  }
  const r = await api("POST", "/v1/webauthn/login", { nonce: opt.doc.nonce, ...credJSON(c) });
  if (r.status !== 200) return fail(why(r.status, "link_dead"));
  if (store.credId !== c.id) {
    store.credId = c.id;                    // a synced passkey: its public key is not here, so no code on this one
    delete store.credPub;
    save(store);
  }
  await start();
}

async function assertion(kind, objSha256) {
  const opt = await api("POST", kind === "ask" ? "/v1/asks/options" : "/v1/push/options", { x: 1 });
  if (opt.status !== 200) return { error: why(opt.status, "error") };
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
  try {
    const a = await assertion("ask", h);
    if (a.error) return fail(a.error);
    const r = await api("POST", "/v1/asks", { ask, assertion: a.assertion });
    if (r.status !== 200) {
      const error = r.doc?.error;
      if (error === "tz") {                              // a zone that does not exist: the form stops naming it too
        tz = "";
        words();
      }
      return fail(["too_long", "tz", "busy"].includes(error) ? error : why(r.status, "error"));
    }
    store.history = [...(store.history || []), { id: r.doc.ask, ask, h, at: Date.now() }].slice(-100);
    save(store);
    $("question").value = "";
    count();
    show("message", null);
    show("holding", holdingText ? owned(holdingText) : say("holding"));
    await refresh();
  } finally {
    $("send").disabled = false;
    $("send").textContent = W.send;
  }
}

// A dead link and a front desk that can't be reached end the page: their heading and its note alone, with no owner
// name (§9.1), and for the front desk a way to ask again.
const FINAL = new Set(["link_dead", "down"]);
// The page's panels, each shown by the state it belongs to.
const PANELS = ["intro", "intro-note", "again", "signin", "ask", "device", "history", "nopasskey", "reset", "other", "newdevice",
                "notify-box"];
// The line for a failed request: the front desk unreachable, or a rate limit, the edge's and desk-gate's alike (both
// answer 429 {"error":"rate"}, and the page shows one line for both, §9.1); otherwise the caller's own.
function why(status, otherwise) {
  return status === 0 ? "down" : status === 429 ? "rate" : otherwise;
}

// The page shows something of its own: the line for one whose scripts never came goes.
function ready() {
  $("stuck").hidden = true;
}

function fail(key) {
  ready();
  if (FINAL.has(key)) {
    for (const id of PANELS) $(id).hidden = true;
    $("message").hidden = true;
    $("again").hidden = key !== "down";
    return heading(key);
  }
  show("message", say(key));
  // the time zone's sentence once: the form's note says it until the message card does
  document.querySelector("[data-w=tz_note]").hidden = key === "tz";
}

// The page's one heading, the state's own, and under it the line its words pair with it (`<key>_note`), if any.
function heading(key) {
  const h = $("intro");
  const note = $("intro-note");
  h.dataset.w = key;
  h.replaceChildren(...say(key));
  h.hidden = false;
  note.hidden = !(`${key}_note` in W);
  if (!note.hidden) {
    note.dataset.w = `${key}_note`;
    note.replaceChildren(...say(note.dataset.w));
  }
}

// The name an invite link carries (lib.js decodeInviteName cleaned it), as plain text in an isolated run, labelled as
// the link's: anyone can forge a link, so it never stands for the owner's signed name.
function linkName(name) {
  const p = $("link-name");
  p.replaceChildren();
  p.hidden = !name;
  if (!name) return;
  const [before, after = ""] = W.name_from_link.split("{name}");
  p.append(before, isolated(name), after);
}

function count() {
  const n = $("question").value.length;
  $("counter").replaceChildren(...say("counter", { n }));
  $("counter").classList.toggle("warn", n > MAX);
}

// ── states ──
function answerBox(text, auto, when) {
  const box = el("div", auto ? "answer auto" : "answer");
  box.append(el("p", "label", say(auto ? "from_auto" : "from_owner")), el("p", "a", text));
  if (auto) box.append(el("p", "state", say("auto_note")));
  if (when) box.append(el("p", "state", when));
  return box;
}

async function renderAsk(item) {
  // matched by id alone, and checked against the hash this page kept when it asked: never the gate's ask_sha256
  const mine = (store.history || []).find((x) => x.id === item.id);
  const card = el("section", "card");
  if (mine) {
    card.append(el("p", "label", W.you_asked), el("p", "q", mine.ask.text));
  }
  if (item.state === "answered") {
    let why = "missing";
    // an automatic answer carries its envelope instead of the owner's signature (phase 3), and says so
    const auto = item.answer?.auto === true;
    const credSha256 = store.credPub ? L.hex(await L.sha256(L.unb64u(store.credPub))) : null;
    const opts = { chain, askId: mine?.id, askSha256: mine?.h, ask: mine?.ask, asker: store.asker, credSha256,
                   seenHead: store.heads?.[chain?.fingerprint] ?? null, revoked };
    if (chain && store.asker && pinState !== "none" && mine)
      why = auto ? await L.verifyAuto(item.answer, opts) : await L.verifyAnswer(item.answer, opts);
    if (why === "") {
      card.append(answerBox(item.answer.body.text, auto,
                            say("answered", { date: fmtDate(item.answered_at), date2: fmtDate(item.visible_until) })));
      if (mine && !mine.answer) {
        mine.answer = { text: item.answer.body.text, at: item.answered_at, auto };
        save(store);
      }
    } else {
      card.append(el("p", "state", pinState === "none" ? W.new_device : W.unchecked));
    }
  } else if (item.state === "closed") {
    card.append(el("p", "state", W.closed));
  } else if (item.state === "waiting") {
    card.append(el("p", "state", say("waiting")), el("p", "state", say("no_answer_by",
                                                                       { date: fmtDate(item.no_answer_after) })));
  } else {
    card.append(el("p", "state", holdingText ? owned(holdingText) : say("sent")));
  }
  return card;
}

async function refresh() {
  const { status, doc } = await api("GET", "/v1/asks");
  if (status !== 200) return;
  const list = $("asks");
  const cards = await Promise.all((doc.asks || []).slice().reverse().map(renderAsk));
  // answers this browser verified before, now past the gate's 7 days, stay in its own history
  const shown = new Set((doc.asks || []).map((a) => a.id));
  for (const old of (store.history || []).slice().reverse()) {
    if (shown.has(old.id) || !old.answer) continue;
    const card = el("section", "card");
    card.append(el("p", "label", W.you_asked), el("p", "q", old.ask.text), answerBox(old.answer.text, old.answer.auto));
    cards.push(card);
  }
  list.replaceChildren(...cards);
  $("history").hidden = cards.length === 0;
}

async function device() {
  const box = $("device");
  if (session.device === "confirmed") {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const { doc } = await getOnLoad("/v1/nonce");
  const pf = doc?.nonce;
  const p = box.querySelector("p");
  const code = $("code");
  code.hidden = true;
  $("code-why").hidden = true;
  p.replaceChildren(...say("confirm_wait"));
  if (!pf || !chain) return;
  if (!store.credPub) {
    // the owner's signed nonce came, but this browser lost the key the code is made from
    if (await L.ownerChange(pf, chain, "askers", "asker.nonce", revoked)) p.textContent = W.storage_lost;
    return;
  }
  const mine = L.hex(await L.sha256(L.unb64u(store.credPub)));
  const nonce = await L.confirmNonce(pf, chain, store.asker, mine, revoked);
  if (!nonce) return;
  const digits = await L.confirmationCode(L.unb64u(store.credPub), store.asker, nonce);
  p.replaceChildren(...say("confirm_code"));
  code.textContent = `${digits.slice(0, 3)} ${digits.slice(3)}`;
  code.hidden = false;
  $("code-why").replaceChildren(...say("confirm_why"));
  $("code-why").hidden = false;
}

async function notifyOptIn() {
  try {
    const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: L.unb64u(store.vapid) });
    const j = sub.toJSON();
    const s = { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth };
    const a = await assertion("push", await L.dhash(s));
    if (a.error) return fail(a.error);
    const r = await api("POST", "/v1/push", { subscription: s, assertion: a.assertion });
    $("notify-state").textContent = r.status === 200 ? W.notify_on : W.notify_off;
    $("notify-state").hidden = false;
    $("notify").hidden = r.status === 200;
  } catch {
    $("notify-state").textContent = W.notify_off;
    $("notify-state").hidden = false;
  }
}

// ── the page ──
function words() {
  document.documentElement.lang = lang;
  document.title = W.title;
  for (const e of document.querySelectorAll("[data-w]")) {
    e.replaceChildren(...say(!tz && e.dataset.w === "tz_note" ? "tz" : e.dataset.w));
  }
  $("question").placeholder = W.placeholder;
  $("question").maxLength = MAX + 200;
}

async function start() {
  words();
  for (const id of PANELS) $(id).hidden = true;
  if (pinState === "reset") {
    ready();
    $("reset").hidden = false;
    return;
  }
  if (!passkeysWork()) {
    ready();
    $("nopasskey").hidden = false;
    if (/Android/i.test(navigator.userAgent)) {
      const a = $("android");
      a.href = `intent://${location.host}/#Intent;scheme=https;package=com.android.chrome;end`;
      $("android-row").hidden = false;           // the paragraph, so no empty one keeps its margin
    }
    return;
  }
  const s = await getOnLoad("/v1/session");
  if (s.status === 0 || s.status >= 500 || s.status === 429) return fail(why(s.status, "down"));
  dropFragment();
  session = s.status === 200 ? s.doc : null;
  if (pinState === "none") $("newdevice").hidden = false;
  if (!session) {
    ready();
    heading(store.invite ? "heading_invite" : "heading_signin");
    $("signin").hidden = false;
    $("create").hidden = !store.invite;
    $("create-why").hidden = !store.invite;
    $("login").hidden = !!store.invite;
    linkName(store.invite ? store.inviteName : null);
    return;
  }
  // signed in, and this load's link a fresh invite for another asker: this browser is signed in to another invite.
  // It shows that line and Sign out, and nothing of the session's own: no form to ask in the other asker's name, no
  // status, no notices. It neither re-pins nor registers until signed out. A load without the link is as usual.
  if (otherInvite()) {
    ready();
    $("other").hidden = false;
    return;
  }
  // signed in: the owner's name is now only the one he signed, never the link's beside it
  linkName(null);
  if ("inviteName" in store) {
    delete store.inviteName;
    save(store);
  }
  // the chain and the owner's signed words come with a session only (a stranger gets the gate's 404): until then the
  // page names him with its fixed fallback
  if (!(await loadChain())) return fail("down");
  words();
  // the asker id is pinned from the invite link alone: a session for another asker changes nothing here, and its
  // answers then never verify (they are shown as unchecked)
  // each state has its own heading: this one asks for a question, so it stands only over the form that takes one.
  // The invite and sign-in have theirs, a dead link and the front desk down theirs (fail); another invite, a reset
  // and no passkeys show their own card alone
  ready();
  $("ask").hidden = false;
  heading("intro");
  $("question").focus();
  await device();
  await refresh();
  if (store.vapid && "serviceWorker" in navigator && "PushManager" in window) $("notify-box").hidden = false;
}

// The front desk couldn't be reached: the page stays as it is until it answers, and then starts again, with what was
// typed in the form still there.
async function tryAgain() {
  const b = $("try-again");
  b.disabled = true;
  const { status } = await getOnLoad("/v1/session");
  b.disabled = false;
  if (status !== 0 && status < 500) await start();
}

async function main() {
  if (history.state?.tries) history.replaceState(null, "", location.href);      // the scripts came: boot.js's count ends
  words();
  takeFragment();
  words();
  $("question").addEventListener("input", count);
  $("send").addEventListener("click", send);
  $("create").addEventListener("click", register);
  $("login").addEventListener("click", signIn);
  $("reset-go").addEventListener("click", register);
  $("sign-out").addEventListener("click", signOut);
  $("notify").addEventListener("click", notifyOptIn);
  $("try-again").addEventListener("click", tryAgain);
  count();
  await start();
  setInterval(() => session && !otherInvite() && refresh(), 30000);
}

main();
