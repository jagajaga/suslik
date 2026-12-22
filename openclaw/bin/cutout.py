# SPDX-License-Identifier: AGPL-3.0-only
"""Local U²-Net portrait and object cutouts. Only the pinned weights are downloaded."""
import argparse
import hashlib
import os
from pathlib import Path
import tempfile
import urllib.request

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageChops, ImageOps

URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2netp.onnx"
SHA256 = "309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8"


def weights():
    root = Path(os.environ.get("OPENCLAW_STATE_DIR", Path.home() / ".openclaw")) / "models"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = root / "u2netp.onnx"
    if file.exists():
        data = file.read_bytes()
    else:
        with urllib.request.urlopen(URL, timeout=45) as r:
            data = r.read(6_000_000)
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("Invalid U²-Net model. Check the model cache or download.")
    if not file.exists():
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
            f.write(data)
        os.replace(f.name, file)
    return data


def cutout(image):
    src = ImageOps.exif_transpose(image).convert("RGBA")
    rgb = np.asarray(src.convert("RGB").resize((320, 320), Image.Resampling.LANCZOS), dtype=np.float32)
    rgb /= max(1.0, float(rgb.max()))
    rgb -= [0.485, 0.456, 0.406]
    rgb /= [0.229, 0.224, 0.225]
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    session = ort.InferenceSession(weights(), opts, providers=["CPUExecutionProvider"])
    out = session.run(None, {session.get_inputs()[0].name: rgb.transpose(2, 0, 1)[None]})[0][0, 0]
    span = float(out.max() - out.min())
    if not np.isfinite(span) or span < 1e-5:
        raise ValueError("Could not separate the subject from its background.")
    mask = Image.fromarray(((out - out.min()) * (255 / span)).astype("uint8"))
    src.putalpha(ImageChops.multiply(src.getchannel("A"), mask.resize(src.size, Image.Resampling.LANCZOS)))
    return src


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with Image.open(args.source) as original:
        result = cutout(original)
    with args.output.open("xb") as target:
        result.save(target, "PNG")
