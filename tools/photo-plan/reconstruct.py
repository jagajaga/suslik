#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Offline, unscaled top-down geometry from overlapping upright photographs."""
import argparse
import json
import os
import sqlite3
from pathlib import Path

os.environ.update(OMP_NUM_THREADS="4", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
import numpy as np
import pycolmap as pc

from drawing import render

MIN_INLIERS = 15


def overlap(db):
    with sqlite3.connect(db) as con:
        names = dict(con.execute("select image_id, name from images"))
        adj = {v: set() for v in names.values()}
        edges = []
        for pair, n, config in con.execute(
            "select pair_id, rows, config from two_view_geometries where rows >= ?",
            (MIN_INLIERS,),
        ):
            i, j = divmod(pair, 2147483647)
            a, b = sorted((names[i], names[j]))
            edges.append([a, b, n, pc.TwoViewGeometryConfiguration(config).name])
            adj[a].add(b)
            adj[b].add(a)
    seen, groups = set(), []
    for name in sorted(adj):
        if name in seen:
            continue
        group = set()
        queue = [name]
        while queue:
            current = queue.pop()
            if current not in group:
                group.add(current)
                queue.extend(adj[current] - group)
        seen.update(group)
        groups.append(sorted(group))
    return groups, sorted(edges)


def lines(xyz):
    """Fit measured spans of vertical surfaces. Never join separate spans into a room."""
    rng = np.random.default_rng(42)
    scale = np.linalg.norm(np.ptp(np.percentile(xyz[:, :2], [5, 95], axis=0), axis=0))
    if scale < 1e-8:
        return []
    tolerance = scale * .012
    min_support = max(24, int(len(xyz) * .06))
    remaining = xyz.copy()
    walls = []
    for _ in range(10):
        if len(remaining) < min_support:
            break
        xy = remaining[:, :2]
        # A vertical plane becomes a line in the horizontal projection.
        sample = xy[rng.integers(len(xy), size=(384, 2))]
        delta = sample[:, 1] - sample[:, 0]
        lengths = np.linalg.norm(delta, axis=1)
        valid = lengths > scale * .12
        if not valid.any():
            break
        normals = delta[valid][:, ::-1] * [-1, 1] / lengths[valid, None]
        offsets = (normals * sample[valid, 0]).sum(axis=1)
        subset = xy[rng.choice(len(xy), min(1500, len(xy)), replace=False)]
        best = np.argmax((np.abs(subset @ normals.T - offsets) < tolerance).sum(axis=0))
        keep = np.abs(xy @ normals[best] - offsets[best]) < tolerance
        if keep.sum() < min_support:
            break
        # Refine the direction using orthogonal least squares.
        center = xy[keep].mean(axis=0)
        _, _, axes = np.linalg.svd(xy[keep] - center, full_matrices=False)
        keep = np.abs((xy - center) @ axes[1]) < tolerance
        support, remaining = remaining[keep], remaining[~keep]
        along = (support[:, :2] - center) @ axes[0]
        # Split at unsupported gaps rather than extending a wall across them.
        order = np.argsort(along)
        for group in np.split(order, np.flatnonzero(np.diff(along[order]) > scale * .1) + 1):
            if len(group) < min_support:
                continue
            lo, hi = np.percentile(along[group], [3, 97])
            height = np.ptp(np.percentile(support[group, 2], [5, 95]))
            if hi - lo < scale * .16 or height < scale * .1:
                continue
            # Reject a single horizontal shelf edge with a few off-plane features.
            bins = np.histogram2d(along[group], support[group, 2], bins=(4, 3))[0]
            if ((bins > 0).sum(axis=1) >= 2).sum() < 3:
                continue
            walls.append(dict(a=(center + axes[0] * lo).tolist(),
                              b=(center + axes[0] * hi).tolist(), support=len(group)))
    return walls


def project(model):
    """Gravity is estimated from image orientation. Metric scale is unobservable."""
    images = sorted((model.images[i] for i in model.reg_image_ids()), key=lambda im: im.name)
    result = dict(photos=[im.name for im in images], points=[], cameras=[], walls=[],
                  sparse_points=model.num_points3D(), warnings=[])
    if len(images) < 3:
        result["warnings"].append("Too few registered cameras.")
        return result
    rotations = np.array([im.cam_from_world().rotation.matrix() for im in images])
    centers = np.array([im.projection_center() for im in images])
    down = np.median(rotations[:, 1], axis=0)
    if np.linalg.norm(down) < .7:
        result["warnings"].append("No consistent camera vertical.")
        return result
    down /= np.linalg.norm(down)
    if np.min(rotations[:, 1] @ down) < np.cos(np.radians(20)):
        result["warnings"].append("Excessive camera tilt or rotation.")
        return result
    right = np.cross(down, rotations[0, 2])
    right /= np.linalg.norm(right)
    basis = np.stack((right, np.cross(down, right), down), axis=1)
    origin = np.median(centers, axis=0)
    xyz = []
    by_id = dict(zip([im.image_id for im in images], centers))
    for p in model.points3D.values():
        if not 0 <= p.error <= 2 or not np.isfinite(p.xyz).all():
            continue
        views = {obs.image_id for obs in p.track.elements}
        if len(views) < 3:
            continue
        rays = p.xyz - np.array([by_id[i] for i in views])
        norms = np.linalg.norm(rays, axis=1)
        if norms.min() <= 0:
            continue
        rays /= norms[:, None]
        if (rays @ rays.T).min() > np.cos(np.radians(4)):
            continue
        xyz.append((p.xyz - origin) @ basis)
    if len(xyz) < 30:
        result["warnings"].append("Too few points seen in three views with usable parallax.")
        return result
    xyz = np.asarray(xyz)
    center = np.median(xyz, axis=0)
    distance = np.linalg.norm(xyz - center, axis=1)
    xyz = xyz[distance <= 5 * np.median(distance)]
    if len(xyz) < 30:
        result["warnings"].append("Too few inliers after outlier removal.")
        return result
    result["points"] = xyz[:, :2].tolist()
    result["walls"] = lines(xyz)
    for im, pos, rotation in zip(images, (centers - origin) @ basis, rotations):
        heading = rotation[2] @ basis[:, :2]
        heading /= np.linalg.norm(heading)
        result["cameras"].append(dict(photo=im.name, x=pos[0], y=pos[1], dx=heading[0], dy=heading[1]))
    if not result["walls"]:
        result["warnings"].append("No vertical wall segment met the support threshold.")
    return result


def analyse(db, models):
    groups, pairs = overlap(db)
    results = [project(m) for m in models.values()]
    registered = {name for result in results for name in result["photos"]}
    usable = any(m["walls"] for m in results)
    warnings = [
        "Upright photos assumed. Scale, vertical direction and surface type are unverified.",
        "Wall candidates may be furniture or decoration. No enclosed footprint inferred.",
    ]
    if len(groups) > 1 or len(results) > 1:
        warnings.append("Disconnected views. Never align separate models by their coordinates.")
    return dict(status="partial" if usable else "insufficient", units="relative",
                photos=sum(map(len, groups)), registered=len(registered),
                components=groups, pairs=pairs, models=results, warnings=warnings)


def main(photos, out):
    if not photos.is_dir():
        raise ValueError("Provide a directory of input images")
    files = sorted(photos.iterdir())
    if not 3 <= len(files) <= 64 or any(
        p.is_symlink() or not p.is_file() or p.suffix.lower() not in {".jpg", ".jpeg", ".png"}
        for p in files
    ):
        raise ValueError("Provide a flat directory of 3 to 64 JPEG or PNG photographs")
    out.mkdir(parents=True, exist_ok=False)
    db = out / "database.db"
    sparse = out / "sparse"
    sparse.mkdir()
    # Serial extraction keeps database IDs stable. Matching and mapping use four threads.
    pc.extract_features(
        db, photos, camera_mode=pc.CameraMode.PER_IMAGE,
        extraction_options=pc.FeatureExtractionOptions(num_threads=1, use_gpu=False),
        device=pc.Device.cpu,
    )
    verify = pc.TwoViewGeometryOptions(min_num_inliers=MIN_INLIERS)
    verify.ransac.random_seed = 42
    pc.match_exhaustive(
        db, matching_options=pc.FeatureMatchingOptions(num_threads=4, use_gpu=False),
        verification_options=verify, device=pc.Device.cpu,
    )
    options = pc.IncrementalPipelineOptions(
        num_threads=4, random_seed=42, min_model_size=3, min_num_matches=MIN_INLIERS,
    )
    models = pc.incremental_mapping(db, photos, sparse, options=options)
    plan = analyse(db, models)
    if plan["photos"] != len(files):
        raise ValueError("One or more input photographs could not be decoded")
    (out / "plan.json").write_text(json.dumps(plan, allow_nan=False, indent=2), encoding="utf-8")
    (out / "plan.svg").write_text(render(plan), encoding="utf-8")
    print(plan["status"], plan["registered"], "of", plan["photos"], "photos registered")
    return plan


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("photos", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.photos.resolve(), args.output.resolve())
