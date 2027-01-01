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

The descriptions' part (docs: the one extension standard, §4.8) is merged in: extension_gen.openclaw over the
checkout's descriptions and the extensions registry.json lists as on (channels, MCP servers, skill switches); the
settings still win (BOT_SKILLS, BOT_SKILLS_OFF, channels.telegram).

The plugins installed in the gateway's `extensions` directory (next to openclaw.json; suslik-cards goes there with
suslik/deploy/install-openclaw-plugin.sh) are allowed and enabled. --update never takes a plugin out of
`plugins.allow`, and keeps the keys of an MCP server's entry that the render does not set (connectionTimeoutMs, ...).
"""
from __future__ import annotations

import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402

sys.path.insert(1, os.path.join(ROOT, "scripts"))

TEMPLATE = os.path.join(ROOT, "openclaw", "openclaw.template.json")
RUNTIME_SECTIONS = ("meta", "wizard")          # written by the gateway, not by us
EXEC_MODES = ("deny", "allowlist", "ask", "auto", "full")
DEFAULT_STACK_NET = "10.213.7"                # stack/compose.yml; the auth proxy is always .2
SUSLIK_PLUGIN = "suslik-cards"                # ours: the only one allowed to read the conversation
SUSLIK_GATEWAY_ADDR_SUFFIX = ".162"           # the Suslik gateway's fixed address on network `suslik`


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


def registry_on(get=settings.get) -> set[str]:
    """The ids registry.json lists as on (MYBOT_STATE_DIR/connectors/registry.json, found as its other readers find
    it: CONNECTORS_REGISTRY, MYBOT_STATE_DIR, the stack's DATA_DIR home, ~/.local/state/suslik). None there, a v1
    list, or a file that does not read: nothing is on."""
    path = os.environ.get("CONNECTORS_REGISTRY")
    if not path:
        state = os.environ.get("MYBOT_STATE_DIR") or (
            os.path.join(get("DATA_DIR"), "home", ".local", "state", "suslik") if get("DATA_DIR")
            else os.path.join(os.path.expanduser("~"), ".local", "state", "suslik"))
        path = os.path.join(state, "connectors", "registry.json")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return set()
    entries = doc.get("extensions") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return set()
    return {e["id"] for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str) and e.get("on") is True}


def extension_fragment(get=settings.get) -> dict:
    """extension_gen.openclaw over the checkout's descriptions and what registry.json lists as on, plus the MCP servers
    of the owner's own modules that are on (owner_mcp). Descriptions that do not load leave the descriptions' part
    empty (said on stderr): the config is then the settings' alone."""
    try:
        import connectors_registry
        import extension_gen
        ext = extension_gen.openclaw(connectors_registry.catalogue(connectors_registry.Roots()), registry_on(get))
    except Exception as e:                                  # noqa: BLE001
        print(f"render-openclaw: the descriptions did not load ({e.__class__.__name__}); none of them is merged",
              file=sys.stderr)
        ext = {"channels": {}, "mcp": {}, "skills": {}}
    ext["mcp"].update({k: v for k, v in owner_mcp().items() if k not in ext["mcp"]})
    return ext


def owner_mcp() -> dict:
    """The assistant's entries of the owner's modules' MCP servers (scripts/owner_modules.py): the connectors proxy's
    address, without a credential. A module that is refused is left out (said on stderr)."""
    try:
        import owner_modules
        mods, refused = owner_modules.enabled()
    except Exception as e:                                  # noqa: BLE001
        print(f"render-openclaw: the owner's modules did not load ({e.__class__.__name__}); none is merged", file=sys.stderr)
        return {}
    for line in refused:
        print(f"render-openclaw: owner module {line}", file=sys.stderr)
    return owner_modules.openclaw(mods)


def installed_plugins(openclaw_dir: str) -> list[str]:
    """The ids of the plugins installed in `openclaw_dir`/extensions (each a directory with an openclaw.plugin.json
    carrying its `id`), sorted. A manifest that does not read is skipped (said on stderr)."""
    root = os.path.join(openclaw_dir, "extensions")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    out = []
    for name in names:
        manifest = os.path.join(root, name, "openclaw.plugin.json")
        if not os.path.isfile(manifest):
            continue
        try:
            with open(manifest, encoding="utf-8") as f:
                pid = json.load(f).get("id")
        except (OSError, ValueError, AttributeError):
            pid = None
        if isinstance(pid, str) and pid:
            out.append(pid)
        else:
            print(f"render-openclaw: extensions/{name}/openclaw.plugin.json has no readable id; not allowed",
                  file=sys.stderr)
    return list(dict.fromkeys(out))


def _merge_fragment(cfg: dict, ext: dict) -> None:
    """The descriptions' part: a channel's extension that is off switches it off (on leaves the settings' choice),
    MCP servers are added, skill switches set (before the settings' BOT_SKILLS and BOT_SKILLS_OFF, which win)."""
    for name, entry in ext.get("channels", {}).items():
        node = cfg.setdefault("channels", {}).setdefault(name, {})
        node["enabled"] = bool(entry["enabled"]) and node.get("enabled", True) is not False
    for name, entry in ext.get("mcp", {}).items():
        cfg.setdefault("mcp", {}).setdefault("servers", {})[name] = copy.deepcopy(entry)
    for name, entry in ext.get("skills", {}).items():
        cfg["skills"]["entries"][name] = dict(entry)


def render(get=settings.get, get_list=settings.get_list, template: dict | None = None, ext: dict | None = None,
           plugins: list[str] | tuple = ()) -> dict:
    """The config for the given settings accessors. Pure apart from reading the template and, when no fragment `ext`
    (extension_gen.openclaw) is given, the descriptions and registry.json (extension_fragment). `plugins`: the ids of
    the installed plugins (installed_plugins), allowed and enabled."""
    if ext is None:
        ext = extension_fragment(get)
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
    for name in plugins:
        if name not in cfg["plugins"]["allow"]:
            cfg["plugins"]["allow"].append(name)
        cfg["plugins"]["entries"].setdefault(name, {"enabled": True})
    if SUSLIK_PLUGIN in plugins:                   # it puts what his memory knows under his message (docs/MEMORY.md)
        cfg["plugins"]["entries"][SUSLIK_PLUGIN].setdefault("hooks", {})["allowConversationAccess"] = True

    gw = cfg["gateway"]
    # Only these addresses may vouch for a signed-in user. A whole subnet here lets any container
    # on it claim to be the owner. The auth proxy is always .2; the Suslik gateway is .162 and
    # is trusted only while its module is on.
    explicit = get_list("GATEWAY_TRUSTED_PROXIES")
    if explicit:
        gw["trustedProxies"] = explicit
    else:
        net = get("STACK_NET", DEFAULT_STACK_NET)
        gw["trustedProxies"] = [net + ".2"] + ([net + SUSLIK_GATEWAY_ADDR_SUFFIX] if "suslik" in modules else [])
    gw["controlUi"]["basePath"] = get("CONTROL_UI_PATH", "/secure/bot/admin")
    gw["controlUi"]["allowedOrigins"] = control_ui_origins(get, get_list)

    _merge_fragment(cfg, ext)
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
    "browser.ssrfPolicy.dangerouslyAllowPrivateNetwork", "skills.load.extraDirs",
)
_MISSING = object()


def _dig(d, path: str):
    for key in path.split("."):
        if not isinstance(d, dict) or key not in d:
            return _MISSING
        d = d[key]
    return d


def fragment_paths(ext: dict) -> list[str]:
    """The key paths the descriptions' part sets (extension_gen.openclaw)."""
    return ([f"channels.{n}.enabled" for n in ext.get("channels", {})] + [f"mcp.servers.{n}" for n in ext.get("mcp", {})]
            + [f"skills.entries.{n}" for n in ext.get("skills", {})])


def _kept(path: str, new, old):
    """What --update writes at `path`: `new`, except that `plugins.allow` keeps the plugins already allowed (one the
    owner or an install script added is never dropped) and an MCP server's entry keeps the keys the render does not
    set (an owner's connectionTimeoutMs, headers, ...)."""
    if path == "plugins.allow" and isinstance(new, list) and isinstance(old, list):
        return new + [p for p in old if p not in new]
    if path.startswith("mcp.servers.") and isinstance(new, dict) and isinstance(old, dict):
        return {**old, **new}
    return new


def update(existing: dict, rendered: dict, get_list=settings.get_list, ext: dict | None = None) -> list[str]:
    """Copy the settings-derived keys of `rendered` into `existing`, and those the descriptions' part `ext` sets
    (extension_fragment() when not given); returns the paths changed. Nothing else is touched (`tools.deny`, an
    owner's plugins, ...), and plugins.allow and MCP server entries only grow (_kept)."""
    if ext is None:
        ext = extension_fragment()
    paths = list(OWNED_PATHS) + ["skills.entries.exit-node.enabled"]
    paths += [p for p in fragment_paths(ext) if p not in paths]
    # set by setup, else left to the owner (an unset setting does not remove what is there)
    paths += [p for p in ("agents.defaults.model.fallbacks", "agents.defaults.utilityModel")
              if _dig(rendered, p) is not _MISSING]
    paths += [f"skills.entries.{n}" for n in get_list("BOT_SKILLS") + get_list("BOT_SKILLS_OFF")]
    paths += [f"plugins.entries.{p}" for p in rendered["plugins"]["entries"]
              if p not in existing.get("plugins", {}).get("entries", {})]
    # an entry from before Suslik's plugin read his message; the owner's own "false" stays
    paths += [p for p in (f"plugins.entries.{SUSLIK_PLUGIN}.hooks.allowConversationAccess",)
              if _dig(rendered, p) is not _MISSING and _dig(existing, p) is _MISSING
              and p.rsplit(".hooks", 1)[0] not in paths]
    # Suslik's own hooks (openclaw/hooks) are switched on once; one the owner switched off stays off
    paths += [p for p in (f"hooks.internal.entries.{h}" for h in rendered["hooks"]["internal"]["entries"])
              if _dig(existing, p) is _MISSING]
    changed = []
    for path in paths:
        old = _dig(existing, path)
        new = _kept(path, _dig(rendered, path), old)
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
    ext = extension_fragment()
    # the gateway's directory: the file's own for --update, --compare and --write, else the settings'
    home = os.path.dirname(os.path.abspath(argv[1])) if len(argv) >= 2 else settings.openclaw_home(ROOT)
    cfg = render(ext=ext, plugins=installed_plugins(home))
    if argv[:1] == ["--update"] and len(argv) == 2:
        with open(argv[1], encoding="utf-8") as f:
            existing = json.load(f)
        changed = update(existing, cfg, ext=ext)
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
