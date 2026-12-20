#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Estimate dense scene geometry from local photos with MapAnything Apache."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

os.environ.update(
    HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="3",
    OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="3",
)

import numpy as np
from PIL import Image
import torch

MODEL_FILES = {
    "config.json": "65701d09d99ed37a21d295f0d138978b3d584ab3bccdbcb4a2853da212b676c5",
    "model.safetensors": "fa06c0fdccefc5048e072c85935d5789b1e36b307f3859033c17f9dcb9fd5201",
}


def load_model(root):
    root = root.resolve(strict=True)
    for name, digest in MODEL_FILES.items():
        with (root / "model" / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Unexpected MapAnything Apache file: {name}")
    torch.set_num_threads(3)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    from mapanything.models import MapAnything

    # UniCeption normally contacts GitHub to discover the default branch.
    # Restrict that one encoder load to the pinned, already installed source.
    load = torch.hub.load

    def load_local(repo, model, *, force_reload=False, pretrained):
        if repo != "facebookresearch/dinov2" or model != "dinov2_vitg14" or pretrained:
            raise ValueError("Unexpected Torch Hub request")
        path = root / "torch" / "hub" / "facebookresearch_dinov2_main"
        return load(str(path), model, source="local", pretrained=False)

    from safetensors.torch import load_file

    config = json.loads((root / "model" / "config.json").read_text())
    config["encoder_config"]["torch_hub_pretrained"] = False
    # Allocate only shapes during construction. Assign the read-only checkpoint
    # pages directly so cold weights can be evicted under memory pressure.
    with patch.object(torch.hub, "load", load_local), torch.device("meta"):
        model = MapAnything(**config)
    weights = load_file(root / "model" / "model.safetensors", device="cpu")
    # Safetensors serializes shared parameters once. Restore their aliases
    # by tensor identity before requiring an exact state-dict match.
    params = model.state_dict(keep_vars=True)
    shared = {id(params[name]): weight for name, weight in weights.items()}
    for name in params.keys() - weights.keys():
        weights[name] = shared[id(params[name])]
    model.load_state_dict(weights, strict=True, assign=True)
    if any(buf.is_meta for buf in model.buffers()):
        raise RuntimeError("Model has an uninitialised buffer")
    return model.eval()


@torch.inference_mode()
def reconstruct(model, files, *, long_edge=None):
    from mapanything.utils.image import load_images

    names = [p.name for p in files]
    if not 2 <= len(files) <= 16 or len(set(names)) != len(names):
        raise ValueError("Provide 2 to 16 overlapping photos with distinct file names")
    for path in files:
        if path.suffix.lower() not in (".jpg", ".jpeg", ".png") or path.stat().st_size > 12 * 1024**2:
            raise ValueError("Expected local JPEG or PNG of at most 12 MiB")
        with Image.open(path, formats=("JPEG", "PNG")) as im:
            if im.width * im.height > 20_000_000 or min(im.size) < 64:
                raise ValueError("Unexpected photo dimensions")
            im.verify()
    if long_edge not in (None, 336, 392, 518):
        raise ValueError("Unsupported long edge")
    options = dict(resize_mode="longest_side", size=long_edge) if long_edge else {}
    views = load_images([str(p.resolve(strict=True)) for p in files], **options)
    if len(views) != len(files):
        raise ValueError("Could not decode every photo")
    predictions = model.infer(
        views, memory_efficient_inference=True, minibatch_size=1,
        use_amp=False, apply_mask=True, mask_edges=True, apply_confidence_mask=False,
    )

    def stack(field):
        return np.stack([view[field][0].cpu().float().numpy() for view in predictions])

    points = stack("pts3d")
    confidence = stack("conf")
    mask = stack("mask")[..., 0].astype(bool)
    poses = stack("camera_poses")
    intrinsics = stack("intrinsics")
    n = len(files)
    if (points.shape != (*mask.shape, 3) or mask.ndim != 3 or mask.shape[0] != n
            or confidence.shape != mask.shape or poses.shape != (n, 4, 4)
            or intrinsics.shape != (n, 3, 3) or not np.isfinite(poses).all()
            or not np.isfinite(intrinsics).all()):
        raise ValueError("Unexpected geometry output")
    mask &= np.isfinite(points).all(axis=-1) & np.isfinite(confidence)
    if not mask.any(axis=(1, 2)).all():
        raise ValueError("A view has no valid geometry")
    return dict(names=np.asarray(names), points=points, poses=poses, mask=mask,
                confidence=confidence, intrinsics=intrinsics)


def save_geometry(output, data):
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        bundle = Path(tmp) / "geometry.npz"
        np.savez_compressed(bundle, allow_pickle=False, **data)
        os.link(bundle, output)
    print(f"{len(data['names'])} views, {data['mask'].sum()} valid points")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Local model installation directory")
    parser.add_argument("output", type=Path, help="New .npz file")
    parser.add_argument("photos", type=Path, nargs="+")
    parser.add_argument("--long-edge", choices=(336, 392, 518), type=int)
    args = parser.parse_args()
    if args.output.suffix != ".npz" or args.output.exists():
        parser.error("Choose a new .npz path")
    data = reconstruct(load_model(args.root), args.photos, long_edge=args.long_edge)
    save_geometry(args.output, data)


if __name__ == "__main__":
    main()
