# Dense geometry on a CPU worker

Use [MapAnything Apache](https://huggingface.co/facebook/map-anything-apache)
with overlapping, upright photos from one scene. The model estimates geometry
and camera positions. Different runs have independent reference frames. A
plausible alignment does not establish wall lengths or links to unseen rooms.
Check correspondence against the source before drawing a plan.

## Install

Use a fresh private directory on a networked x86-64 Linux builder with CPython
3.12. This setup uses the Apache 2.0 weights. Keep the licences and notices
from both source trees with the installation. Keep all model files outside
the application checkout.

```bash
set -euo pipefail
umask 077
mkdir model src
backbone=torch/hub/facebookresearch_dinov2_main
mkdir -p "$backbone"
fetch() {
  curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL "$1" -o "$2"
  printf '%s  %s\n' "$3" "$2" | sha256sum --check
}
fetch https://codeload.github.com/facebookresearch/map-anything/tar.gz/b9e220cd778b8559e8a868a553bc6890e684ae94 src.tar.gz 2cd79ae84f857a8a3a51de4cc081aef37d01a327f8fa6544cf22e1049c59df37
fetch https://codeload.github.com/facebookresearch/dinov2/tar.gz/7764ea0f912e53c92e82eb78a2a1631e92725fc8 dino.tar.gz c27dcdaf50e9fb5bbdf2bb529da357716372e19c6afab17d5350f3f0094aed4b
tar -xzf src.tar.gz -C src --strip-components=1
tar -xzf dino.tar.gz -C "$backbone" --strip-components=1
weights=https://huggingface.co/facebook/map-anything-apache/resolve/00f9c245bbcb60522d1ed7f9e9d88462c6e3f38a
fetch "$weights/config.json" model/config.json 65701d09d99ed37a21d295f0d138978b3d584ab3bccdbcb4a2853da212b676c5
fetch "$weights/model.safetensors" model/model.safetensors fa06c0fdccefc5048e072c85935d5789b1e36b307f3859033c17f9dcb9fd5201
python3.12 -m venv .venv
.venv/bin/pip install --index-url https://download.pytorch.org/whl/cpu torch==2.8.0+cpu torchvision==0.23.0+cpu torchaudio==2.8.0+cpu
.venv/bin/pip install -e ./src numpy==2.3.5 huggingface_hub==2.8.0 safetensors==0.8.0
.venv/bin/pip check
```

## Estimate

Run in a separate offline process. Mount the model directory and the
backbone read-only. Use an unprivileged user with read access to these files,
a private writable temporary directory and a new output file. For a container
without the editable install, include the source directory containing
`mapanything/` on PYTHONPATH alongside the installed dependencies.

```bash
.venv/bin/python /app/learned.py "$PWD" estimate.npz --long-edge 336 photos/0{1,2,3,4}.jpg
```

Choose 2–16 images with unique filenames. Start with four views at 336 pixels
on a memory-constrained worker. Omit the edge option to use the model's
default resolution. Higher resolution or more photos increases cost.

Read the output with `numpy.load(path, allow_pickle=False)`. Arrays share the
input view order. `names` contains basenames. `points` holds world XYZ estimates
in metres at shape (views, height, width, 3). Keep only pixels selected by the
boolean `mask`. The `confidence` map contains raw model scores. `poses` holds
4 × 4 camera-to-world transforms with X right, Y down and Z forward. The
3 × 3 `intrinsics` apply to the model's resized and cropped input pictures.

## Enable the offline service

On the builder, copy only the verified `model/`, `torch/hub/facebookresearch_dinov2_main/`,
the MapAnything package under the extracted source tree, licence files and `.venv/lib/python3.12/site-packages/`
into a new private directory with the same structure. Exclude editable install
hooks, caches and local install metadata. Ensure uid 1000 can read it. Load
the base worker image as described in the README. Set `PHOTO_MODEL` to the
absolute path of this directory and `STATE` to the OpenClaw state directory.

```bash
docker compose -f compose.yml -f compose.learned.yml up --no-build --pull never -d
```

With this overlay, supply `views` alongside `key` and `reconstruct: true`.
Choose 3 to 6 distinct gallery positions numbered from 1 to 99. Only these
photos are downloaded. The worker keeps their original numbers and processes
them in gallery order. Without a selection it uses the first six usable images
from the first twenty. Check `method`, `inputs` and `coverage` before using
a result. If model execution fails, the worker tries COLMAP in the time left.
Insufficient wall evidence is a valid result. Treat even a closed polygon as
an estimate. Do not connect separate models by hand without common landmarks.

Run `python check_dense.py` to test the geometry stage on synthetic inputs
without a model. Use `python dense.py estimate.npz new_directory` to export
the supported segments and camera directions for visual inspection.
