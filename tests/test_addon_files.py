# SPDX-License-Identifier: AGPL-3.0-only
"""Add-ons that read a Google Drive folder (docs/modules/connectors.md "Add-ons"; scripts/addons.py Files,
connectors/engine/addon.py File, openclaw/skills/google-actions/addonfiles.py): only that folder, only what is new or
changed, whole or not at all, and no copy left behind. Over a fake Drive that answers the API's own questions."""
import hashlib
import io
import json
import os
import re
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "openclaw", "skills", "google-actions"))

import test_addons as T  # noqa: E402
from test_addons import addons, definition, orch  # noqa: E402

import addonfiles  # noqa: E402
import gactions  # noqa: E402
import sidecar  # noqa: E402
from connectors.engine import addon as engine  # noqa: E402

parts = T.parts
TOP = "EXAMPLE_folder_id_0001"
FOLDER = addonfiles.FOLDER




class Drive:
    """Files by id: {name, mimeType, parents, data}."""

    def __init__(self):
        self.files = {"ROOT_of_the_drive": dict(name="My Drive", mimeType=FOLDER, parents=[]),
                      TOP: dict(name="Exports", mimeType=FOLDER, parents=["ROOT_of_the_drive"])}
        self.cut = False

    def folder(self, fid, name, parent=TOP):
        self.files[fid] = dict(name=name, mimeType=FOLDER, parents=[parent])

    def put(self, fid, name, parent, data=b"{}", mime="application/json", at="2026-12-01T00:00:00Z"):
        self.files[fid] = dict(name=name, mimeType=mime, parents=[parent], data=data, modifiedTime=at,
                               md5Checksum=hashlib.md5(data).hexdigest(), size=str(len(data)))

    def get(self, url, tok):
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query)
        if u.path.endswith("/files"):
            parents = re.findall(r"'([^']+)' in parents", q["q"][0])
            return {"files": [{"id": i, **{k: v for k, v in f.items() if k != "data"}} for i, f in self.files.items()
                              if set(f["parents"]) & set(parents)]}
        fid = u.path.rsplit("/", 1)[-1]
        fid = "ROOT_of_the_drive" if fid == "root" else fid
        if fid not in self.files:
            raise gactions.NotVisible()
        return {"id": fid, **{k: v for k, v in self.files[fid].items() if k != "data"}}

    def open_url(self, url, tok):
        fid = re.search(r"/files/([^/?]+)", url).group(1)
        return io.BytesIO(self.files[fid]["data"][:-1] if self.cut else self.files[fid]["data"])

    def __call__(self, path, payload):
        try:
            if path == "/addon/files/list":
                return Answer(json.dumps(addonfiles.list_files(payload, get=self.get, token=lambda a: "tok")).encode())
            op = addonfiles.OPERATIONS[path]
            got = op(payload, get=self.get, token=lambda a: "tok", open_url=self.open_url)
        except gactions.ActionError as e:
            raise addons.Refused(e.message) from None
        return Answer(got.stream.read(), got.size, got.mime)


class Answer(io.BytesIO):
    def __init__(self, data, size=None, mime="application/json"):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data) if size is None else size), "Content-Type": mime}


def likes(*items):
    return json.dumps({"likes": [{"title": f"t{i}", "href": f"https://social.example.com/p/{i}", "timestamp": 1796083200 + i}
                                 for i in items]}).encode()


@pytest.fixture
def drive(parts):
    d = Drive()
    d.folder("export_day_one", "export-1")
    d.folder("likes_day_one", "likes", "export_day_one")
    d.put("liked_day_one", "liked_posts.json", "likes_day_one", likes(1, 2))
    d.folder("media_day_one", "media", "export_day_one")
    d.put("photo_day_one", "a.jpg", "media_day_one", b"jpg", "image/jpeg")
    parts.env.files = addons.Files(call=d, free=lambda p: 1 << 50, sleep=lambda n: None)
    return d


def install(parts, change=None):
    text, files = T.example("export-likes")
    d = json.loads(text)
    if change:
        change(d["addon"]["inputs"][0]["files"])
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "passed", proof
    parts.reg.approve(got["id"], got["digest"])
    return d["id"]


def run(parts, cid):
    orch.run(cid, reason="test", env=parts.env)
    return addons.runs(str(parts.root / cid))[0]


def test_the_sheet_names_the_folder_and_says_read_only():
    c = addons.card(definition.load(T.example("export-likes")[0], custom=True))
    assert c["reads"] == [f"One folder of the Google Drive personal (drive.google.com/drive/folders/{TOP}): the files "
                          "already there and each new or changed one matching */likes/*.json, read only. The add-on never "
                          "gets your Google sign-in."]
    assert c["reach"] == ["Nothing on the internet."]


def test_new_and_changed_files_once_and_no_copy_left(parts, drive):
    cid = install(parts)
    assert run(parts, cid)["did"].startswith("Saved 2 liked posts")
    assert run(parts, cid)["did"].startswith("No new liked posts")
    drive.put("liked_day_one", "liked_posts.json", "likes_day_one", likes(1, 2, 3))       # changed
    drive.folder("export_day_1b", "export-1-b")                                           # the day's second folder
    drive.folder("likes_day_1b", "likes", "export_day_1b")
    drive.put("liked_day_1b", "liked_posts.json", "likes_day_1b", likes(4))
    assert run(parts, cid)["did"].startswith("Saved 2 liked posts")
    assert not (parts.root / cid / "in" / "files").exists()


def test_without_existing_it_starts_now(parts, drive):
    cid = install(parts, lambda f: f.pop("existing"))
    assert run(parts, cid)["did"].startswith("No new liked posts")
    drive.put("liked_day_two", "more.json", "likes_day_one", likes(9))
    assert run(parts, cid)["did"].startswith("Saved 1 liked post ")


def test_a_file_cut_short_fails_the_run_and_comes_again(parts, drive):
    cid = install(parts)
    drive.cut = True
    rec = run(parts, cid)
    assert not rec["ok"] and "incomplete" in rec["why"]
    assert not (parts.root / cid / "in" / "files").exists()
    drive.cut = False
    assert run(parts, cid)["did"].startswith("Saved 2 liked posts")


def test_what_is_over_a_limit_waits_or_is_named(tmp_path, drive, monkeypatch):
    f = {"account": "personal", "folder": TOP, "existing": True}
    monkeypatch.setattr(addons, "FILES_A_RUN", 1)
    reader, cursors = addons.Files(call=drive, free=lambda p: 1 << 50, sleep=lambda n: None), {}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    one, note = reader.read([f], str(tmp_path / "a"), cursors)
    assert len(one) == 1 and "1 more files are waiting" in note
    two, note = reader.read([f], str(tmp_path / "b"), cursors)
    assert len(two) == 1 and two[0]["id"] != one[0]["id"] and note == ""
    drive.put("huge_file_0001", "huge.json", TOP, b"x")
    drive.files["huge_file_0001"]["size"] = str(600 * 1024 * 1024)
    (tmp_path / "c").mkdir()
    got, note = reader.read([f], str(tmp_path / "c"), cursors)
    assert got == [] and "1 larger than" in note


def test_one_hiccup_does_not_lose_the_run_and_files_keep_their_own_content(tmp_path, drive):
    for i in range(30):
        drive.put(f"many_file_{i:04}", f"{i}.txt", TOP, str(i).encode())
    failed = []

    def call(path, payload):
        if path == "/addon/files/get" and payload["id"] == "many_file_0007" and not failed:
            failed.append(1)
            raise addons.Refused("Google Drive answered HTTP 503")
        return drive(path, payload)
    got, _ = addons.Files(call=call, free=lambda p: 1 << 50, sleep=lambda n: None).read(
        [{"account": "personal", "folder": TOP, "existing": True, "match": ["*.txt"]}], str(tmp_path), {})
    assert failed and len(got) == 30
    assert all((tmp_path / g["file"]).read_text() + ".txt" == g["name"] for g in got)


def test_a_full_disk_stops_the_copy(tmp_path, drive):
    with pytest.raises(addons.Refused, match="disk is too full"):
        addons.Files(call=drive, free=lambda p: addons.FILES_KEEP_FREE).read(
            [{"account": "personal", "folder": TOP, "existing": True}], str(tmp_path), {})


# ── read again, and names without content ────────────────────────────────────────────────────────
def update(parts, change):
    """The export-likes add-on proposed again, with its files input (or its whole addon) changed; its sheet and proposal."""
    text, files = T.example("export-likes")
    d = json.loads(text)
    d["version"] += 1
    change(d["addon"]["inputs"][0]["files"])
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    assert parts.reg.prove(got["id"])["state"] == "passed"
    return got, parts.reg.proposal(got["id"])["addon"]


ONCE = "Reads all the files in the folder again from the start, once."


def test_raising_again_reads_everything_once_and_a_failed_run_does_not_lose_it(parts, drive):
    cid = install(parts, lambda f: f.pop("existing"))
    run(parts, cid)                                            # starts now: the two likes there are not read
    drive.put("liked_day_two", "more.json", "likes_day_one", likes(9))
    assert run(parts, cid)["did"].startswith("Saved 1 liked post ")

    got, sheet = update(parts, lambda f: (f.pop("existing"), f.update(again=2)))
    assert ONCE in sheet["changes"]
    parts.reg.approve(got["id"], got["digest"])
    drive.cut = True
    assert not run(parts, cid)["ok"]
    drive.cut = False
    assert run(parts, cid)["did"].startswith("Saved 2 liked posts")         # everything came, also what was there before it began
    assert addons.files_cursors(str(parts.root / cid))["again"] == {f"personal/{TOP}": 2}
    copied = []
    parts.env.files = addons.Files(call=lambda p, b: copied.append(p) or drive(p, b), free=lambda p: 1 << 50)
    run(parts, cid)
    assert "/addon/files/get" not in copied                                 # once: the next run copies nothing

    _, sheet = update(parts, lambda f: (f.pop("existing"), f.update(again=2, maxFileMB=9)))
    assert ONCE not in sheet["changes"]                                     # the same number: said only when it happens
    _, sheet = update(parts, lambda f: f.pop("existing"))
    assert ONCE not in sheet["changes"]                                     # taken out again: nothing is read twice


def test_a_whole_read_longer_than_a_run_goes_on_in_the_next(tmp_path, drive, monkeypatch):
    f = {"account": "personal", "folder": TOP, "again": 5}
    key = f"personal/{TOP}"
    cursors = {key: {x["id"]: x["stamp"] for x in addonfiles.list_files({"account": "personal", "folder": TOP}, get=drive.get, token=lambda a: "t")["files"]},
               "again": {key: 4}}
    monkeypatch.setattr(addons, "FILES_A_RUN", 1)
    reader, got = addons.Files(call=drive, free=lambda p: 1 << 50, sleep=lambda n: None), []
    for name in "abc":
        (tmp_path / name).mkdir()
        got.append([x["id"] for x in reader.read([f], str(tmp_path / name), cursors)[0]])
    assert sorted(got[0] + got[1]) == ["liked_day_one", "photo_day_one"] and got[2] == []


def test_listed_files_come_every_run_by_name_and_are_never_copied(parts, drive):
    asked = []
    parts.env.files = addons.Files(call=lambda p, b: asked.append((p, b.get("id"))) or drive(p, b), free=lambda p: 1 << 50)
    text, files = T.example("export-likes")
    d = json.loads(text)
    d["addon"]["inputs"][0]["files"].update(list=["**/*.jpg"], match=["**/*"])       # list wins over match
    files["addon.py"] = """def run(ctx):
    for f in ctx.inputs["list"]:
        ctx.write("photo.md", f"![{f['path']}](drive:{f['account']}/{f['id']}) {f['size']} {f['mimeType']} {f['modified']}")
    ctx.did(f"{len(ctx.inputs['files'])} files, {len(ctx.inputs['list'])} names.")
"""
    files["addon_test.py"] = """import addon
def test_names(ctx):
    addon.run(ctx)
    assert ctx.said == "1 files, 1 names." and "drive:personal/" in ctx.written["photo.md"]
"""
    files["samples/files.json"] = json.dumps([{"path": "e/likes/a.json", "text": "{}"}, {"path": "e/media/b.jpg", "size": 9}])
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "passed", proof
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert "The names, sizes and dates of the files matching **/*.jpg in that folder, never the files themselves." in sheet["reads"]
    parts.reg.approve(got["id"], got["digest"])
    assert run(parts, d["id"])["did"] == "1 files, 1 names."
    assert run(parts, d["id"])["did"] == "0 files, 1 names."               # names every time, content only when new
    assert ("/addon/files/get", "liked_day_one") in asked and ("/addon/files/get", "photo_day_one") not in asked
    note = (parts.vault / "Add-ons" / d["addon"]["outputs"][0]["vault"]["folder"] / "photo.md").read_text()
    assert note == "![export-1/media/a.jpg](drive:personal/photo_day_one) 3 image/jpeg 2026-12-01T00:00:00Z"
    assert "photo_day_one" not in json.dumps(addons.files_cursors(str(parts.root / d["id"])))


def test_a_sample_without_text_needs_a_list(parts):
    text, files = T.example("export-likes")
    files["samples/files.json"] = json.dumps([{"path": "e/media/b.jpg"}])
    with pytest.raises(T.R.Refused) as e:
        parts.reg.propose(text, None, "assistant", files)
    assert "without text only" in str(e.value.extra)


def test_the_folders_of_listed_files_are_opened_too(drive):
    got = ask(addonfiles.list_files, drive, match=["*/likes/*"], list=["*/media/*.jpg"])["files"]
    assert [(f["id"], f.get("listed")) for f in got] == [("liked_day_one", None), ("photo_day_one", True)]
    with pytest.raises(gactions.ActionError):
        ask(addonfiles.list_files, drive, list="*.jpg")


# ── the service: only that folder ────────────────────────────────────────────────────────────────
def ask(op, drive, **kw):
    extra = {"open_url": drive.open_url} if op is addonfiles.get_file else {}
    return op({"account": "personal", "folder": TOP, **kw}, get=drive.get, token=lambda a: "tok", **extra)


def test_a_file_outside_the_folder_is_refused(drive):
    drive.put("secret_elsewhere", "secret.json", "ROOT_of_the_drive", b"no")
    assert ask(addonfiles.get_file, drive, id="liked_day_one").stream.read() == likes(1, 2)
    with pytest.raises(gactions.ActionError) as e:
        ask(addonfiles.get_file, drive, id="secret_elsewhere")
    assert "not in the folder" in e.value.message
    for folder in ("ROOT_of_the_drive", "liked_day_one"):
        with pytest.raises(gactions.ActionError):
            addonfiles.list_files({"account": "personal", "folder": folder}, get=drive.get, token=lambda a: "tok")


def test_drive_has_to_be_allowed_for_the_account(monkeypatch):
    monkeypatch.setattr(gactions, "linked_accounts", lambda: {"personal": {}})
    monkeypatch.setattr(gactions, "drive_allowed", lambda label: False)
    with pytest.raises(gactions.ActionError) as e:
        addonfiles.list_files({"account": "personal", "folder": TOP})
    assert "not allowed" in e.value.message


def test_google_documents_come_as_text_and_names_stay_one_part(drive):
    drive.put("a_google_doc_1", "Plan a/b", TOP, b"words", "application/vnd.google-apps.document")
    drive.put("a_shortcut_01", "link", TOP, b"", "application/vnd.google-apps.shortcut")
    paths = {f["id"]: f["path"] for f in ask(addonfiles.list_files, drive)["files"]}
    assert paths["a_google_doc_1"] == "Plan a_b.txt" and "a_shortcut_01" not in paths
    assert ask(addonfiles.get_file, drive, id="a_google_doc_1").size == 5


@pytest.mark.parametrize("pattern, path, yes", [
    ("**/*.json", "a.json", True), ("**/*.json", "x/y/a.json", True), ("*.json", "x/a.json", False),
    ("*/likes/**", "e/likes/a/b.json", True), ("*/likes/**", "e/media/b.json", False), ("**", "x/y", True),
])
def test_match(pattern, path, yes):
    assert addonfiles.matches(path, [pattern]) is yes


def test_a_folder_nothing_can_match_in_is_not_opened(drive):
    asked = []
    get = lambda url, tok: asked.append(urllib.parse.unquote(url)) or drive.get(url, tok)  # noqa: E731
    addonfiles.list_files({"account": "personal", "folder": TOP, "match": ["*/likes/*"]}, get=get, token=lambda a: "t")
    assert not any("media_day_one" in u for u in asked) and any("likes_day_one" in u for u in asked)


def test_only_the_add_ons_side_gets_files_and_a_file_goes_out_as_bytes(monkeypatch):
    assert sidecar.handle("POST", "/addon/files/list", b"{}")[0] == 404
    assert sidecar.handle("POST", "/addon/files/get", b"{}", from_contacts=True)[0] == 404
    data = b"\x00\xff" * 700_000
    monkeypatch.setitem(addonfiles.OPERATIONS, "/addon/files/get",
                        lambda payload: addonfiles.Download(io.BytesIO(data), len(data)))
    monkeypatch.setattr(sidecar, "addon_caller", lambda a: True)
    server = sidecar.ThreadingHTTPServer(("127.0.0.1", 0), sidecar.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ADDON_MAIL_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        with addons.Files._http("/addon/files/get", {}) as r:
            assert r.headers["Content-Length"] == str(len(data)) and r.read() == data
    finally:
        server.shutdown()
        server.server_close()


# ── what the code gets ───────────────────────────────────────────────────────────────────────────
def test_records_reads_a_list_piece_by_piece(tmp_path):
    big = {"about": {"n": [1, 2]}, "items": [{"i": i, "text": "é" * 2000} for i in range(3000)], "after": 1}
    p = tmp_path / "f"
    p.write_text(json.dumps(big, ensure_ascii=False), encoding="utf-8")
    assert p.stat().st_size > 10_000_000
    f = engine.File({"path": "f"}, p)
    assert [x["i"] for x in f.records("items")] == list(range(3000))
    assert list(f.records("missing")) == [] and list(f.records()) == [big]


@pytest.mark.parametrize("text, want", [("[]", []), (" [1, 22, 333] ", [1, 22, 333]), ('\ufeff[{"a": 1}]', [{"a": 1}])])
def test_records_of_a_plain_list(text, want):
    assert list(engine.File({"path": "f"}, None, text).records()) == want


def test_a_broken_file_is_an_error_not_half_a_list():
    with pytest.raises(ValueError):
        list(engine.File({"path": "f"}, None, '[{"a": 1}, {"a"').records())
    assert Path(ROOT, "connectors", "schema.json").read_text() == Path(ROOT, "suslik", "connectors", "schema.json").read_text()


def test_a_widget_gets_google_s_own_picture_of_a_photo_and_a_video_whole():
    meta = {"id": "f" * 12, "mimeType": "video/mp4", "size": "7", "thumbnailLink": "https://lh3.googleusercontent.com/abc=s220"}
    opened = []

    def open_url(url, tok):
        opened.append(url)
        return io.BytesIO(b"\xff\xd8jpeg" if "googleusercontent" in url else b"a video")

    def media(**kw):
        return addonfiles.get_media({"account": "home", "id": "f" * 12, "size": 480, **kw}, get=lambda url, tok: meta,
                                    token=lambda account: "t", open_url=open_url)

    still = media()
    assert (still.mime, still.original, still.size) == ("image/jpeg", "video/mp4 7", 6)
    assert opened == ["https://lh3.googleusercontent.com/abc=s480"]
    assert media(size=0).stream.read() == b"a video"
    for bad in ({"size": 9000}, {"size": "480"}, {"size": True}, {"id": "../x"}):
        with pytest.raises(gactions.ActionError):
            media(**bad)
    for change in ({"mimeType": "application/pdf"}, {"trashed": True}, {"thumbnailLink": "https://example.com/a=s1"}, {"thumbnailLink": ""}):
        kept = dict(meta)
        meta.update(change)
        with pytest.raises(gactions.ActionError):
            media()
        meta.clear()
        meta.update(kept)
