#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Reproduce the public redimnet2plus_b6.onnx that suslik/deploy/meetings-models.sha256 pins: the PUBLIC ReDimNet2+
# weights of lab260ru/redimnet2-plus (MIT on GitHub, Apache-2.0 on Hugging Face) at a pinned commit, exported by
# export_redimnet2plus.py in a pinned container with pinned packages. Fails unless the result has the pinned checksum.
#
#   tools/export_public_redimnet2plus.sh OUT_DIR      (needs docker and network; about 3 GB of downloads)
#
# The release public-models-v1 holds this output and nothing else; to replace it, upload only what this script wrote:
#   gh release upload public-models-v1 OUT_DIR/redimnet2plus_b6.onnx --clobber
set -euo pipefail
OUT=${1:?usage: export_public_redimnet2plus.sh OUT_DIR}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PINS=$HERE/../../../deploy/meetings-models.sha256
UPSTREAM=https://github.com/lab260ru/redimnet2-plus
COMMIT=2a8d6dbd6d85e337a20b1d74ed3323c44bff86c5
WEIGHTS_SHA=57056ea3ff1afcf6d825f0f44abc0a4c68fcdd6738ec36e23017df060712f02b
IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WANT=$(awk '$2 == "redimnet2plus_b6.onnx" { print $1 }' "$PINS")
[[ -n "$WANT" ]] || { echo "no redimnet2plus_b6.onnx pin in $PINS" >&2; exit 1; }

mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
git clone -q "$UPSTREAM" "$work/up"
git -C "$work/up" checkout -q "$COMMIT"
echo "$WEIGHTS_SHA  $work/up/weights/pytorch_model_fsdp.bin" | sha256sum -c --status \
  || { echo "upstream weights at $COMMIT are not the pinned public ones" >&2; exit 1; }
cp "$HERE/export_redimnet2plus.py" "$work/"
cat > "$work/requirements.txt" <<'REQ'
antlr4-python3-runtime==4.9.3
filelock==4.2.4
fsspec==2026.9.0
hydra-core==1.3.8
Jinja2==3.1.6
MarkupSafe==3.0.3
ml_dtypes==0.7.0
mpmath==1.3.0
networkx==3.7
numpy==2.5.5
omegaconf==2.3.1
onnx==1.23.2
onnxruntime==1.32.0
packaging==26.4
protobuf==7.36.2
PyYAML==6.0.4
scipy==1.18.1
sympy==1.14.0
torch==2.15.0+cpu
torchaudio==2.11.1+cpu
typing_extensions==4.16.0
flatbuffers==25.12.19
REQ
docker run --rm --network bridge -v "$work:/w" -w /w "$IMAGE" bash -c '
  set -e
  pip install -q --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt >/dev/null
  PYTHONPATH=up python export_redimnet2plus.py up/weights/pytorch_model_fsdp.bin redimnet2plus_b6.onnx'
echo "$WANT  $work/redimnet2plus_b6.onnx" | sha256sum -c --status \
  || { echo "export checksum $(sha256sum < "$work/redimnet2plus_b6.onnx" | cut -c1-64) is not the pinned $WANT" >&2; exit 1; }
cp "$work/redimnet2plus_b6.onnx" "$OUT/"
echo "$OUT/redimnet2plus_b6.onnx: the pinned public export"
