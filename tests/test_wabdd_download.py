# SPDX-License-Identifier: AGPL-3.0-only
"""whatsapp-importer/wabdd_download.py: WHATSAPP_APP=business asks Google as the WhatsApp Business app.
The third-party modules are stand-ins (the importer image has the real ones)."""
import importlib.util
import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(monkeypatch, app):
    calls = []
    gps = types.SimpleNamespace(_perform_auth_request=lambda data, proxies=None: calls.append(data) or {"Auth": "x"})
    download = types.SimpleNamespace(main=lambda *a, **k: None)
    for name, mod in {"gpsoauth": gps, "inquirer": types.SimpleNamespace(prompt=None), "wabdd": types.ModuleType("wabdd"),
                      "wabdd.commands": types.ModuleType("wabdd.commands"),
                      "wabdd.commands.download": types.SimpleNamespace(download=download)}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setenv("WHATSAPP_APP", app)
    spec = importlib.util.spec_from_file_location("wabdd_download", os.path.join(ROOT, "whatsapp-importer", "wabdd_download.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return gps, calls


REQ = {"app": "com.whatsapp", "service": "oauth2:https://www.googleapis.com/auth/drive.appdata", "Token": "t"}


def test_business_asks_as_the_business_app(monkeypatch):
    gps, calls = _load(monkeypatch, "business")
    gps._perform_auth_request(dict(REQ), None)
    assert calls[-1]["app"] == "com.whatsapp.w4b" and calls[-1]["Token"] == "t"
    gps._perform_auth_request({"app": "other", "service": "x"}, None)        # anything else is left alone
    assert calls[-1]["app"] == "other"


def test_the_ordinary_app_is_unchanged(monkeypatch):
    gps, calls = _load(monkeypatch, "")
    gps._perform_auth_request(dict(REQ), None)
    assert calls[-1]["app"] == "com.whatsapp"


def test_an_unknown_app_stops(monkeypatch):
    with pytest.raises(SystemExit):
        _load(monkeypatch, "personal")
