# SPDX-License-Identifier: AGPL-3.0-only
"""linkedin-mcp's own `--login`, with the owner's credentials typed into the form instead of waiting for a person.

Everything else (fresh profile, restore of the old one on failure, cookie export, source state) is the tool's code.
A verification code or captcha cannot be passed here: the login then times out and relogin.py tells the owner.
Credentials come from /run/li-secrets/linkedin-cred.json (JSON with email, password) and are never printed.
"""
import asyncio
import json
import sys

import linkedin_mcp_server.setup as setup

_wait_for_person = setup.wait_for_manual_login


async def _type_credentials_then_wait(page, timeout=300000, **kwargs):
    # kwargs: what the tool passes to its own wait (4.32 adds stop_when: another process signed in); passed on.
    cred = json.load(open("/run/li-secrets/linkedin-cred.json"))
    filled = False
    # LinkedIn's login page carries two copies of the form and the first one is hidden (0x0), so only visible fields.
    password = page.locator("input[type=password]:visible").first
    user = page.locator("input[autocomplete=username]:visible, input[type=email]:visible").first
    try:
        await password.wait_for(state="visible", timeout=45000)
        if await user.count():
            await user.fill(cred["email"])
        await password.fill(cred["password"])
        await password.press("Enter")
        filled = True
    except Exception as e:
        print(f"autologin: form not usable ({type(e).__name__})", flush=True)
    del cred
    if not filled:
        try:
            fields = await page.evaluate("""() => [...document.querySelectorAll('input,button')].map(e =>
                [e.tagName, e.id, e.name, e.type, e.autocomplete, (e.innerText || '').trim().slice(0, 30),
                 !!(e.offsetWidth || e.offsetHeight)].join('|'))""")
            print("autologin: no login form found at", page.url.split("?")[0], fields[:25], flush=True)
        except Exception as e:
            print(f"autologin: no login form found ({type(e).__name__})", flush=True)
        return await _wait_for_person(page, timeout=1000, **kwargs)
    print("autologin: credentials submitted", flush=True)
    await page.wait_for_timeout(8000)
    print("autologin: now at", page.url.split("?")[0], await page.evaluate(
        "() => [...document.querySelectorAll('h1,h2,[role=alert]')].map(e => e.innerText.trim().slice(0, 60))"), flush=True)
    await _wait_for_person(page, timeout=timeout, **kwargs)


setup.wait_for_manual_login = _type_credentials_then_wait
# The viewer brings the window manager; without it the login window is never laid out and every field has zero size.
# Its VNC port stays inside this container (nothing is published).
sys.argv = ["linkedin-mcp", "--login", "--login-viewer", "--login-timeout", sys.argv[1] if len(sys.argv) > 1 else "180"]
from linkedin_mcp_server.__main__ import main  # noqa: E402

main()
