# SPDX-License-Identifier: AGPL-3.0-only
"""The browser speed test: a signed, expiring link; the page; uploads are counted and thrown away."""

import time

from fastapi.testclient import TestClient

from app import speedtest
from app.main import create_app

from helpers import TOKEN, settings


def test_link_page_and_upload(tmp_path):
    s = settings(tmp_path)
    c = TestClient(create_app(s, start_worker=False))
    assert c.post("/v1/speedtest/link").status_code == 401
    r = c.post("/v1/speedtest/link", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    url = r.json()["url"]
    assert "/speedtest?k=" in url and TOKEN not in url and r.json()["expires"] > time.time() + 3600
    key = url.split("k=", 1)[1]
    page = c.get(f"/speedtest?k={key}")
    assert page.status_code == 200 and "Upload speed" in page.text and TOKEN not in page.text
    assert page.headers["cache-control"] == "no-store"
    up = c.post(f"/speedtest/up?k={key}&n=300000", content=b"\0" * 300_000)
    assert up.status_code == 200 and up.json()["bytes"] == 300_000
    assert not list((s.data_dir / "incoming").iterdir())  # nothing stored
    assert c.get("/speedtest?k=bogus").status_code == 403
    forged = key[:-1] + ("1" if key[-1] == "0" else "0")
    assert c.get(f"/speedtest?k={forged}").status_code == 403
    assert c.post("/speedtest/up?k=1.abc", content=b"x").status_code == 403


def test_keys_expire_and_are_bound_to_the_token():
    key, exp = speedtest.make_key("tok-a" * 6, now=1000, ttl_s=60)
    assert speedtest.check_key("tok-a" * 6, key, now=1059)
    assert not speedtest.check_key("tok-a" * 6, key, now=1061)
    assert not speedtest.check_key("tok-b" * 6, key, now=1000)
    assert not speedtest.check_key("tok-a" * 6, None)
