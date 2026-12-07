# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-mcp's extraction on the owner's Claude subscription (GRAPH_MCP_LLM_PROVIDER=claude-subscription).

What the assistant saves to memory while it chats (the MCP tool add_memory) is read into facts the way the memory
import's episodes are: graphiti's AnthropicClient around graphiti-feeder/subscription_llm.py's client (OpenClaw's
token, the oauth beta header, the Claude Code identity), under the one cap every memory job shares
(graphiti-feeder/subscription_cap.py, state in ./data/graph-subcap):

  * a call is refused, with nothing sent, during a 429 back-off, while the subscription's status is a rejection
    and from the hard stop (SUBSCRIPTION_HARD_STOP, 0.95 of the week) on;
  * an episode does not start while the memory jobs' share of the week (SUBSCRIPTION_FEEDER_SHARE_7D, or the
    owner's own cap from the app) is used up, or while any of the above holds: `held()` says so, and pending.py
    keeps the episode on disk and waits until the weekly reset or until the owner raises his cap;
  * every call's rate-limit headers are charged to the same share as the import's, so chat memory and the import
    together stay inside it.

The two modules are the feeders' own files, mounted read-only (stack/compose.yml: ./graphiti-feeder at /feeder,
the meetings server's claude_subscription.py at /feeder-lib), so the server and the feeders run the same code.
They are loaded by path: /feeder also holds feeder.py, embedding.py, ..., which must not shadow anything here.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

PROVIDER = "claude-subscription"
DEFAULT_MODEL = "claude-haiku-5-5"      # scripts/installer.py GRAPH_ANTHROPIC_MODEL
FEEDER_DIR = "/feeder"
log = logging.getLogger("graphiti_memgraph.subscription")


def on_subscription(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get("GRAPH_MCP_LLM_PROVIDER") or "").strip().lower() == PROVIDER


def _load(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    if not path.is_file():
        raise RuntimeError(f"{path} is missing: graphiti-mcp extracts on the Claude subscription with the feeders' "
                           "modules, mounted from ./graphiti-feeder (stack/compose.yml)")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def modules(env=None):
    """(subscription_cap, subscription_llm) from the feeders' tree (SUBSCRIPTION_LLM_DIR, default /feeder)."""
    env = os.environ if env is None else env
    root = Path(env.get("SUBSCRIPTION_LLM_DIR") or FEEDER_DIR)
    cap = _load("subscription_cap", root / "subscription_cap.py")       # subscription_llm imports it by this name
    return cap, _load("subscription_llm", root / "subscription_llm.py")


def llm_client(env=None):
    """graphiti's AnthropicClient on the subscription, capped (subscription_llm.graphiti_llm)."""
    env = os.environ if env is None else env
    _, llm = modules(env)
    model = (env.get("GRAPH_MCP_LLM_MODEL") or "").strip() or DEFAULT_MODEL
    client, cap = llm.graphiti_llm(env, model)
    log.warning("graph extraction on the Claude subscription (%s), under the memory jobs' share of the week "
                "(%.0f%%) and the hard stop (%.0f%%); no API key is used", model, cap.cfg.share_cap * 100,
                cap.cfg.hard_stop * 100)
    return client


def held(env=None, clock=None):
    """(reason, until) while no episode may start on the subscription, else None. Off the subscription: None.
    The memory jobs' share counts here (an episode that starts finishes, as the feeders' do); a new pause is logged
    once by the cap itself."""
    env = os.environ if env is None else env
    if not on_subscription(env):
        return None
    cap_mod, _ = modules(env)
    cap = cap_mod.Cap(cap_mod.Config(env), clock=clock)
    try:
        cap.check(share=True)
    except cap_mod.CapPaused as exc:
        return exc.reason, exc.until
    return None


def episode_done(env=None) -> None:
    """Count one episode extracted on the subscription in this window, as the feeders do."""
    env = os.environ if env is None else env
    if on_subscription(env):
        cap_mod, _ = modules(env)
        cap_mod.Cap(cap_mod.Config(env)).episode_done()
