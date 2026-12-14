# SPDX-License-Identifier: AGPL-3.0-only
"""The files this branch carries from the circles-core branch (#140), byte for byte as it has them at e7800330, so a
merge of the two changes none of them, and a change to one of them here, by hand, fails here first. When #140 is in
the base this branch merges into, the files are its own and this guard goes. The vectors are made by the code beside
them: release_vectors must import here, or make_release_vectors.py --check would check canonical.json alone."""
import hashlib
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FROM = "e7800330"
VENDORED = {
    "frontdesk/proto.py": "b516fd290654a5c4e9d18795c7dac92000ce40428fb0905c2c3102b4e8a711fe",
    "frontdesk/sender.py": "57f10752a40e756e1ab5e8cf9948c878cafc8539ecccf95d0bed21a3f57e759b",
    "frontdesk/release_world.py": "c165c848c740f92c6605c0a8b19fddf1e98bf4b18a3a1c8ede8c56d88facd19e",
    "frontdesk/release_vectors.py": "49922ad4cb0bb7616d0b1a780aa6064717c8e5bb89f12ae8d2ac8285081448e8",
    "frontdesk/make_release_vectors.py": "34f6534323233aa8311684fb5cb970f9605dea5dba058847c7bba825979b5617",
    "frontdesk/make_vectors.py": "03f31c1e92b41d88bf2317da0a6ad04e9cec497e281e416e65d6f1f30089526e",
    "frontdesk/core_fold.py": "a0f5c4b5f98e2e40f519196482b872952315349b834c7f0c2e030c1f385939ae",
    "frontdesk/core_ops.py": "6da3e6c71802813bb963fcf2a9995fa0314b000097af831b4b8d6557a0535f11",
    "frontdesk/chains.py": "c60a3744bad11941b855ff703b02a9ced42983a0a29783426c1f76a03a7b39d7",
    "frontdesk/vectors/askers-fold.json": "ce683cc7bfb6740d2e6d06de185e312bbccdd423dff1ffbed376b78d71e57897",
    "frontdesk/vectors/sender-checks.json": "4a3ea1a6afd4e606a6364cd9493308ce60cb5be8428bbac8d5c21c3aba9ac15e",
    "frontdesk/vectors/envelope.json": "c4ca13fb2b0161ced9e4dc68071e78a096fc61ad2438204cb0cf32a5b8874d42",
    "tests/test_frontdesk_sender.py": "4402ce65532b3b728c78484a6231a2f86629fe756a4ea906f47f53ee89fd77ef",
    "tests/test_frontdesk_daysign.py": "0ec3a50052c4def5095f985096611bab7df5147dad7533b95327f66121c6749b",
    "tests/test_frontdesk_release_mutants_sender.py": "4fb21c31cd3100e0e9fd22bad3bf3ba62657bbc6a0cb2b7b4e1de411431621f9",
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
