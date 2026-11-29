# SPDX-License-Identifier: AGPL-3.0-only
"""The checks of tests/connector_process.py, with Python's real events, in a process of their own. Nothing of a tree
is loaded, and every address is this computer's own, should a check ever fail to refuse one."""
import json
import os
import pathlib
import subprocess
import sys

PROCESS = pathlib.Path(__file__).resolve().parent / "connector_process.py"
START = """
import importlib.util, json, os, pathlib, socket, sys
spec = importlib.util.spec_from_file_location("helper", sys.argv[1])
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
root, loaded, outside, denied = sys.argv[2], set(), set(), []
udp, home = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), ("127.0.0.1", 9)      # made before the hook
sys.addaudithook(helper.watcher(root, sys.argv[3], loaded, outside, denied))
"""
NETWORK = START + """
calls = {"socket.__new__": lambda: socket.socket(), "socket.connect": lambda: udp.connect(home),
         "socket.bind": lambda: udp.bind(("127.0.0.1", 0)), "socket.sendto": lambda: udp.sendto(b"", home),
         "socket.sendmsg": lambda: udp.sendmsg([b""], [], 0, home),
         "socket.getaddrinfo": lambda: socket.getaddrinfo("127.0.0.1", 9),
         "socket.gethostbyname": lambda: socket.gethostbyname("127.0.0.1"),
         "socket.gethostbyaddr": lambda: socket.gethostbyaddr("127.0.0.1"),
         "socket.getnameinfo": lambda: socket.getnameinfo(home, socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)}
said = {}
for event, call in calls.items():
    try:
        call()
        said[event] = "done"
    except RuntimeError as e:
        said[event] = str(e)
print(json.dumps({"said": said, "denied": denied, "forbidden": helper.FORBIDDEN}))
"""
LISTING = START + """
shown, seen = os.path.join(root, "connectors", "shown"), {}
for name, look in (("listdir", lambda: os.listdir(shown)), ("scandir", lambda: list(os.scandir(os.fsencode(shown)))),
                   ("glob", lambda: list(pathlib.Path(shown).glob("*")))):
    loaded.clear()
    look()
    seen[name] = sorted(loaded)
os.listdir(sys.argv[3])
print(json.dumps({"seen": seen, "outside": sorted(outside)}))
"""


def run(code, tmp_path):
    root, checkout = tmp_path / "tree", tmp_path / "checkout"
    (root / "connectors" / "shown" / "calendar").mkdir(parents=True)
    checkout.mkdir()
    done = subprocess.run([sys.executable, "-I", "-c", code, str(PROCESS), str(root), str(checkout)], cwd=tmp_path,
                          env={"HOME": str(tmp_path), "LANG": "C.UTF-8"}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def test_each_socket_call_and_name_lookup_is_refused_before_it_happens(tmp_path):
    out = run(NETWORK, tmp_path)
    assert out["said"] == {event: f"not here: {event}" for event in out["said"]} and out["denied"] == list(out["said"])
    assert set(out["said"]) == {event for event in out["forbidden"] if event.startswith("socket.")}


def test_listing_the_shown_folder_is_seen_as_reading_it(tmp_path):
    """Mutant: only opened files are noted."""
    out = run(LISTING, tmp_path)
    shown = os.path.join("connectors", "shown")
    assert set(out["seen"]) == {"listdir", "scandir", "glob"}
    assert all(shown in seen for seen in out["seen"].values()) and out["outside"] == []
