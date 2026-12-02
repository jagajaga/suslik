# SPDX-License-Identifier: AGPL-3.0-only
"""Load scripts/connector.py of one tree in this process alone and ask its handler for answers, without a server or a
container (tests/test_shown_processes.py). Standard input is JSON: {root, checkout, state, settings, secrets,
requests: [[method, path, body text]]}, and optionally `switch` (today's Google switch, made first: true or false) and
`modules` (MODULES values: which jobs the tree's jobs.py runs for each). Standard output is JSON: the answers, what
the fake host was asked to do, and what was tried that must not be: another program, a network connection, or a file
of the real checkout."""
import importlib.util
import io
import json
import os
import sys
import time

FORBIDDEN = ("subprocess.Popen", "os.system", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn",
             "pty.spawn", "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.__new__", "socket.sendto",
             "socket.sendmsg", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo")
LISTS = ("os.listdir", "os.scandir")


def watcher(root, checkout, loaded, outside, denied):
    """An audit hook: it refuses the FORBIDDEN events before they happen (`denied`), and notes what is opened or
    listed in the tree (`loaded`) and what is opened in the checkout (`outside`). It is a test check, not a sandbox.
    It does not see native code that raises no Python event, a process started by a low-level call with none (such
    as _posixsubprocess.fork_exec called directly), or a read that neither opens nor lists, such as os.stat. It does
    not stop files being written: the caller compares the tree, the state and the home before and after, and
    nothing else of the disk."""
    def watch(event, args):
        if event in FORBIDDEN:
            denied.append(event)
            raise RuntimeError(f"not here: {event}")
        if (event == "open" or event in LISTS) and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.path.abspath(os.fsdecode(args[0]))
            if path.startswith(root + os.sep):
                loaded.add(os.path.relpath(path, root))
            elif event == "open" and path.startswith(checkout + os.sep) \
                    and not path.startswith(sys.prefix + os.sep):                                    # not Python's own
                outside.add(os.path.relpath(path, checkout))
    return watch


def main() -> None:
    plan = json.load(sys.stdin)
    root, checkout, real_out = plan["root"], plan["checkout"], sys.stdout
    sys.stdout = sys.stderr                                   # only the result goes to the caller
    sys.dont_write_bytecode = True
    denied, outside, loaded = [], set(), set()
    sys.addaudithook(watcher(root, checkout, loaded, outside, denied))

    spec = importlib.util.spec_from_file_location("connector_of_the_tree", os.path.join(root, "scripts", "connector.py"))
    c = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(c)
    asked, commands, switching = [], [], [False]

    class Host(c.Host):
        """It answers from the plan, and notes every change or command it is asked for."""

        def now(self):
            return 1_800_000_000.0

        def settings(self):
            return dict(plan["settings"])

        def secrets(self):
            return dict(plan["secrets"])

        def exists(self, path):
            return False

    def command(argv):
        """What the stack would answer during a switch; no program is started."""
        commands.append(list(argv))
        base = ["openclaw-gateway", "scheduler", "suslik-gateway", "suslik-connect"]
        if argv[-2:] == ["config", "--services"]:
            google = {"gmail", "calendar"} & set(plan["settings"]["MODULES"].split(","))
            return 0, "\n".join(base + (["google-actions"] if google else []))
        return 0, "\n".join(base) if argv[-4:] == ["ps", "--services", "--status", "running"] else ""

    def noted(name):
        def note(self, *args, **kwargs):
            if switching[0] and name in ("run", "set_settings", "fetch_images"):
                if name == "set_settings":
                    plan["settings"].update(args[0])
                return command(args[0]) if name == "run" else None
            asked.append(name)
            raise RuntimeError(f"not here: {name}")
        return note
    for name in ("run", "spawn", "http", "probe", "write_json", "set_secrets", "set_settings", "makedirs", "remove",
                 "replace", "resolve", "probe_mcp", "fetch_images"):
        assert hasattr(c.Host, name), name
        setattr(Host, name, noted(name))
    # newer connectors only (the session lock of telegram-backup); an older tree's connector has none
    for name in ("locked",):
        if hasattr(c.Host, name):
            setattr(Host, name, noted(name))

    logs = []
    conn = c.Connector(Host(root), state_dir=os.path.join(plan["state"], "connect"), log=logs.append,
                       more_dir=os.path.join(plan["state"], "more"))
    switched = None
    if plan.get("switch") is not None:
        conn.settle_s, switching[0] = 0, True
        started, end = conn.switch("google", plan["switch"]), time.time() + 20
        while conn.busy and time.time() < end:
            time.sleep(0.01)
        switching[0] = False
        switched = {"started": started, "busy": conn.busy, "result": conn.switched, "modules": plan["settings"]["MODULES"],
                    "commands": [[str(a).replace(root, "ROOT") for a in argv] for argv in commands]}
    for name in ("switch", "switch_module", "run_job", "start_login", "set_keys"):
        setattr(conn, name, lambda *a, _name=name, **kw: noted(_name)(None))
    for name in ("set_ext_on", "set_on", "set_memory"):
        setattr(conn.more.registry, name, lambda *a, _name=name, **kw: noted(_name)(None))
    handler, answers = c.make_handler(conn, lambda: "t0ken"), []
    for method, path, body in plan["requests"]:
        h, raw = object.__new__(handler), body.encode()
        h.headers = {"authorization": "Bearer t0ken", "content-length": str(len(raw))}
        h.path, h.rfile = path, io.BytesIO(raw)
        h._send = lambda status, answer: answers.append([status, answer])
        h._route(method)
    jobs = {}
    if plan.get("modules"):
        import jobs as manifest
        jobs = {value: sorted(manifest.running({m for m in value.split(",") if m})) for value in plan["modules"]}
    json.dump({"answers": answers, "switch": switched, "jobs": jobs, "asked": asked, "denied": denied, "outside": sorted(outside), "logs": logs,
               "loaded": sorted(loaded), "busy": conn.busy, "switched": conn.switched, "logins": conn.logins,
               "extensions": conn.extensions().get("extensions")}, real_out)


if __name__ == "__main__":
    main()
