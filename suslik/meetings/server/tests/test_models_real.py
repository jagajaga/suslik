# SPDX-License-Identifier: AGPL-3.0-only
"""Real speaker models, real voices. Runs in CI inside the production image (skipped elsewhere).

Samples: public speaker-recognition test clips from k2-fsa/sherpa-onnx (two recordings of the
same person, and a different person).
"""

import os
from pathlib import Path

import pytest

from app import voices

MODELS = Path(os.environ.get("REAL_MODELS_DIR", "/nonexistent"))
SAMPLES = Path(os.environ.get("REAL_SAMPLES_DIR", "/nonexistent"))
pytestmark = pytest.mark.skipif(not (MODELS / "redimnet2plus_b6.onnx").exists() or not SAMPLES.is_dir(),
                                reason="real models/samples not available")


def test_fused_models_tell_people_apart():
    emb = voices.default_embedders(MODELS)
    assert sorted(emb) == ["redimnet2plus", "titanet"]
    vec = {name: voices.embed_all(voices.load_audio(SAMPLES / f"{name}.wav"), emb)
           for name in ("fangjun-sr-1", "fangjun-test-sr-1", "leijun-sr-1", "leijun-test-sr-1")}
    same = [voices.score(vec["fangjun-sr-1"], vec["fangjun-test-sr-1"]),
            voices.score(vec["leijun-sr-1"], vec["leijun-test-sr-1"])]
    diff = [voices.score(vec["fangjun-sr-1"], vec["leijun-sr-1"]),
            voices.score(vec["fangjun-test-sr-1"], vec["leijun-test-sr-1"])]
    print("same", same, "diff", diff)
    assert min(same) > voices.MATCH_THRESHOLD > max(diff)
