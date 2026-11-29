#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Garmin's sync entry (the connectors tick, scripts/garmin-sync.sh, the old garmin-sync/sync.py shim, the apps' first
sync): the owner's Garmin Connect data into the garmin skill's store, through the connector framework (connectors spec §7).

    garmin_run.py

Under the old sync's own lock (MYBOT_STATE_DIR/garmin/sync.lock), so two syncs never run at once:
  1. while garmin/credentials.json exists (the plain login of the old layout), scripts/garmin_migrate.py moves it
     into the vault, in place; its test sync is one run of the connector from the moved session;
  2. then one run of the Garmin connector: in the connector sandbox when the stack's egress proxy and docker proxy are
     there (scripts/connectors_run.py), else (a stackless installation, a user timer with no stack network) the same adapter in
     this process, as trusted catalog code, with the same rules: from the saved session, the sealed password opened
     only when Garmin rejects it, the store published the same way. That run makes no memory episodes: those need the sandbox.
Exit 0 when the run worked, 1 when not (the apps show why), 0 when paused in the apps or another run holds the lock.
"""
from __future__ import annotations

import fcntl
import importlib.util
import os
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import connectors_run as cr  # noqa: E402
import garmin_migrate  # noqa: E402
from connector_vault import Vault, VaultError  # noqa: E402
from connectors.engine import out  # noqa: E402
from connectors.engine.fetch import Failed, NeedsSignin  # noqa: E402
from connectors.engine.run import AdapterContext  # noqa: E402


def old_state_dir() -> str:
    return os.environ.get("GARMIN_STATE_DIR") or os.path.join(
        os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik"), "garmin")


GARMIN = "garmin"                      # this module is the one connector's: its id
HOST_MODE = "SUSLIK_GARMIN_HOST_MODE"


def in_stack(env: "cr.Env") -> bool:
    """Where the sync runs: True in the connector sandbox, False in this process. Never inferred from what is missing:
    only a stackless installation's timer says it has no stack (garmin-sync.service sets SUSLIK_GARMIN_HOST_MODE=1). Anywhere
    else a sandbox that is not available is an error, never an unsandboxed run."""
    if os.environ.get(HOST_MODE) == "1":
        return False
    if env.docker is not None or env.control is not None:
        return True
    if env.paths.control and os.path.exists(env.paths.control) and os.environ.get("DOCKER_HOST"):
        return True
    raise RuntimeError("the sandbox is not available")


def run_once(env: "cr.Env", state_dir: str | None = None, wait: bool = False, cid: str = GARMIN) -> "cr.RunResult | None":
    """One locked sync; None when another sync holds the lock, or the owner paused it in the apps."""
    state_dir = state_dir or old_state_dir()
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    with open(os.path.join(state_dir, "sync.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB if not wait else fcntl.LOCK_EX)
        except BlockingIOError:
            print("garmin-sync: another sync is running")
            return None
        if env.is_paused(cid):
            return None
        if os.path.exists(os.path.join(state_dir, garmin_migrate.CREDS)) or os.path.exists(
                os.path.join(state_dir, garmin_migrate.BACKUP)):
            if migrate(env, state_dir, cid) != 0:
                return cr.RunResult("failed")
        try:
            if in_stack(env):
                return cr.run(cid, reason="schedule", env=env, wait=wait)
            return run_host(env, cid)
        except RuntimeError as e:
            print(f"garmin-sync: {e}" if str(e) == "the sandbox is not available" else
                  "garmin-sync: RuntimeError: the run could not be made", file=sys.stderr)
            return cr.RunResult("failed")
        except (ValueError, OSError) as e:
            print(f"garmin-sync: {e.__class__.__name__}: the run could not be made", file=sys.stderr)
            return cr.RunResult("failed")


def migrate(env: "cr.Env", state_dir: str, cid: str = GARMIN) -> int:
    """Move the plain login into the vault (0 on success). A failed attempt has put everything back: the login file
    and its session are as they were, and the next run tries again."""
    def sync() -> bool:
        return (cr.run(cid, reason="migration", env=env).state == "ok" if in_stack(env)
                else run_host(env, cid).state == "ok")

    try:
        result = garmin_migrate.migrate(state_dir, Vault(env.paths.key, env.paths.root), env.paths.root, sync)
    except (VaultError, cr.Busy, ValueError, RuntimeError, OSError) as e:
        result = f"kept-old: {e.__class__.__name__}"
    print(f"garmin-sync: migration: {result}")
    return 1 if result.startswith("kept-old") else 0


def run_host(env: "cr.Env", cid: str = GARMIN) -> "cr.RunResult":
    """The Garmin adapter in this process (no sandbox), under the orchestrator's run lock, with the orchestrator's rules
    for the sealed login and for publishing the store."""
    paths = env.paths
    with cr.flocked(os.path.join(paths.root, ".run.lock"), wait=True, timeout=cr.TIMEOUT_S + 120):
        defn = cr.load_definition(cid, paths, sandbox=False)    # no sandbox user to open the session to
        base = os.path.join(paths.root, cid)
        started = out.iso(out.utc_now())
        seen = cr.hand_in_store(paths, base, defn)
        spec = importlib.util.spec_from_file_location("cx_garmin_adapter", os.path.join(paths.catalog, cid, "adapter.py"))
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)

        def attempt(secret: dict) -> tuple[str, str]:
            ctx = AdapterContext(Path(base, "state"), Path(base, "out"), secret, sandboxed=False)
            try:
                adapter.fetch(ctx)
                return "ok", "ok"
            except NeedsSignin as e:
                return "needs_signin", f"needs_signin: {e.sentence.rstrip('.')}"
            except Failed as e:
                return "failed", f"failed: {e.sentence.rstrip('.')}"
            except Exception as e:  # noqa: BLE001 - the class only: its text may quote the login
                return "failed", f"failed: the adapter stopped on an unexpected {e.__class__.__name__}"

        state, result = attempt({})
        if state == "needs_signin" and not cr.signin_blocked(base):
            try:
                line = cr.login_line(cid, defn, env)
            except VaultError:
                line = None
            if line:
                import json
                state, result = attempt(json.loads(line))
                if state == "needs_signin":
                    cr.block_signin(base)
        cr.write_status(base, result, [], at=started)
        cr.publish_store(paths, base, state, {"result": result}, seen, defn)
        return cr.RunResult(state)


def main(env: "cr.Env | None" = None, state_dir: str | None = None) -> int:
    try:
        result = run_once(env or cr.default_env(), state_dir, wait=True)
    except cr.Busy:
        print("garmin-sync: another connector run is in progress; try again later", file=sys.stderr)
        return 1
    if result is None:
        return 0
    print(f"garmin-sync: {result.state}, {result.episodes} new episode(s)")
    return 0 if result.state == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
