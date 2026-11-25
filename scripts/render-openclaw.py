#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Render the gateway config (openclaw.json) from instance settings.

    render-openclaw.py                    print the rendered config
    render-openclaw.py --write PATH       write it (refuses to overwrite; --force replaces)
    render-openclaw.py --compare PATH     list the key paths where PATH differs from the render
    render-openclaw.py --update PATH      set only the settings-derived keys in an existing file
                                          (after AUTH_MODE, STACK_NET, model or module changes)

openclaw/openclaw.template.json holds everything that is the same on every installation; the
settings below fill in the rest. --compare prints key paths only, never values, and ignores the
sections the gateway writes itself (`meta`, `wizard`). Settings and defaults: docs/PACKAGING.md §7.
"""
from __future__ import annotations

import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402

TEMPLATE = os.path.join(ROOT, "openclaw", "openclaw.template.json")
RUNTIME_SECTIONS = ("meta", "wizard")          # written by the gateway, not by us
EXEC_MODES = ("deny", "allowlist", "ask", "auto", "full")
DEFAULT_STACK_NET = "10.213.7"                # stack/compose.yml; the auth proxy is always .2
SUSLIK_GATEWAY_ADDR_SUFFIX = ".106"           # the Suslik gateway's fixed address on network `suslik`


def _on(value: str) -> bool:
    return value.strip().lower() in ("1", "on", "true", "yes")


def control_ui_origins(get, get_list) -> list[str]:
    explicit = get_list("CONTROL_UI_ORIGINS")
    if explicit:
        return explicit
    if get("AUTH_MODE", "local") == "domain":
        return [f"https://{get('DOMAIN')}"]
    port = get("EDGE_HTTP_PORT", "8080")
    return [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]


def render(get=settings.get, get_list=settings.get_list, template: dict | None = None) -> dict:
    """The config for the given settings accessors. Pure apart from reading the template."""
    if template is None:
        with open(TEMPLATE, encoding="utf-8") as f:
            template = json.load(f)
    cfg = copy.deepcopy(template)
    modules = set(get_list("MODULES"))

    # Telegram is optional: without an owner the channel stays off and nobody is allowed in.
    owner = get("TELEGRAM_OWNER_ID")
    tg = cfg["channels"]["telegram"]
    tg["enabled"] = bool(owner)
    tg["allowFrom"] = tg["groupAllowFrom"] = [str(owner)] if owner else []
    # A self-hosted Bot API server (or the mock the install test uses). Unset = api.telegram.org.
    api_root = get("TELEGRAM_API_ROOT")
    if api_root:
        tg["apiRoot"] = api_root.rstrip("/")
        if _on(get("TELEGRAM_API_PRIVATE", "off")):
            tg["network"] = {"dangerouslyAllowPrivateNetwork": True}

    agent = cfg["agents"]
    agent["defaults"]["model"]["primary"] = get("BOT_MODEL", agent["defaults"]["model"]["primary"])
    # What OpenClaw switches to when the primary fails (a 403/404 for a model the key may not use
    # included), and its model for titles and other short tasks: setup chooses both (ai_models.py).
    # Unset: no fallback, and OpenClaw's own small model of the primary's provider.
    fallbacks = get_list("BOT_FALLBACK_MODELS")
    if fallbacks:
        agent["defaults"]["model"]["fallbacks"] = fallbacks
    if get("BOT_UTILITY_MODEL"):
        agent["defaults"]["utilityModel"] = get("BOT_UTILITY_MODEL")
    agent["defaults"]["thinkingDefault"] = get("BOT_THINKING", agent["defaults"]["thinkingDefault"])
    identity = agent["entries"]["main"]["identity"]
    identity["name"] = get("BOT_IDENTITY_NAME", identity["name"])
    provider, _, model_id = agent["defaults"]["model"]["primary"].partition("/")
    base_url = get("BOT_LLM_BASE_URL")
    if base_url:
        # Any OpenAI-compatible endpoint (Ollama, LM Studio, vLLM, a gateway of your own):
        # BOT_MODEL=<provider>/<model id>, key in secrets.env as BOT_LLM_API_KEY.
        if not model_id:
            raise SystemExit("render-openclaw: BOT_LLM_BASE_URL needs BOT_MODEL=<provider>/<model id>")
        cfg.setdefault("models", {}).setdefault("providers", {})[provider] = {
            "baseUrl": base_url.rstrip("/"), "apiKey": "${BOT_LLM_API_KEY}",
            "api": get("BOT_LLM_API", "openai-completions"),
            "models": [{"id": model_id, "name": model_id, "reasoning": False, "input": ["text"],
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        "contextWindow": int(get("BOT_LLM_CONTEXT", "128000")), "maxTokens": 8192}]}
    else:
        # A bundled provider other than the template's (openai, deepseek, openrouter, ...), for the
        # primary model, its fallbacks and the utility model alike.
        refs = [agent["defaults"]["model"]["primary"], *fallbacks, get("BOT_UTILITY_MODEL")]
        for name in dict.fromkeys(r.partition("/")[0] for r in refs if "/" in r):
            if name not in cfg["plugins"]["allow"]:
                cfg["plugins"]["allow"].append(name)
                cfg["plugins"]["entries"][name] = {"enabled": True}

    gw = cfg["gateway"]
    # Only these addresses may vouch for a signed-in user. A whole subnet here lets any container
    # on it claim to be the owner. The auth proxy is always .2; the Suslik gateway is .106 and
    # is trusted only while its module is on.
    explicit = get_list("GATEWAY_TRUSTED_PROXIES")
    if explicit:
        gw["trustedProxies"] = explicit
    else:
        net = get("STACK_NET", DEFAULT_STACK_NET)
        gw["trustedProxies"] = [net + ".2"] + ([net + SUSLIK_GATEWAY_ADDR_SUFFIX] if "suslik" in modules else [])
    gw["controlUi"]["basePath"] = get("CONTROL_UI_PATH", "/secure/bot/admin")
    gw["controlUi"]["allowedOrigins"] = control_ui_origins(get, get_list)

    skills = cfg["skills"]["entries"]
    skills["exit-node"]["enabled"] = "tailnet" in modules
    for name in get_list("BOT_SKILLS"):
        skills[name] = {"enabled": True}
    for name in get_list("BOT_SKILLS_OFF"):
        skills[name] = {"enabled": False}

    mode = get("EXEC_MODE", "ask")
    if mode not in EXEC_MODES:
        raise SystemExit(f"render-openclaw: EXEC_MODE must be one of {', '.join(EXEC_MODES)}")
    cfg["tools"]["exec"]["mode"] = mode

    browser = cfg["browser"]
    browser["enabled"] = _on(get("BROWSER_ENABLED", "on"))
    proxy = get("BROWSER_PROXY", "socks5://ts-openclaw:1055" if "tailnet" in modules else "")
    browser["extraArgs"] = [f"--proxy-server={proxy}"] if proxy else []
    browser["ssrfPolicy"]["dangerouslyAllowPrivateNetwork"] = _on(get("BROWSER_PRIVATE_NETWORK", "off"))
    return cfg


def differing_paths(a, b, path: str = "") -> list[str]:
    """Key paths at which two JSON values differ. Values themselves are never returned."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            p = f"{path}.{k}" if path else k
            if k not in a:
                out.append(f"{p}  (only in the file)")
            elif k not in b:
                out.append(f"{p}  (only in the render)")
            else:
                out += differing_paths(a[k], b[k], p)
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differing_paths(x, y, f"{path}[{i}]")]
    return [] if a == b else [path]


def compare(rendered: dict, path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        other = json.load(f)
    strip = lambda d: {k: v for k, v in d.items() if k not in RUNTIME_SECTIONS}  # noqa: E731
    return differing_paths(strip(rendered), strip(other))


# Key paths that follow from the settings. --update copies exactly these into an existing
# file and leaves everything else (what the gateway or the owner wrote) alone.
OWNED_PATHS = (
    "channels.telegram.enabled", "channels.telegram.allowFrom", "channels.telegram.groupAllowFrom",
    "channels.telegram.apiRoot",
    "channels.telegram.network", "agents.defaults.model.primary", "agents.defaults.thinkingDefault",
    "agents.entries.main.identity.name", "models.providers", "plugins.allow",
    "gateway.trustedProxies", "gateway.controlUi.basePath", "gateway.controlUi.allowedOrigins",
    "tools.exec.mode", "browser.enabled", "browser.extraArgs",
    "browser.ssrfPolicy.dangerouslyAllowPrivateNetwork",
)
_MISSING = object()


def _dig(d, path: str):
    for key in path.split("."):
        if not isinstance(d, dict) or key not in d:
            return _MISSING
        d = d[key]
    return d


def update(existing: dict, rendered: dict, get_list=settings.get_list) -> list[str]:
    """Copy the settings-derived keys of `rendered` into `existing`; returns the paths changed."""
    paths = list(OWNED_PATHS) + ["skills.entries.exit-node.enabled"]
    # set by setup, else left to the owner (an unset setting does not remove what is there)
    paths += [p for p in ("agents.defaults.model.fallbacks", "agents.defaults.utilityModel")
              if _dig(rendered, p) is not _MISSING]
    paths += [f"skills.entries.{n}" for n in get_list("BOT_SKILLS") + get_list("BOT_SKILLS_OFF")]
    paths += [f"plugins.entries.{p}" for p in rendered["plugins"]["entries"]
              if p not in existing.get("plugins", {}).get("entries", {})]
    changed = []
    for path in paths:
        new, old = _dig(rendered, path), _dig(existing, path)
        if new == old:
            continue
        *parents, leaf = path.split(".")
        node = existing
        for key in parents:
            node = node.setdefault(key, {})
        if new is _MISSING:
            node.pop(leaf, None)
        else:
            node[leaf] = copy.deepcopy(new)
        changed.append(path)
    return changed


def _write(cfg: dict, path: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    cfg = render()
    if argv[:1] == ["--update"] and len(argv) == 2:
        with open(argv[1], encoding="utf-8") as f:
            existing = json.load(f)
        changed = update(existing, cfg)
        if changed:
            _write(existing, argv[1])
        print("\n".join(f"updated {p}" for p in changed) or "up to date")
        return 0
    if argv[:1] == ["--compare"] and len(argv) == 2:
        diffs = compare(cfg, argv[1])
        print("\n".join(diffs) or "equal (apart from meta/wizard)")
        return 1 if diffs else 0
    if argv[:1] == ["--write"] and len(argv) in (2, 3):
        if os.path.exists(argv[1]) and "--force" not in argv:
            print(f"{argv[1]} exists; not overwriting (pass --force)", file=sys.stderr)
            return 1
        _write(cfg, argv[1])
        return 0
    if argv:
        print(__doc__)
        return 2
    json.dump(cfg, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
