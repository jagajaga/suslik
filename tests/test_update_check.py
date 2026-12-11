# SPDX-License-Identifier: AGPL-3.0-only
"""Pure logic of scripts/update-check.py: version parsing/comparison, security detection,
the weekly line, and the problems handed to the health monitor. No I/O."""
import importlib.util
import os

_spec = importlib.util.spec_from_file_location(
    "update_check", os.path.join(os.path.dirname(__file__), "..", "scripts", "update-check.py"))
uc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(uc)

DAY = 86400
T0 = 1_800_000_000.0


def test_parse_version_takes_first_dotted_number():
    assert uc.parse_version("authelia version v4.39.28") == (4, 39, 28)
    assert uc.parse_version("v2.11.7 h1:yj0Y4fYZ=") == (2, 11, 7)
    assert uc.parse_version("OpenClaw 2026.10.2 (b8952d4)") == (2026, 10, 2)
    assert uc.parse_version("4.141.0 8b41915d with Code 1.141.0") == (4, 141, 0)
    assert uc.parse_version("3.5.2.1") == (3, 5, 2, 1)
    assert uc.parse_version("") is None


def test_four_part_versions_compare_after_three_part():
    assert uc.is_behind((3, 5, 2), (3, 5, 2, 1))
    assert not uc.is_behind((3, 5, 2, 1), (3, 5, 2))
    assert not uc.is_behind((4, 39, 28), (4, 39, 28))
    assert uc.is_behind((4, 9, 0), (4, 10, 0))          # numeric, not lexical


def test_newest_ignores_prereleases_and_respects_line():
    rel = [{"tag_name": "v2026.10.5-beta.2", "prerelease": True},
           {"tag_name": "v2026.10.2"}, {"tag_name": "v2026.9.9"}]
    assert uc.newest(uc.stable_release_versions(rel)) == (2026, 10, 2)
    assert uc.newest([(5, 26, 32), (2026, 9, 0), (5, 26, 0)], line=(5, 26)) == (5, 26, 32)


def test_security_notes_only_for_newer_stable_releases():
    rel = [{"tag_name": "v2.11.7", "body": "fixes HTTP/2 crash"},
           {"tag_name": "v2.11.6", "body": "Security: GHSA-6365-7ppr-5r92"},
           {"tag_name": "v2.11.0-beta.1", "prerelease": True, "body": "CVE-2026-1"},
           {"tag_name": "v2.8.4", "body": "security fix (already running)"}]
    assert uc.security_notes(rel, (2, 8, 4)) == ["2.11.6"]


def status(**components):
    return {"checked_at": T0, "components": components, "os": {}}


def test_medium_advisory_alerts_low_only_informs():
    st = status(authelia={"running": "4.38.19", "latest": "4.39.28", "behind": True,
                          "advisories": [{"id": "GHSA-a", "severity": "low"}]},
                caddy={"running": "2.8.4", "latest": "2.11.7", "behind": True,
                       "advisories": [{"id": "GHSA-b", "severity": "low"},
                                      {"id": "GHSA-c", "severity": "high"}]})
    probs = {p["key"]: p for p in uc.security_problems(st)}
    assert probs["update:security:authelia"]["alert"] is False
    assert probs["update:security:caddy"]["alert"] is True
    assert "GHSA-c (high)" in probs["update:security:caddy"]["msg"]


def test_os_security_alerts_only_when_stuck_or_disabled():
    st = {"checked_at": T0, "components": {},
          "os": {"security_pending": 2, "security_pending_since": T0 - DAY,
                 "auto_security_updates": True}}
    assert uc.security_problems(st) == []
    st["os"]["security_pending_since"] = T0 - 4 * DAY
    assert [p["key"] for p in uc.security_problems(st)] == ["update:security:os-pending"]
    st["os"].update(security_pending=0, auto_security_updates=False)
    assert [p["key"] for p in uc.security_problems(st)] == ["update:security:os-auto"]


def test_new_couchdb_cve_alerts():
    st = status(couchdb={"running": "3.5.2.1", "new_cves": ["CVE-2026-9999"]})
    [p] = uc.security_problems(st)
    assert p["alert"] and "CVE-2026-9999" in p["msg"]


def test_weekly_line_none_when_current():
    st = status(authelia={"running": "4.39.28", "latest": "4.39.28", "behind": False})
    assert uc.weekly_line(st) is None


def test_weekly_line_lists_behind_rebuild_reboot_and_failures():
    st = status(**{"code-server": {"running": "4.134.0", "latest": "4.141.0", "behind": True},
                   "caddy": {"running": "2.8.4", "latest": "2.11.7", "behind": True,
                             "security_releases": ["2.11.6"]},
                   "meeting-sync python": {"running": "3.12.15", "latest": "3.12.15",
                                           "behind": False, "rebuild_due": True,
                                           "image_age_days": 40},
                   "openclaw": {"error": "HTTPError 403"}})
    st["os"] = {"security_pending": 0, "reboot_required_days": 3, "reboot_pkgs": ["kernel", "libc6"]}
    line = uc.weekly_line(st)
    assert line.startswith("⬆️ Updates: ")
    assert "code-server 4.134.0→4.141.0;" in line
    assert "caddy 2.8.4→2.11.7 security" in line
    assert "meeting-sync python image 40d old, rebuild" in line
    assert "reboot pending 3d (kernel, libc6)" in line
    assert "check failed: openclaw" in line
    assert "\n" not in line


def test_reboot_pkgs_collapse_kernels():
    pkgs = ["apparmor", "libc6", "linux-base", "linux-image-6.8.0-146-generic"]
    assert uc.reboot_pkg_summary(pkgs) == ["apparmor", "libc6", "kernel"]


def test_count_security_upgrades_from_apt_simulation():
    out = ("Inst libx11-6 [2:1.8.7-1build1] (2:1.8.7-1ubuntu0.1 Ubuntu:24.04/noble-security [amd64])\n"
           "Inst dnsmasq-base [2.90] (2.91 Ubuntu:24.04/noble-updates [amd64])\n"
           "Conf libx11-6 (2:1.8.7-1ubuntu0.1 Ubuntu:24.04/noble-security [amd64])\n")
    assert uc.count_security_upgrades(out) == 1


def test_couchdb_cves_first_run_is_baseline_then_new_ids_flag_for_14_days():
    first = uc.track_cves({}, {"CVE-2023-1", "CVE-2024-2"}, T0)
    assert first["new_cves"] == [] and first["cves_seen"] == ["CVE-2023-1", "CVE-2024-2"]
    again = uc.track_cves(first, {"CVE-2023-1", "CVE-2024-2", "CVE-2026-3"}, T0 + DAY)
    assert again["new_cves"] == ["CVE-2026-3"]
    later = uc.track_cves(again, {"CVE-2023-1", "CVE-2024-2", "CVE-2026-3"}, T0 + 10 * DAY)
    assert later["new_cves"] == ["CVE-2026-3"]
    expired = uc.track_cves(later, {"CVE-2023-1", "CVE-2024-2", "CVE-2026-3"}, T0 + 16 * DAY)
    assert expired["new_cves"] == []


def test_osv_items_collapse_aliases_and_keep_ghsa_severity():
    vulns = [{"id": "GO-2026-5430", "aliases": ["CVE-2026-47203", "GHSA-hjj4-hfjm-fmrj"]},
             {"id": "GHSA-hjj4-hfjm-fmrj", "aliases": ["CVE-2026-47203", "GO-2026-5430"],
              "database_specific": {"severity": "MODERATE"}},
             {"id": "GHSA-old", "withdrawn": "2026-01-01T00:00:00Z"}]
    assert uc.osv_items(vulns) == [{"id": "GHSA-hjj4-hfjm-fmrj", "severity": "moderate",
                                    "summary": ""}]


ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
 <entry><title>openclaw 2026.10.5-beta.2</title>
  <link rel="alternate" type="text/html" href="https://github.com/openclaw/openclaw/releases/tag/v2026.10.5-beta.2"/>
  <content type="html">beta</content></entry>
 <entry><title>openclaw 2026.10.2</title>
  <link rel="alternate" type="text/html" href="https://github.com/openclaw/openclaw/releases/tag/v2026.10.2"/>
  <content type="html">&lt;p&gt;Fixes CVE-2026-1234&lt;/p&gt;</content></entry>
 <entry><title>release-publish/2040d1b</title>
  <link rel="alternate" type="text/html" href="https://github.com/openclaw/openclaw/releases/tag/release-publish/2040d1b"/>
  <content type="html">x</content></entry>
</feed>"""


def test_atom_feed_stable_versions_and_security_notes():
    rel = uc.atom_entries(ATOM)
    assert uc.newest(uc.stable_release_versions(rel)) == (2026, 10, 2)
    assert uc.security_notes(rel, (2026, 9, 9)) == ["2026.10.2"]


# ----------------------------------------------------------------------------- container names

def _settings(**kw):
    return (lambda k, d="": kw.get(k, d)), (lambda k: [x for x in kw.get(k, "").split(",") if x])


def test_a_new_install_checks_only_what_its_modules_run():
    core = uc.container_names(*_settings(STACK_LAYOUT="hardened", COMPOSE_PROJECT_NAME="bot"))
    assert core["gateway"] == "bot-openclaw-gateway-1" and core["memgraph"] == "bot-memgraph-1"
    assert not any(core[k] for k in ("proxy", "portal", "code_server", "couchdb", "meeting_sync"))
    assert sorted(uc.components(core, host_caddy=False)) == ["memgraph", "openclaw"]
    full = uc.container_names(*_settings(STACK_LAYOUT="hardened", COMPOSE_PROJECT_NAME="bot",
                                         MODULES="auth,sync,meetings", AUTH_MODE="domain"))
    assert (full["proxy"], full["portal"], full["couchdb"], full["meeting_sync"]) == (
        "bot-edge-1", "bot-authelia-1", "bot-couchdb-1", "bot-meeting-sync-1")
    local = uc.container_names(*_settings(STACK_LAYOUT="hardened", COMPOSE_PROJECT_NAME="bot", MODULES="auth"))
    assert local["proxy"] == "bot-edge-1" and local["portal"] == ""          # no portal without a domain
    comps = uc.components(full, host_caddy=False)
    assert comps["authelia"]["run"][2] == "bot-authelia-1" and comps["couchdb"]["env"][0] == "bot-couchdb-1"
    assert "caddy (host)" not in comps and "code-server" not in comps


def test_the_tree_s_pins_are_what_an_installation_is_meant_to_run():
    # nothing readable from the container: check the pinned version instead of giving up
    assert uc.with_pin(None, (5, 26, 0)) == ((5, 26, 0), {"pinned": "5.26.0", "running_from": "pin"})
    assert uc.with_pin((5, 26, 0), (5, 26, 0)) == ((5, 26, 0), {"pinned": "5.26.0", "drift": False})
    assert uc.with_pin((5, 26, 0), (5, 26, 4)) == ((5, 26, 0), {"pinned": "5.26.4", "drift": True})
    assert uc.with_pin((2, 11), (2, 11, 0))[1]["drift"] is False            # 2.11 is 2.11.0
    assert uc.with_pin((1, 2), None) == ((1, 2), {}) and uc.with_pin(None, None) == (None, {})
    # which components the tree's pins govern: all of a new install's, two on the older layout
    full = uc.container_names(*_settings(STACK_LAYOUT="hardened", COMPOSE_PROJECT_NAME="bot",
                                         MODULES="auth,sync", AUTH_MODE="domain"))
    new = uc.components(full, host_caddy=True, hardened=True)
    assert {n: s["pinned"] for n, s in new.items() if "pinned" in s} == {
        "openclaw": "openclaw", "memgraph": "memgraph", "authelia": "authelia", "caddy (auth-gateway)": "caddy",
        "couchdb": "couchdb"}
    old = uc.components(full, host_caddy=True)
    assert {n for n, s in old.items() if "pinned" in s} == {"openclaw", "memgraph"}
    # the pins come from the files that pin (scripts/pins.py), and every governed one is there
    assert set(uc.PINNED) >= {"openclaw", "memgraph", "authelia", "caddy", "couchdb"}
    assert uc.parse_version(uc.PINNED["memgraph"])[:2] == (3, 14)
    line = uc.weekly_line({"components": {"memgraph": {"running": "3.14.0", "pinned": "3.14.1", "drift": True}}})
    assert "memgraph runs 3.14.0 but the tree pins 3.14.1" in line
    assert uc.weekly_line({"components": {"memgraph": {"running": "3.14.0", "pinned": "3.14.0", "drift": False}}}) is None


def test_the_older_layout_names_its_neighbouring_projects_after_their_directories():
    names = uc.container_names(*_settings(AUTH_GATEWAY_DIR="/srv/infra/gate/", OBSIDIAN_DIR="/srv/notes",
                                          MEETING_SYNC_DATA="/srv/ms/data", COUCHDB_CONTAINER="db-1"))
    assert (names["proxy"], names["portal"], names["code_server"]) == ("gate-caddy-1", "gate-authelia-1", "gate-code_server-1")
    assert names["couchdb"] == "db-1" and names["meeting_sync"] == "meeting-sync-meeting-sync-1"
    assert len(uc.components(names, host_caddy=True)) == 8


def test_both_layouts_check_memgraph_and_nothing_checks_neo4j():
    for layout in ("legacy", "hardened"):
        names = uc.container_names(*_settings(STACK_LAYOUT=layout, COMPOSE_PROJECT_NAME="bot"))
        assert names["memgraph"] == "bot-memgraph-1" and "neo4j" not in names
        comps = uc.components(names, host_caddy=False)
        assert "memgraph" in comps and "neo4j" not in comps
        assert comps["memgraph"]["hub"] == "memgraph/memgraph"
    assert "neo4j" not in open(uc.__file__, encoding="utf-8").read().lower()



# ----------------------------------------------------------------------------- Suslik itself

LS_REMOTE = ("aaa\trefs/tags/v0.9.0-setup.17\nbbb\trefs/tags/assets-v1\nccc\trefs/tags/v1.2.0\n"
             "ddd\trefs/tags/v1.10.0\neee\trefs/tags/v2.0.0-rc.1\nfff\trefs/heads/v9.9.9\n")


def test_only_full_releases_count_as_suslik_releases():
    tags = uc.release_tags(LS_REMOTE)
    assert [t["tag_name"] for t in tags] == ["v1.2.0", "v1.10.0"]
    assert uc.newest(uc.stable_release_versions(tags)) == (1, 10, 0)
    assert uc.release_tags("") == []


def test_suslik_is_checked_on_every_installation():
    assert uc.COMPONENTS["suslik"] == {"git": uc.ROOT, "remote": "origin", "github": "jagajaga/suslik",
                                       "channel": uc.update_channel()}
    assert os.path.isfile(os.path.join(uc.ROOT, "scripts", "ship-release"))


def _suslik(monkeypatch, describe, ls_remote=LS_REMOTE, rc=0, top=(99, 0, 0), channel="stable"):
    calls = []
    monkeypatch.setattr(uc, "stable_latest", lambda repo: top)
    monkeypatch.setattr(uc, "update_channel", lambda: channel)
    monkeypatch.setattr(uc, "sh", lambda cmd, timeout=60: calls.append(cmd) or describe)

    class R:
        returncode, stdout = rc, ls_remote
    monkeypatch.setattr(uc.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or R)
    monkeypatch.setattr(uc, "github_releases", lambda repo: [{"tag_name": "v3.0.0", "body": "Security: CVE-2026-1"}])
    return uc.check_component("suslik", uc.own_release("/srv/suslik")["suslik"], {}, T0), calls


def test_a_checkout_behind_the_newest_release_is_reported(monkeypatch):
    c, calls = _suslik(monkeypatch, "v1.2.0\n")
    assert (c["running"], c["latest"], c["behind"]) == ("1.2.0", "1.10.0", True)
    assert calls[0][:3] == ["git", "-C", "/srv/suslik"] and "--exclude" in calls[0]      # no setup pre-release
    assert calls[1] == ["git", "-C", "/srv/suslik", "ls-remote", "--tags", "--refs", "origin"]
    assert "suslik 1.2.0→1.10.0" in uc.weekly_line({"components": {"suslik": c}})
    c, _ = _suslik(monkeypatch, "v1.10.0\n")
    assert c["behind"] is False and uc.weekly_line({"components": {"suslik": c}}) is None


def test_the_channel_is_stable_unless_set_to_upstream():
    assert uc.update_channel(lambda k, d="": "upstream") == "upstream"
    assert uc.update_channel(lambda k, d="": "nightly") == uc.update_channel(lambda k, d="": d) == "stable"


def test_a_stable_server_sees_the_newest_full_release_and_an_upstream_one_every_build(monkeypatch):
    c, _ = _suslik(monkeypatch, "v1.2.0\n", top=(1, 2, 0))          # v1.10.0 is an upstream build (a pre-release)
    assert (c["latest"], c["behind"]) == ("1.2.0", False)
    c, _ = _suslik(monkeypatch, "v1.2.0\n", top=None)               # no full release known: nothing is newer
    assert c["behind"] is False
    c, _ = _suslik(monkeypatch, "v1.2.0\n", top=(1, 2, 0), channel="upstream")
    assert (c["latest"], c["behind"]) == ("1.10.0", True)


def test_a_checkout_before_the_first_release(monkeypatch):
    c, _ = _suslik(monkeypatch, "", ls_remote="")
    assert (c["running"], c["latest"], c["behind"]) == ("untagged", "?", False)
    assert "error" not in c
    c, _ = _suslik(monkeypatch, "", ls_remote="x\trefs/tags/v1.0.0\n")
    assert (c["running"], c["behind"]) == ("untagged", True)
    assert "suslik untagged→1.0.0" in uc.weekly_line({"components": {"suslik": c}})


def test_the_github_releases_answer_when_git_cannot_reach_origin(monkeypatch):
    c, _ = _suslik(monkeypatch, "v1.2.0\n", rc=128)
    assert (c["latest"], c["behind"], c["security_releases"]) == ("3.0.0", True, ["3.0.0"])
    assert "security" in uc.weekly_line({"components": {"suslik": c}})


def test_in_a_container_the_os_check_reports_nothing_rather_than_a_false_alarm(monkeypatch):
    monkeypatch.setattr(uc.shutil, "which", lambda name: None)       # no systemctl: a stack container
    o = uc.check_os({}, 1_000_000.0)
    assert o.get("host_unseen") is True and "auto_security_updates" not in o and "security_pending" not in o
    assert not [p for p in uc.security_problems({"checked_at": 1_000_000.0, "components": {}, "os": o})
                if p["key"].startswith("update:security:os")]


def _repo(path, history):
    import subprocess
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "tag.gpgSign=false",
                        "-c", "commit.gpgSign=false", *args], cwd=path, check=True, capture_output=True)
    path.mkdir()
    git("init", "-q", "-b", "main")
    for subject, tag in history:
        git("commit", "-q", "--allow-empty", "-m", subject)
        if tag:
            git("tag", tag)
    return git


HISTORY = (("feat(a): first thing", "v1.0.0"), ("fix(b): mend the second (#2)", None), ("ci: noise", "v1.1.0"),
           ("feat(c): show a third", None), ("fix(security): close a hole", None), ("feat(d): unreleased", None))


def test_the_server_keeps_the_change_log_of_its_release_and_each_newer_one(tmp_path):
    import subprocess
    origin = tmp_path / "origin"
    git = _repo(origin, HISTORY[:5])
    git("tag", "v1.2.0")
    git("commit", "-q", "--allow-empty", "-m", HISTORY[5][0])
    clone = tmp_path / "clone"          # a server checkout at v1.1.0 that has none of the newer tags yet
    subprocess.run(["git", "clone", "-q", "--no-tags", str(origin), str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "fetch", "-q", "--no-tags", "origin", "+refs/tags/v1.1.0:refs/tags/v1.1.0"],
                   check=True, capture_output=True)
    notes = uc.release_notes(str(clone), (1, 1, 0), [(1, 0, 0), (1, 1, 0), (1, 2, 0), None])
    assert [n["version"] for n in notes] == ["v1.2.0", "v1.1.0"]                 # newest first, nothing older than running
    assert notes[0]["new"] == ["Show a third"] and notes[0]["security"] == ["Close a hole"] and notes[0]["fixed"] == []
    assert notes[1]["fixed"] == ["Mend the second"] and notes[1]["new"] == []    # v1.0.0..v1.1.0, ci left out
    assert all(n["date"] and len(n["date"]) == 10 for n in notes)
    assert "unreleased" not in str(notes)
    assert uc.release_notes(str(clone), (1, 1, 0), [(1, 1, 0), (9, 9, 9)])[-1]["version"] == "v1.1.0"   # a tag origin lacks is left out


def test_a_change_log_line_written_after_a_release_reaches_its_notes(tmp_path):
    import subprocess
    origin = tmp_path / "origin"
    git = _repo(origin, HISTORY[:5])            # v1.0.0, v1.1.0 (holds #2), no lines file yet
    (origin / "docs").mkdir()
    (origin / "docs" / "changelog-lines.txt").write_text("#2 You can mend the second thing.\n")
    git("add", "docs")
    git("commit", "-q", "-m", "docs: backfill the change-log lines")
    git("tag", "v1.2.0")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-tags", str(origin), str(clone)], check=True, capture_output=True)
    notes = uc.release_notes(str(clone), (1, 0, 0), [(1, 0, 0), (1, 1, 0), (1, 2, 0)])
    assert [n["version"] for n in notes] == ["v1.2.0", "v1.1.0", "v1.0.0"]
    assert notes[1]["fixed"] == ["You can mend the second thing"]       # v1.1.0 itself has no lines file
    only_old = uc.release_notes(str(clone), (1, 0, 0), [(1, 0, 0), (1, 1, 0)])
    assert only_old[0]["fixed"] == ["Mend the second"]                  # without a newer release: the title
