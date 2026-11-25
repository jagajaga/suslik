#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""restore-telegram: passcode-gated web app where a friend logs into Telegram
(official MTProto via tdl, driven over a pty) so we can reconstruct your OLD
account's dialog with them. On successful login it launches a DETACHED worker
(restore-worker.sh) that exports the dialog, renders it into the vault, uploads
media to S3, notifies the control bot, and kills the friend's session. The
worker survives the friend closing the tab.

Stdlib + FastAPI + pexpect only. Binds 127.0.0.1 (Caddy terminates TLS in front).
"""
import os, re, sys, time, uuid, html, threading, subprocess
from pathlib import Path
import pexpect
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

# ROOT is the pipeline's data home; the code (tdl, the worker) sits beside this app in ../bin.
ROOT      = os.environ.get("TG_BACKUP_ROOT") or settings.get("TELEGRAM_BACKUP_DIR")
BIN       = str(Path(__file__).resolve().parents[1] / "bin")
TDL       = f"{BIN}/tdl"
WORKER    = f"{BIN}/restore-worker.sh"
SESS_BASE = f"{ROOT}/data/restore-sessions"
PASSCODE  = os.environ["RESTORE_PASSCODE"]
CHAT_ID   = os.environ.get("RESTORE_CHAT_ID") or settings.get("TELEGRAM_EXPORT_SELF_ID")
if not ROOT or not CHAT_ID:
    sys.exit("restore-app: TELEGRAM_BACKUP_DIR and TELEGRAM_EXPORT_SELF_ID must be set in config/instance.env")
LOGIN_TTL = 600   # seconds a half-finished login may sit before we reap it

# The owner's "this is really my site" photo is instance data, not code: it stays in the data home.
VERIFY_IMG = os.environ.get("RESTORE_VERIFY_IMG") or f"{ROOT}/restore-app/verify.jpg"
os.makedirs(SESS_BASE, exist_ok=True)
app = FastAPI()

@app.get("/restore-telegram/verify.jpg")
def verify_img():
    return FileResponse(VERIFY_IMG)

# token -> {"child": pexpect, "dir": sess_dir, "name": str, "ts": float, "step": str}
SESSIONS = {}
LOCK = threading.Lock()
CURSOR_Q = u"\x1b\\[6n"   # survey TUI device-status (cursor position) query
def log(*a): print("[restore]", *a, flush=True)

def drive(child, patterns, timeout=40):
    """Expect one of `patterns`, transparently answering survey cursor queries.
    Returns the index into `patterns`; len(patterns)=EOF, +1=TIMEOUT."""
    pats = [CURSOR_Q] + list(patterns) + [pexpect.EOF, pexpect.TIMEOUT]
    while True:
        i = child.expect(pats, timeout=timeout)
        if i == 0:
            child.send(u"\x1b[1;1R")      # fake cursor position so survey proceeds
            continue
        return i - 1

def reaper():
    while True:
        time.sleep(60)
        now = time.time()
        with LOCK:
            for tok in [t for t, s in SESSIONS.items() if now - s["ts"] > LOGIN_TTL]:
                s = SESSIONS.pop(tok)
                try: s["child"].terminate(force=True)
                except Exception: pass
                subprocess.run(["rm", "-rf", s["dir"]])
threading.Thread(target=reaper, daemon=True).start()

# ---------- HTML ----------
def page(body, title="Восстановление Telegram"):
    return HTMLResponse(f"""<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{title}</title><style>
:root{{--red:#F24E1E;--orange:#FF7262;--purple:#A259FF;--blue:#1ABCFE;--green:#0ACF83}}
html{{background:#f5f5f7}}
body{{font-family:'Inter',system-ui,-apple-system,sans-serif;max-width:30rem;margin:2.5rem auto;
 padding:1.6rem 1.6rem 2rem;color:#2c2c2c;background:#fff;border-radius:16px;box-shadow:0 10px 40px rgba(0,0,0,.08)}}
.dots{{display:flex;gap:.5rem;margin-bottom:1.1rem}}
.dots i{{width:.85rem;height:.85rem;border-radius:50%;display:inline-block}}
h2{{color:#1e1e1e;margin-top:0}}
label{{font-weight:600;display:block}}
input{{font-size:1rem;padding:.6rem;width:100%;box-sizing:border-box;margin:.35rem 0 1.1rem;
 border:1px solid #e6e6e6;border-radius:8px}}
input:focus{{outline:none;border-color:var(--purple);box-shadow:0 0 0 3px rgba(162,89,255,.18)}}
button{{font-size:1rem;padding:.7rem 1.5rem;background:var(--purple);color:#fff;border:0;border-radius:8px;
 cursor:pointer;font-weight:600}}
button:hover{{background:#8e3ff0}}
.muted{{color:#8a8a8a;font-size:.9rem}} .err{{color:var(--red)}} .ok{{color:var(--green)}} a{{color:var(--blue)}}
figure{{margin:0 0 1.2rem}} img.verify{{max-width:100%;border-radius:10px;display:block}}
figcaption{{margin-top:.4rem}}
</style></head><body>
<div class=dots><i style="background:var(--red)"></i><i style="background:var(--orange)"></i><i style="background:var(--purple)"></i><i style="background:var(--blue)"></i><i style="background:var(--green)"></i></div>
{body}</body></html>""")

def form_start(msg=""):
    e = f"<p class=err>{html.escape(msg)}</p>" if msg else ""
    return page(f"""<h2>Восстановить нашу переписку в Telegram</h2>
<figure><img src="/restore-telegram/verify.jpg" class=verify alt="проверочное фото">
<figcaption class=muted>фотка для проверки, что это реально мой сайт, а не развод</figcaption></figure>
<p class=muted>Это вход в Telegram, чтобы восстановить нашу старую переписку. Сессия используется
только для чтения этого одного чата и <b>удаляется сразу после</b>.</p>{e}
<form method=post action=/restore-telegram/begin>
<label>Пароль, который я дал</label><input name=passcode type=password required>
<label>Номер телефона (с кодом страны, напр. +49…)</label><input name=phone required placeholder="+...">
<button>Получить код</button></form>""")

def form_code(tok, msg=""):
    e = f"<p class=err>{html.escape(msg)}</p>" if msg else ""
    return page(f"""<h2>Введите код</h2>
<p class=muted>Telegram прислал вам код для входа (в приложении или по SMS).</p>{e}
<form method=post action=/restore-telegram/code><input type=hidden name=token value="{tok}">
<label>Код из Telegram</label><input name=code required inputmode=numeric autofocus>
<button>Продолжить</button></form>""")

def form_twofa(tok, msg=""):
    e = f"<p class=err>{html.escape(msg)}</p>" if msg else ""
    return page(f"""<h2>Облачный пароль (2FA)</h2>
<p class=muted>На вашем аккаунте включён облачный пароль (2FA). Введите его, чтобы завершить вход.</p>{e}
<form method=post action=/restore-telegram/twofa><input type=hidden name=token value="{tok}">
<label>Пароль 2FA</label><input name=password type=password required autofocus>
<button>Завершить</button></form>""")

def page_done(name):
    nm = html.escape(name.strip())
    hi = f"Спасибо, {nm}!" if nm else "Спасибо!"
    return page(f"""<h2 class=ok>Готово ✓</h2>
<p>{hi} Переписка сейчас восстанавливается на сервере.
<b>Можете закрыть вкладку</b> — процесс продолжится. Ваша сессия будет автоматически удалена после завершения.</p>""")

# What tdl prints, which is all this form reads: its prompts ("Enter your phone number:", "Enter Code:",
# "Enter 2FA Password:", "Login successfully") and, on a refusal, Telegram's RPC error code
# (PHONE_NUMBER_INVALID, PHONE_CODE_EXPIRED, FLOOD_WAIT_…, PASSWORD_HASH_INVALID): an upper-case
# identifier with underscores, never a sentence to read.
RPC_ERROR = r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b"

# ---------- routes ----------
@app.get("/")
def root(): return RedirectResponse("/restore-telegram")

@app.get("/restore-telegram", response_class=HTMLResponse)
def index(): return form_start()

@app.post("/restore-telegram/begin", response_class=HTMLResponse)
def begin(passcode: str = Form(...), name: str = Form(""), phone: str = Form(...)):
    if passcode != PASSCODE:
        return form_start("Неверный пароль.")
    name = name.strip()[:80]; phone = phone.strip()
    if not re.match(r"^\+\d[\d ]{6,18}$", phone):
        return form_start("Номер должен быть в международном формате, напр. +49123456789.")
    tok = uuid.uuid4().hex
    sess_dir = f"{SESS_BASE}/{tok}"; os.makedirs(sess_dir, exist_ok=True)
    child = pexpect.spawn(f"{TDL} login -T code --storage type=bolt,path={sess_dir}/session.bolt",
                          encoding="utf-8", timeout=60, dimensions=(40, 120))
    try:
        if drive(child, [u"phone number"], 30) != 0:
            raise RuntimeError("no phone prompt")
        child.send(phone.replace(" ", "") + "\r")          # \r = Enter for the survey TUI
        i = drive(child, [u"[Cc]ode:", RPC_ERROR], 60)
    except Exception as ex:
        log("begin exc:", repr(ex)); i = -99
    log("begin phone-result idx:", i)
    if i == 0:
        with LOCK:
            SESSIONS[tok] = {"child": child, "dir": sess_dir, "name": name, "ts": time.time()}
        return form_code(tok)
    try: child.terminate(force=True)
    except Exception: pass
    subprocess.run(["rm", "-rf", sess_dir])
    return form_start("Не удалось отправить код на этот номер (неверный номер или слишком много запросов). Попробуйте ещё раз.")

def _session_authorized(sess_dir):
    """tdl `login` ALSO exits (EOF) on a wrong 2FA password, so EOF != success. Confirm
    the bolt session actually holds a valid auth key before we promise the friend
    anything. Distinguishes a real auth failure ("not authorized") from the brief bolt
    lock held just after the login process exits (retry those)."""
    storage = f"type=bolt,path={sess_dir}/session.bolt"
    for _ in range(5):
        try:
            r = subprocess.run([TDL, "chat", "ls", "--storage", storage],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
        except Exception:
            time.sleep(3); continue
        if r.returncode == 0:
            return True
        err = (r.stderr or b"").decode("utf-8", "replace").lower()
        if "not authorized" in err or "please login" in err:
            return False            # definitive: the login did not take
        time.sleep(3)               # transient (e.g. bolt lock right after login) -> retry
    return False

def _finish(tok, name, child, sess_dir):
    """Login finished -> VERIFY it really succeeded, then launch the detached worker."""
    with LOCK: SESSIONS.pop(tok, None)
    # Wait for tdl to fully exit so it releases the bolt session lock; otherwise the
    # auth check / worker's `chat ls` can't open the session (it runs ms after exit).
    try:
        child.expect(pexpect.EOF, timeout=20)
    except Exception:
        try: child.terminate(force=True)
        except Exception: pass
    # Don't promise success on a half-finished login (e.g. wrong 2FA -> tdl just exits).
    if not _session_authorized(sess_dir):
        log("session NOT authorized after login -> discarding")
        subprocess.run(["rm", "-rf", sess_dir])
        return form_start("Не удалось завершить вход (возможно, неверный облачный пароль 2FA "
                          "или вход не подтверждён). Пожалуйста, начните заново.")
    subprocess.Popen([WORKER, sess_dir, name],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return page_done(name)

@app.post("/restore-telegram/code", response_class=HTMLResponse)
def code(token: str = Form(...), code: str = Form(...)):
    with LOCK: s = SESSIONS.get(token)
    if not s: return form_start("Сессия истекла — начните заново.")
    child, name, sess_dir = s["child"], s["name"], s["dir"]; s["ts"] = time.time()
    child.send(code.strip() + "\r")
    i = drive(child, [u"[Pp]assword:", RPC_ERROR], 45)
    log("code-result idx:", i)
    if i == 1 + 1:  # EOF -> login succeeded (no 2FA)
        return _finish(token, name, child, sess_dir)
    if i == 0:      # password prompt -> 2FA
        return form_twofa(token)
    return form_code(token, "Код не подошёл. Введите ещё раз.")

@app.post("/restore-telegram/twofa", response_class=HTMLResponse)
def twofa(token: str = Form(...), password: str = Form(...)):
    with LOCK: s = SESSIONS.get(token)
    if not s: return form_start("Сессия истекла — начните заново.")
    child, name, sess_dir = s["child"], s["name"], s["dir"]; s["ts"] = time.time()
    child.send(password + "\r")
    i = drive(child, [u"Login successfully", RPC_ERROR], 60)
    log(f"twofa idx={i}")
    if i in (0, 2):  # "Login successfully" OR EOF -> logged in
        return _finish(token, name, child, sess_dir)
    return form_twofa(token, "Неверный пароль. Попробуйте ещё раз.")
