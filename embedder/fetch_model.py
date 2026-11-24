# SPDX-License-Identifier: AGPL-3.0-only
"""Build step: put voyage-4-nano's files, at one pinned revision, into the image.

    python fetch_model.py REPO REVISION DEST SHA256_WEIGHTS SHA256_CODE

Fails unless the repository answers that the revision is exactly REVISION (a full commit id, not
a branch), and unless the weights and the model's own code (run with trust_remote_code) have the
checksums the Dockerfile pins. Only what loading needs is kept: no README, images or cache.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys

from huggingface_hub import HfApi, snapshot_download

FILES = ["config.json", "config_sentence_transformers.json", "modules.json", "sentence_bert_config.json",
         "1_Pooling/config.json", "model.safetensors", "modeling_qwen3_bidirectional.py", "tokenizer.json",
         "tokenizer_config.json", "vocab.json", "merges.txt", "LICENSE.txt", "NOTICE.txt"]


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main(repo: str, revision: str, dest: str, weights_sum: str, code_sum: str) -> int:
    if len(revision) != 40:
        print(f"fetch_model: {revision!r} is not a full commit id", file=sys.stderr)
        return 1
    info = HfApi().model_info(repo, revision=revision)
    if info.sha != revision:
        print(f"fetch_model: {repo}@{revision} resolves to {info.sha}", file=sys.stderr)
        return 1
    snapshot_download(repo, revision=revision, local_dir=dest, allow_patterns=FILES)
    shutil.rmtree(os.path.join(dest, ".cache"), ignore_errors=True)
    for name, want in (("model.safetensors", weights_sum), ("modeling_qwen3_bidirectional.py", code_sum)):
        got = sha256(os.path.join(dest, name))
        if got != want:
            print(f"fetch_model: {name} has sha256 {got}, expected {want}", file=sys.stderr)
            return 1
    missing = [f for f in FILES if not os.path.isfile(os.path.join(dest, f))]
    if missing:
        print(f"fetch_model: missing {', '.join(missing)}", file=sys.stderr)
        return 1
    print(f"fetch_model: {repo}@{revision} -> {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:6]))
