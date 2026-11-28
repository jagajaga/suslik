# SPDX-License-Identifier: AGPL-3.0-only
"""The one extension standard holds in the checkout (docs: the one extension standard, §10, D22): every guard of
tests/extension_guards.py over this tree. Each reads its ids from the descriptions and the schema; each can fail
(tests/test_extension_mutants.py plants one violation per guard). The shrink-only tables are compared with the merge
base (SHRINK_BASE in CI, else origin/main); without that history those tests say they were skipped.

G2 is shrink-only against the merge base: today's tree still has per-service literals outside the LEGACY_* tables
(the test prints how many and where), which may only go."""
import os
import re

import pytest

import extension_guards as G

ROOT = G.ROOT


def _unlined(finding):
    return re.sub(r":\d+:", ":", finding, count=1)


# ── what the guards read ─────────────────────────────────────────────────────────────────────────────────────
def test_the_ids_come_from_every_description():
    cat = G.catalogue(ROOT)
    assert cat.refused == [] and cat.extensions
    ids = G.described_ids(ROOT)
    assert {d["id"] for d in G._every(cat)} <= ids
    assert {s["name"] for d in G._every(cat) for s in d.get("stores", [])} <= ids
    assert {G.eg.memory_source(d) for d in G._every(cat) if G.eg.memory_source(d)} <= ids
    services = G.service_names(ROOT)
    assert services and all(cat.get(owner)["place"] != "platform" for owner, _ in services.values())


def test_the_dispatchers_are_found():
    """G2k sees today's dispatchers: the sign-in handlers' kinds and the kind comparisons, host and gateway."""
    cases = G.dispatch_cases(ROOT)
    assert {rel for *_, rel in cases} >= {"scripts/extension_api.py", "suslik/src/connector-def.js"}
    assert set(G.schema_enums(ROOT)) >= {lit for _, lit, where, _ in cases if "HANDLERS" in where}


# ── G1 to G9 over the checkout ───────────────────────────────────────────────────────────────────────────────
def test_g1_no_source_table_is_written_by_hand():
    assert G.g1_source_tables(ROOT) == []


def test_g2_shrink_no_per_service_branch_is_added(tmp_path, capsys):
    """G2 is shrink-only against the merge base: a branch the base revision's files do not have fails; the ones it
    has are reported (they may only go)."""
    new, tolerated = G.g2_shrink(ROOT, tmp_path)
    if new == [G.SKIPPED]:
        with capsys.disabled():
            print(G.SKIPPED)
        pytest.skip(G.SKIPPED)
    with capsys.disabled():
        files = sorted({f.split(":", 1)[0] for f in tolerated})
        print(f"\nG2 tolerates {len(tolerated)} finding(s) the merge base has too, in {', '.join(files) or 'no file'}")
    assert new == []


def test_g2k_every_dispatcher_case_is_a_schema_kind():
    assert G.g2k_dispatchers(ROOT) == []


def test_g3_jobs_toml_holds_platform_jobs_only():
    assert G.g3_jobs(ROOT) == []


def test_g4_containers_and_secrets_are_inside_the_standard():
    assert G.g4_containers(ROOT) == []


def test_g5_every_description_is_complete():
    assert G.g5_complete(ROOT) == []


def test_g6_the_backup_lists_no_path_by_hand():
    assert G.g6_backup_paths(ROOT) == []


def test_g9_descriptions_are_english_only():
    assert G.g9_english_only(ROOT) == []


# ── G10 ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_g10_a_sealed_sign_in_leaves_no_secret_outside_sealed(tmp_path):
    """Every secret field a description's sign-in asks for, sealed as a sign-in seals it: its bytes are only in the
    sealed blob's ciphertext (not even there), never in the extension's state or outputs. The sign-in, run and
    migration flows of tests/test_connectors_more.py and tests/test_garmin*.py scan with the same files_holding."""
    from connector_vault import Vault
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    vault = Vault(str(key), str(tmp_path / "connectors"))
    fields = [(d["id"], f["name"]) for d in G._every(G.catalogue(ROOT)) for a in d.get("auth", [])
              for f in a.get("fields", []) if f.get("secret")]
    assert fields
    secrets = []
    for cid, name in fields:
        value = os.urandom(12).hex().encode()
        vault.seal(cid, name, value)
        (tmp_path / "connectors" / cid / "state").mkdir(parents=True, exist_ok=True)
        (tmp_path / "connectors" / cid / "state" / "status.json").write_text('{"result": "ok"}')
        assert vault.open(cid, name) == value
        secrets.append(value)
    assert G.g10_no_leak(tmp_path, secrets) == []
    assert G.files_holding(tmp_path, key.read_bytes()) == ["vault.key"]


def test_g10_the_flows_scan_with_the_guards_helper():
    for name in ("test_garmin.py", "test_garmin_migrate.py", "test_connectors_more.py"):
        text = (ROOT / "tests" / name).read_text(encoding="utf-8")
        assert "files_holding(" in text and "open(p, \"rb\")" not in text, name


# ── shrink-only ──────────────────────────────────────────────────────────────────────────────────────────────
def test_shrink_only_tables_did_not_grow(capsys):
    found = G.shrink_only(ROOT)
    real = [f for f in found if not f.startswith(G.SKIPPED_PREFIX)]
    assert real == []
    skipped = [f for f in found if f.startswith(G.SKIPPED_PREFIX)]
    if skipped:
        with capsys.disabled():
            print("\n".join(skipped))
        pytest.skip("; ".join(skipped))
