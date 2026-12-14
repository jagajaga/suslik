# SPDX-License-Identifier: AGPL-3.0-only
"""The files this branch carries from the circles-core branch (#140), byte for byte as it has them at 89a42951, so a
merge of the two changes none of them, and a change to one of them here, by hand, fails here first. When #140 is in
the base this branch merges into, the files are its own and this guard goes. The vectors are made by the code beside
them: release_vectors must import here, or make_release_vectors.py --check would check canonical.json alone."""
import hashlib
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FROM = "89a42951"
VENDORED = {
    "frontdesk/proto.py": "8cbcf7914f767bb2331755634cbfb0921c33f9109adfcbe9bb3a80b6bc102c87",
    "frontdesk/sender.py": "9886411436f36079434a50073cb5a3f600eaeacf042b8c77c66abf52e1325124",
    "frontdesk/release_world.py": "c165c848c740f92c6605c0a8b19fddf1e98bf4b18a3a1c8ede8c56d88facd19e",
    "frontdesk/release_vectors.py": "1779965d130b8fb754b4ee9369e94dc5e3c12097741ed9080568c3f4f8a18765",
    "frontdesk/make_release_vectors.py": "34f6534323233aa8311684fb5cb970f9605dea5dba058847c7bba825979b5617",
    "frontdesk/make_vectors.py": "03f31c1e92b41d88bf2317da0a6ad04e9cec497e281e416e65d6f1f30089526e",
    "frontdesk/core_fold.py": "9b87dfeadd7db27de112bb988f75e9a0d0267d44f9c59f74700e1ad6b71a423e",
    "frontdesk/core_ops.py": "6da3e6c71802813bb963fcf2a9995fa0314b000097af831b4b8d6557a0535f11",
    "frontdesk/chains.py": "acceb747f8652f9d3be224c530368a26e3d8035b6dae97b266dbf0c39caa378f",
    "frontdesk/vectors/askers-fold.json": "4388dcb74c054f9724e8257eb32945a570d7c224928c4f4614e5c4235452246c",
    "frontdesk/vectors/sender-checks.json": "4a3ea1a6afd4e606a6364cd9493308ce60cb5be8428bbac8d5c21c3aba9ac15e",
    "frontdesk/vectors/envelope.json": "c4ca13fb2b0161ced9e4dc68071e78a096fc61ad2438204cb0cf32a5b8874d42",
    "tests/test_frontdesk_sender.py": "4402ce65532b3b728c78484a6231a2f86629fe756a4ea906f47f53ee89fd77ef",
    "tests/test_frontdesk_daysign.py": "0ec3a50052c4def5095f985096611bab7df5147dad7533b95327f66121c6749b",
    "tests/test_frontdesk_release_mutants_sender.py": "5d90fdef3bc700327b73a33e72184d79006ab5f6764c3b92453a1cd9fb510573",
    "frontdesk/vectors/render.json": "4d4cbdeadcac93804c88356d5a491870adb23b807b2e83413cd79d99b3763eae",
}


@pytest.mark.parametrize("path", sorted(VENDORED))
def test_a_file_from_the_core_branch_is_as_it_has_it(path):
    with open(os.path.join(ROOT, path), "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == VENDORED[path], f"{path} differs from #140 at {FROM}"


def test_the_release_vectors_are_checked_against_the_code_that_makes_them():
    r = subprocess.run([sys.executable, "-c", "import release_vectors"], cwd=os.path.join(ROOT, "frontdesk"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-400:]
