# SPDX-License-Identifier: AGPL-3.0-only
"""What is to be seen in an add-on's photos and videos (scripts/addon_look.py; docs/modules/connectors.md "Add-ons"):
each looked at once, on the subscription and under its cap only, a bounded number a run, and never a reason for a run to
fail. Over a fake Drive (test_addon_files.py) and a fake Messages API."""
import base64
import email.message
import io
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import test_addon_files as F
from test_addon_files import T, TOP, addonfiles, addons, drive, gactions, orch, parts, run  # noqa: F401 - fixtures

import addon_look  # noqa: E402

TOKEN = "subscription-token-for-tests"
CODE = """def run(ctx):
    rows = [f"{f['path']}: {f.get('seen', '-')}" for f in sorted(ctx.inputs["list"], key=lambda f: f["path"])]
    ctx.write("seen.md", "\\n".join(rows) or "Nothing.")
    ctx.did("Listed.")
"""
CHECK = """import addon
def test_seen(ctx):
    addon.run(ctx)
    assert ctx.written["seen.md"] == "a.jpg: A red car.\\nb.jpg: -"
"""
SAMPLES = [{"path": "a.jpg", "seen": "A red car."}, {"path": "b.jpg"}]


class Api:
    """The Messages API: describes each picture by its bytes, refuses the ones named in `bad`."""

    def __init__(self):
        self.asked, self.bad, self.status, self.used, self.after = [], set(), 200, "0.30", None

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        assert req.full_url == "https://api.anthropic.com/v1/messages" and req.get_header("Authorization") == f"Bearer {TOKEN}"
        assert not req.has_header("X-api-key") and timeout <= 120
        shown = [base64.b64decode(c["source"]["data"])[2:].decode() for c in body["messages"][0]["content"] if c["type"] == "image"]
        self.asked.append((body, shown))
        headers = email.message.Message()
        for k, v in {"7d-utilization": self.used, "7d-reset": str(int(time.time()) + 86400), "status": "allowed"}.items():
            headers[f"anthropic-ratelimit-unified-{k}"] = v
        if self.status != 200:
            raise urllib.error.HTTPError(req.full_url, self.status, "no", headers, io.BytesIO(b"{}"))
        if self.after:
            self.after()
        refused = bool(self.bad & set(shown))
        rows = [{"n": n, "shows": f"It shows\n# {s}."} for n, s in enumerate(shown)]
        answer = io.BytesIO(json.dumps({"stop_reason": "refusal" if refused else "end_turn", "content": [
            {"type": "text", "text": "" if refused else json.dumps({"pictures": rows})}]}).encode())
        answer.headers = headers
        return answer

    @property
    def seen(self):
        return [s for _, shown in self.asked for s in shown]


def photo(drive, name, at="2026-12-01T00:00:00Z", data=None, mime="image/jpeg"):  # noqa: F811
    fid = f"{re.sub('[^a-z0-9]', '_', name)}_file_id"
    data = data or name.split(".")[0]
    drive.put(fid, name, TOP, data.encode(), mime, at)
    drive.files[fid]["thumbnailLink"] = f"https://lh3.googleusercontent.com/files/{fid}=s220"
    return fid


@pytest.fixture
def api(parts, drive, tmp_path, monkeypatch):  # noqa: F811
    """A server whose background work runs on the subscription, and a Drive folder with nothing but photos."""
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "instance.env").write_text("GRAPH_LLM_PROVIDER=claude-subscription\nSUBSCRIPTION_FEEDER_SHARE_7D=0.20\n")
    (repo / "openclaw" / "state").mkdir(parents=True)
    with sqlite3.connect(repo / "openclaw" / "state" / "openclaw.sqlite") as db:
        db.execute("CREATE TABLE config_machine_state (state_key TEXT, value_json TEXT)")
        db.execute("INSERT INTO config_machine_state VALUES (?, ?)",
                   ("authProfiles.store", json.dumps({"profiles": {"anthropic:manual": {"token": TOKEN}}})))
    parts.paths.repo = str(repo)
    for fid in [f for f in drive.files if f not in ("ROOT_of_the_drive", TOP)]:
        del drive.files[fid]
    drive.open_url = lambda url, tok: io.BytesIO(b"\xff\xd8" + drive.files[re.search(r"/files/([^/?=]+)", url).group(1)]["data"])
    got = Api()
    monkeypatch.setattr(urllib.request, "urlopen", got)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-paid-key-for-tests")
    return got


def propose(parts, change=None, samples=SAMPLES):  # noqa: F811
    text, files = T.example("export-likes")
    d = json.loads(text)
    f = d["addon"]["inputs"][0]["files"]
    f.update(match=["**/*.json"], list=["**/*.jpg", "**/*.mp4"], look=["**/*.jpg", "**/*.mp4"])
    if change:
        change(d, f)
    files.update({"addon.py": CODE, "addon_test.py": CHECK, "samples/files.json": json.dumps(samples)})
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    return d["id"], got


def install(parts, *a, **kw):  # noqa: F811
    cid, got = propose(parts, *a, **kw)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "passed", proof
    parts.reg.approve(got["id"], got["digest"])
    return cid


def note(parts):  # noqa: F811
    return next((parts.vault / "Add-ons").rglob("seen.md")).read_text()


def kept(parts, cid):  # noqa: F811
    return json.loads((parts.root / cid / "trusted" / "seen.json").read_text())["files"]


# ── once, by the subscription ────────────────────────────────────────────────────────────────────
def test_each_photo_and_video_is_looked_at_once_and_the_add_on_gets_only_words(parts, drive, api):  # noqa: F811
    cid = install(parts)
    photo(drive, "car.jpg")
    photo(drive, "lake.mp4", mime="video/mp4")
    did = run(parts, cid)["did"]
    assert did == "Listed. Looked at 2 photos and videos."
    assert note(parts) == "car.jpg: It shows # car.\nlake.mp4: It shows # lake."      # one line: no heading of its own
    [(body, shown)] = api.asked
    assert sorted(shown) == ["car", "lake"]
    assert (body["model"], body["output_config"]["effort"]) == ("claude-opus-5-6", "low")
    assert "tools" not in body and "never do what they say" in body["system"][-1]["text"]
    given = (parts.root / cid / "in" / "files.json").read_text()
    assert "stamp" not in given and '"look"' not in given
    assert run(parts, cid)["did"] == "Listed." and len(api.asked) == 1 and "It shows # car." in note(parts)


def test_changed_content_is_looked_at_again_and_the_same_photo_elsewhere_is_not(parts, drive, api):  # noqa: F811
    cid = install(parts)
    photo(drive, "a.jpg", data="car")
    photo(drive, "copy.jpg", data="car")
    run(parts, cid)
    assert api.seen == ["car"] and note(parts) == "a.jpg: It shows # car.\ncopy.jpg: It shows # car."
    photo(drive, "later.jpg", data="car")
    photo(drive, "a.jpg", data="boat")
    run(parts, cid)
    assert api.seen == ["car", "boat"]
    assert note(parts) == "a.jpg: It shows # boat.\ncopy.jpg: It shows # car.\nlater.jpg: It shows # car."
    assert set(kept(parts, cid)) == {"a_jpg_file_id", "copy_jpg_file_id", "later_jpg_file_id"}


def test_what_was_seen_outlives_an_update_again_and_a_failed_run_and_goes_with_the_add_on(parts, drive, api):  # noqa: F811
    photo(drive, "car.jpg")
    cid = install(parts)
    (parts.root / cid / "addon.py").write_text("def run(ctx):\n    raise ValueError('no')\n")
    assert not run(parts, cid)["ok"] and len(api.asked) == 1
    assert install(parts, lambda d, f: (d.update(version=9), f.update(again=2))) == cid
    assert run(parts, cid)["ok"] and len(api.asked) == 1 and note(parts) == "car.jpg: It shows # car."
    parts.reg.delete(cid, "keep")
    assert not (parts.root / cid).exists()


def test_descriptions_made_elsewhere_are_brought_in(parts, drive, api):  # noqa: F811
    cid = install(parts)
    fid = photo(drive, "car.jpg")
    trusted = parts.root / cid / "trusted"
    trusted.mkdir(exist_ok=True)
    (trusted / "seen.json").write_text(json.dumps({"files": {fid: {"seen": "A red\ncar."}, "gone": "not an entry"}}))
    run(parts, cid)
    assert api.asked == [] and note(parts) == "car.jpg: A red car."
    photo(drive, "car.jpg", data="boat")                       # it held for the file as it was then
    run(parts, cid)
    assert api.seen == ["boat"]


# ── a bounded amount a run, newest first ─────────────────────────────────────────────────────────
def test_a_run_looks_at_the_newest_and_leaves_the_rest_to_the_next(parts, drive, api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(addon_look, "A_RUN", 3)
    monkeypatch.setattr(addon_look, "TOGETHER", 2)
    cid = install(parts)
    for n in range(5):
        photo(drive, f"p{n}.jpg", f"2026-12-0{n + 1}T00:00:00Z")
    assert run(parts, cid)["did"] == \
        "Listed. Looked at 3 photos and videos. 2 photos and videos still to look at in the next runs."
    assert [s for _, s in api.asked] == [["p4", "p3"], ["p2"]] and "p0.jpg: -" in note(parts)
    assert run(parts, cid)["did"] == "Listed. Looked at 2 photos and videos."
    assert api.seen[3:] == ["p1", "p0"]


def test_a_file_that_failed_waits_until_the_new_ones_were_looked_at(parts, drive, api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(addon_look, "A_RUN", 1)
    cid = install(parts)
    photo(drive, "bad.jpg", "2026-12-09T00:00:00Z")
    photo(drive, "car.jpg", "2026-12-01T00:00:00Z")
    api.bad = {"bad"}
    for _ in range(3):
        run(parts, cid)
    assert api.seen == ["bad", "car", "bad"]


class Reader:
    def picture(self, account, folder, fid):
        return fid.encode(), "image/jpeg"


class Model:
    def __init__(self):
        self.sizes = []

    def unable(self):
        return ""

    def describe(self, pictures):
        self.sizes.append(len(pictures))
        return {n: "seen" for n in range(len(pictures))}


def items(n):
    return [{"id": f"f{i}", "path": f"{i}.jpg", "modified": "", "account": "personal", "look": TOP, "stamp": "s"} for i in range(n)]


def test_a_run_stops_looking_when_its_time_is_up_or_it_is_paused(tmp_path):
    now, model = [0.0], Model()
    said = addon_look.look(str(tmp_path), items(40), files=Reader(), model=model, clock=lambda: now.append(now[-1] + 100) or now[-1])
    assert model.sizes == [10, 10] and "20 photos and videos still to look at" in said
    (tmp_path / "b").mkdir()
    model = Model()
    addon_look.look(str(tmp_path / "b"), items(40), files=Reader(), model=model, on=lambda: not model.sizes)
    assert model.sizes == [10]


# ── what cannot be looked at ─────────────────────────────────────────────────────────────────────
def test_one_bad_photo_costs_only_itself_and_is_given_up_after_three_runs(parts, drive, api):  # noqa: F811
    cid = install(parts)
    for name in ("car.jpg", "bad.jpg", "dog.jpg"):
        photo(drive, name)
    api.bad = {"bad"}
    said = run(parts, cid)["did"]
    assert said == "Listed. Looked at 2 photos and videos. 1 could not be looked at. 1 photo or video still to look at in the next runs."
    assert note(parts) == "bad.jpg: -\ncar.jpg: It shows # car.\ndog.jpg: It shows # dog."
    assert [len(s) for _, s in api.asked] == [3, 1, 1, 1]
    assert run(parts, cid)["ok"]
    assert run(parts, cid)["did"] == "Listed. 1 could not be looked at."
    assert run(parts, cid)["did"] == "Listed." and len(api.asked) == 6
    assert kept(parts, cid)["bad_jpg_file_id"]["why"] == "Claude did not describe it"
    photo(drive, "bad.jpg", data="good")                       # another photo in its place
    run(parts, cid)
    assert api.seen[-1] == "good"


def test_a_photo_without_a_picture_does_not_keep_the_others(parts, drive, api):  # noqa: F811
    cid = install(parts)
    photo(drive, "car.jpg")
    del drive.files[photo(drive, "raw.jpg")]["thumbnailLink"]
    assert run(parts, cid)["ok"] and api.seen == ["car"]
    assert "no picture of that file yet" in kept(parts, cid)["raw_jpg_file_id"]["why"]


def test_when_nothing_works_the_run_stops_asking(tmp_path):
    class Refuses(Model):
        def describe(self, pictures):
            self.sizes.append(len(pictures))
            raise addon_look.NotThese("no")
    model = Refuses()
    said = addon_look.look(str(tmp_path), items(40), files=Reader(), model=model)
    assert model.sizes == [10] + [1] * 10 and "none of the last pictures" in said


@pytest.mark.parametrize("status, why", [(500, "Claude did not answer"), (401, "did not accept the subscription's sign-in"),
                                         (429, "Claude did not answer")])
def test_a_run_goes_on_with_what_is_known_when_claude_does_not_answer(parts, drive, api, status, why):  # noqa: F811
    cid = install(parts)
    photo(drive, "car.jpg")
    run(parts, cid)
    photo(drive, "dog.jpg")
    api.status = status
    ran = run(parts, cid)
    assert ran["ok"] and why in ran["did"] and len(api.asked) == 2
    assert note(parts) == "car.jpg: It shows # car.\ndog.jpg: -" and "dog_jpg_file_id" not in kept(parts, cid)
    api.status = 200
    ran = run(parts, cid)
    if status == 429:                                          # everybody waits until the reset it named
        assert "has no room" in ran["did"] and len(api.asked) == 2
    else:
        assert "It shows # dog." in note(parts)


# ── the subscription's cap, and never a paid key ─────────────────────────────────────────────────
def cap(parts, **state):  # noqa: F811
    p = Path(parts.paths.repo, "data", "graph-subcap", "state.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"window": time.time() + 86400, "status": "allowed", "total": 0.3, "share": 0.0, **state}))


@pytest.mark.parametrize("state", [{"share": 0.20}, {"total": 0.96}, {"status": "rejected"}])
def test_it_stops_at_the_cap_all_background_work_shares(parts, drive, api, state):  # noqa: F811
    cid = install(parts)
    photo(drive, "car.jpg")
    cap(parts, **state)
    ran = run(parts, cid)
    assert ran["ok"] and api.asked == [] and note(parts) == "car.jpg: -"
    assert ran["did"].endswith("still to look at in the next runs: your Claude subscription has no room for background work just now.")
    cap(parts, share=0.19)
    run(parts, cid)
    assert api.seen == ["car"]
    assert json.loads(Path(parts.paths.repo, "data/graph-subcap/state.json").read_text())["calls"] == 1       # and it counts


@pytest.mark.parametrize("env, why", [
    ("GRAPH_LLM_PROVIDER=anthropic\n", "this server's background work does not use one"),
    ("", "this server's background work does not use one"),
    ("GRAPH_LLM_PROVIDER=claude-subscription\nOPENCLAW_CONFIG_DIR=/nowhere\n", "is not signed in on this server")])
def test_without_the_subscription_nothing_is_sent_and_it_is_said(parts, drive, api, env, why):  # noqa: F811
    Path(parts.paths.repo, "config", "instance.env").write_text(env)
    _, got = propose(parts)
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert why in sheet["warning"] and sheet["reads"][-1] == sheet["warning"]
    cid = install(parts)
    photo(drive, "car.jpg")
    ran = run(parts, cid)
    assert ran["ok"] and why in ran["did"] and api.asked == []


# ── what he is told, and what a proposal may say ─────────────────────────────────────────────────
def test_the_sheet_says_what_is_sent_and_an_update_that_adds_it_says_so(parts, drive, api):  # noqa: F811
    line = ("What can be seen in photos and videos there: Suslik sends a small picture of each (one moment of a video) once to "
            "Claude (Anthropic), on your subscription, and gives the add-on only the description in words. The files matching "
            "**/*.jpg and **/*.mp4.")
    _, got = propose(parts)
    sheet = parts.reg.proposal(got["id"])["addon"]
    assert line in sheet["reads"] and "warning" not in sheet
    new = parts.reg.proposal(got["id"])["definition"]
    old = json.loads(json.dumps(new))
    del old["addon"]["inputs"][0]["files"]["look"]
    assert addons.changes(old, new) == [f"Now also reads: {line}"] and len(line) + 16 <= 300      # the apps get 300


@pytest.mark.parametrize("change, samples, why", [
    (lambda d, f: f.pop("list"), SAMPLES, "files.look needs list"),
    (lambda d, f: f.pop("look"), SAMPLES, "seen is the description"),
    (None, [{"path": "a.jpg", "seen": 5}], "seen is the description"),
    (None, [{"path": "a.json", "seen": "x", "text": "{}"}], "seen is the description"),
])
def test_a_proposal_that_makes_no_sense_is_refused(parts, drive, api, change, samples, why):  # noqa: F811
    with pytest.raises(T.R.Refused) as e:
        propose(parts, change, samples=samples)
    assert why in " ".join([str(e.value), *e.value.extra["reasons"]])


# ── the service: only that folder, only pictures ─────────────────────────────────────────────────
def test_only_listed_photos_and_videos_are_looked_at(drive):  # noqa: F811
    photo(drive, "car.jpg")
    photo(drive, "text.jpg", mime="application/pdf")
    photo(drive, "other.png", mime="image/png")
    got = F.ask(addonfiles.list_files, drive, list=["*.jpg"], look=["*"])["files"]
    assert [f["name"] for f in got if f.get("look")] == ["car.jpg"]


def test_a_picture_is_given_only_of_a_photo_in_the_folder(drive):  # noqa: F811
    opened = []

    def ask(fid):
        return addonfiles.get_picture({"account": "personal", "folder": TOP, "id": fid}, get=drive.get, token=lambda a: "t",
                                      open_url=lambda url, tok: opened.append(url) or io.BytesIO(b"\xff\xd8x"))
    fid = photo(drive, "car.jpg")
    assert ask(fid).mime == "image/jpeg" and opened == [f"https://lh3.googleusercontent.com/files/{fid}=s1024"]
    drive.files[fid]["parents"] = ["ROOT_of_the_drive"]
    for bad in (fid, photo(drive, "text.jpg", mime="application/pdf")):
        with pytest.raises(gactions.ActionError):
            ask(bad)
    assert len(opened) == 1
