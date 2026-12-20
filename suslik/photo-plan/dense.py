#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Conservative top-down extraction from an offline MapAnything point map.

Input NPZ arrays: points [N,H,W,3] world coordinates, mask [N,H,W] bool,
poses [N,4,4] OpenCV camera-to-world, names [N] unicode. Optional intrinsics
[N,3,3] and confidence [N,H,W]. All lengths remain in relative units.
"""
import argparse
import json
import math
import os
from pathlib import Path

os.environ.update(OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
import numpy as np

from drawing import label


def unit(x):
    return x / np.maximum(1e-10, np.linalg.norm(x, axis=-1, keepdims=True))


def read(path):
    with np.load(path, allow_pickle=False) as data:
        points = data["points"]
        if points.ndim != 4 or points.shape[-1] != 3:
            raise ValueError("Expected an organized three-coordinate point map")
        n, h, w, _ = points.shape
        mask = data["mask"]
        poses = data["poses"].astype(float)
        names = data["names"].tolist()
        intrinsic = data.get("intrinsics")
        confidence = data.get("confidence")
        if not (2 <= n <= 64 and min(h, w) >= 24 and mask.shape == (n, h, w)
                and poses.shape == (n, 4, 4) and isinstance(names, list) and len(names) == n
                and all(isinstance(s, str) and s for s in names) and len(set(names)) == n
                and (intrinsic is None or intrinsic.shape == (n, 3, 3))
                and (confidence is None or confidence.shape == (n, h, w))):
            raise ValueError("Point map, masks and cameras must have matching shapes")
    if intrinsic is not None and (not np.isfinite(intrinsic).all()
                                  or np.any(intrinsic[:, (0, 1), (0, 1)] <= 0)):
        raise ValueError("Expected finite intrinsics with positive focal lengths")
    rotation = poses[:, :3, :3]
    if (not np.isfinite(poses).all() or not np.allclose(poses[:, 3], [0, 0, 0, 1])
            or not np.allclose(rotation @ rotation.transpose(0, 2, 1), np.eye(3), atol=.02)
            or np.any(np.linalg.det(rotation) < .98)):
        raise ValueError("Expected rigid camera-to-world poses")
    valid = (mask > 0) & np.isfinite(points).all(axis=-1)
    if confidence is not None:
        valid &= np.isfinite(confidence)
        for i in range(n):
            if valid[i].any():
                valid[i] &= confidence[i] >= np.percentile(confidence[i][valid[i]], 15)
    return points, poses, valid, names, intrinsic


def samples(points, poses, mask, intrinsic):
    """Retain surfaces seen from two non-coincident cameras with consistent depth."""
    n, h, w = mask.shape
    xyz, normals, neighbors = [], [], []
    camera = poses[:, :3, 3]
    rotations = poses[:, :3, :3]
    depth = np.zeros(mask.shape, dtype=np.float32)
    sy, sx = np.indices((h, w))
    approx = np.zeros((n, 3, 3))
    for i in range(n):
        local = (points[i] - camera[i]) @ rotations[i]
        depth[i] = local[..., 2]
        mask[i] &= depth[i] > 0
        if intrinsic is None and mask[i].any():
            # A centered pinhole estimate when no calibration was exported.
            coeff = []
            for axis, pixel, dimension in [(0, sx, w), (1, sy, h)]:
                ok = mask[i] & (np.abs(local[..., axis]) > depth[i] * .08)
                ratio = ((pixel[ok] - (dimension-1)/2) * depth[i][ok] / local[..., axis][ok])
                coeff.append(np.median(ratio) if len(ratio) else np.nan)
            approx[i] = [[coeff[0], 0, (w-1)/2], [0, coeff[1], (h-1)/2], [0, 0, 1]]
    if not mask.any():
        return {}, []
    if intrinsic is None:
        intrinsic = approx
    scale = np.median(depth[mask])
    stride = max(1, round(math.sqrt(h * w / 20000)))
    radius = max(1, min(h, w) // 90)
    for i in range(n):
        y, x = np.where(mask[i, radius:-radius:stride, radius:-radius:stride])
        x, y = x * stride + radius, y * stride + radius
        xyz.append(points[i, y, x].astype(float))
        # Estimate normals only on locally continuous surface patches.
        good = np.ones(len(x), bool)
        tangents = []
        for u, v in [(radius, 0), (0, radius)]:
            p, q = points[i, y+v, x+u], points[i, y-v, x-u]
            good &= mask[i, y+v, x+u] & mask[i, y-v, x-u]
            good &= np.maximum(np.linalg.norm(p-xyz[i], axis=1),
                               np.linalg.norm(q-xyz[i], axis=1)) < .1 * scale
            tangents.append(p - q)
        normal = unit(np.cross(*tangents))
        normal[~good] = 0
        normals.append(normal)
        neighbors.append(np.zeros((len(x), n), bool))
        for j in range(n):
            if np.linalg.norm(camera[i]-camera[j]) < .035 * scale:
                continue
            local = (xyz[i] - camera[j]) @ rotations[j]
            uvz = local @ intrinsic[j].T
            uv = np.rint(uvz[:, :2] / np.maximum(uvz[:, 2:], 1e-8))
            valid = (local[:, 2] > 0) & (uv >= 0).all(axis=1) & (uv < [w, h]).all(axis=1)
            u, v = uv[valid].astype(int).T
            error = np.abs(depth[j, v, u] - local[valid, 2])
            neighbors[i][valid, j] = mask[j, v, u] & (error < .035 * scale)
    # Symmetric overlap avoids treating a handful of accidental matches as a bridge.
    adj = np.array([a.sum(axis=0) for a in neighbors])
    linked = overlap_graph(adj, [len(view) for view in xyz])
    support = {}
    for i in range(n):
        keep = (neighbors[i] & linked[i]).any(axis=1)
        if keep.any():
            support[i] = (xyz[i][keep], normals[i][keep])
    return support, [(int(i), int(j), int(min(adj[i,j], adj[j,i])))
                     for i,j in zip(*np.where(np.triu(linked, 1)))]


def overlap_graph(counts, sizes):
    # A large map can easily have dozens of accidental agreements. Insist on
    # a meaningful fraction of each view, including the less-visible side.
    limit = np.maximum(60, np.asarray(sizes) * .02)
    directed = counts >= limit[:, None]
    return directed & directed.T


def groups(n, pairs):
    graph = [set() for _ in range(n)]
    for i, j, _ in pairs:
        graph[i].add(j)
        graph[j].add(i)
    seen = set()
    for i in range(n):
        if i not in seen:
            part, todo = set(), [i]
            while todo:
                j = todo.pop()
                if j not in part:
                    part.add(j)
                    todo.extend(graph[j] - part)
            seen.update(part)
            yield sorted(part)


def frame(poses, normals):
    """Refine the upright-camera prior using horizontal and vertical patches."""
    down = unit(np.median(poses[:, :3, 1], axis=0))
    if np.min(poses[:, :3, 1] @ down) < .85:
        return None
    normals = normals[np.linalg.norm(normals, axis=1) > .95]
    for _ in range(3):
        cosine = np.abs(normals @ down)
        vertical = normals[cosine < .24]
        flat = normals[cosine > .97]
        # Penalize departure from the camera vertical on poorly constrained scenes.
        mat = vertical.T @ vertical - flat.T @ flat - .2 * len(normals) * np.outer(down, down)
        g = np.linalg.eigh(mat)[1][:, 0]
        down = g if g @ down >= 0 else -g
    right = unit(np.cross(down, poses[0, :3, 2]))
    return np.stack((right, np.cross(down, right), down), axis=1)


def surfaces(xyz, normals, source):
    """Normal-guided plane voting in depth-normalized coordinates."""
    vertical = (np.abs(normals[:, 2]) < .2) & (np.linalg.norm(normals, axis=1) > .95)
    points, axes, ids = xyz[vertical], unit(normals[vertical, :2]), source[vertical]
    rng = np.random.default_rng(42)
    segments = []
    for _ in range(24):
        if len(points) < 80:
            break
        # Score a bounded sample, then refine on every associated point.
        sample = rng.choice(len(points), min(256, len(points)), replace=False)
        probes = rng.choice(len(points), min(2500, len(points)), replace=False)
        directions = axes[sample]
        offsets = (points[sample, :2] * directions).sum(axis=1)
        support = np.abs(points[probes, :2] @ directions.T - offsets) < .022
        support &= np.abs(axes[probes] @ directions.T) > .94
        k = support.sum(axis=0).argmax()
        normal, offset = directions[k], offsets[k]
        for _ in range(2):
            keep = ((np.abs(points[:, :2] @ normal - offset) < .022)
                    & (np.abs(axes @ normal) > .94))
            if keep.sum() < 60:
                break
            center = points[keep, :2].mean(axis=0)
            _, _, basis = np.linalg.svd(points[keep, :2] - center, full_matrices=False)
            direction, normal = basis
            offset = center @ normal
        block, views = points[keep], ids[keep]
        points, axes, ids = points[~keep], axes[~keep], ids[~keep]
        if len(block) < 80:
            continue
        along = (block[:, :2] - center) @ direction
        ordered = np.argsort(along)
        for group in np.split(ordered, np.flatnonzero(np.diff(along[ordered]) > .065) + 1):
            if len(group) < 80:
                continue
            cameras, counts = np.unique(views[group], return_counts=True)
            verified = cameras[counts >= 24]
            if len(verified) < 2:
                continue
            lo, hi = np.percentile(along[group], [.5, 99.5])
            if hi-lo < .22 or np.ptp(np.percentile(block[group, 2], [3, 97])) < .29:
                continue
            bins = np.histogram2d(along[group], block[group, 2], bins=(6, 5))[0]
            if ((bins >= 2).sum(axis=1) >= 3).sum() < 4:
                continue
            segments.append(dict(a=(center + direction * lo).tolist(),
                                 b=(center + direction * hi).tolist(), support=len(group),
                                 views=verified.tolist()))
    return distinct(segments)


def distinct(segments):
    # A softly warped surface can split into parallel slices. Keep the strongest
    # supported span, without stretching it to cover a second, weaker estimate.
    chosen = []
    for wall in sorted(segments, key=lambda s: -s["support"]):
        x, y = np.array([wall["a"], wall["b"]])
        for prior in chosen:
            a, b = np.array([prior["a"], prior["b"]])
            u, v = unit(b-a), unit(y-x)
            if abs(u @ v) < .99:
                continue
            lo, hi = sorted((u @ (x-a), u @ (y-a)))
            size = np.linalg.norm(b-a)
            left, right = max(lo, 0), min(hi, size)
            if right-left <= .65 * min(size, hi-lo):
                continue
            # Compare the shared span only. Perspective error in one endpoint
            # should not manufacture an extra wall beside an existing surface.
            gap = [abs(cross(v, a + u*t - x)) for t in (left, (left+right)/2, right)]
            if np.median(gap) <= .065 and max(gap) <= .10:
                break
        else:
            chosen.append(wall)
            if len(chosen) == 16:
                break
    return chosen


def align(walls, xyz, centers, facing):
    # Rotate the drawing as a whole to follow the strongest measured edge.
    # This never snaps other walls to a grid or forces right angles.
    if not walls:
        return
    u = unit(np.subtract(walls[0]["b"], walls[0]["a"]))
    if u[0] < 0:
        u *= -1
    rotation = np.array([[u[0], -u[1]], [u[1], u[0]]])
    xyz[:, :2] = xyz[:, :2] @ rotation
    centers[:] = centers @ rotation
    facing[:] = facing @ rotation
    for wall in walls:
        for end in ("a", "b"):
            wall[end] = (wall[end] @ rotation).tolist()


def cross(a, b):
    return float(a[0]*b[1] - a[1]*b[0])


def contains(poly, p):
    count = 0
    for a, b in zip(poly, np.roll(poly, -1, axis=0)):
        if (a[1] > p[1]) != (b[1] > p[1]):
            count += p[0] < a[0] + (p[1]-a[1]) * (b[0]-a[0]) / (b[1]-a[1])
    return count % 2 == 1


def enclosures(walls, cameras):
    """Trace bounded faces of the arrangement, including concave and oblique rooms.

    A pair of finite segments can meet only within a small corner tolerance.
    A T junction splits the long wall. No axis alignment or bounding box fill.
    """
    lines = [(np.array(w["a"]), np.subtract(w["b"], w["a"])) for w in walls]
    vertices, joints = [], [[] for _ in lines]
    for i, (a, u) in enumerate(lines):
        for j, (b, v) in enumerate(lines[:i]):
            det = cross(u, v)
            if abs(det) < .2 * np.linalg.norm(u) * np.linalg.norm(v):
                continue
            t, s = cross(b-a, v) / det, cross(b-a, u) / det
            if (max(-t, t-1) * np.linalg.norm(u) > .07
                    or max(-s, s-1) * np.linalg.norm(v) > .07):
                continue
            vertex = a + t*u
            idx = next((k for k, p in enumerate(vertices) if np.linalg.norm(vertex-p) < .025), len(vertices))
            if idx == len(vertices):
                vertices.append(vertex)
            joints[i].append((t, idx))
            joints[j].append((s, idx))
    adj, owners = [set() for _ in vertices], {}
    for i, line in enumerate(joints):
        order = sorted(line)
        for (_, a), (_, b) in zip(order, order[1:]):
            if a != b:
                adj[a].add(b)
                adj[b].add(a)
                owners[a, b] = owners[b, a] = i
    rings = [sorted(edges, key=lambda k: math.atan2(*(vertices[k]-vertices[i])[::-1]))
             for i, edges in enumerate(adj)]
    seen, rooms = set(), []
    for start in owners:
        if start in seen:
            continue
        chain = []
        a, b = start
        while (a, b) not in seen:
            seen.add((a, b))
            chain.append((a, b))
            a, b = b, rings[b][rings[b].index(a)-1]
        if len({u for u, _ in chain}) != len(chain):
            continue
        area = sum(cross(vertices[u], vertices[v]) for u, v in chain) / 2
        if area < .15:
            continue
        polygon = np.array([vertices[u] for u, _ in chain])
        if not any(contains(polygon, c) for c in cameras):
            continue
        indices = sorted({owners[e] for e in chain})
        if len({i for k in indices for i in walls[k]["views"]}) < 3:
            continue
        rooms.append(dict(polygon=polygon.tolist(), walls=indices, confidence="estimated"))
    return rooms


def analyse(path):
    points, poses, mask, names, calibration = read(path)
    views, pairs = samples(points, poses, mask, calibration)
    components = list(groups(len(names), pairs))
    warnings = [
        "Learned geometry may combine unrelated rooms. Scale and surface types are unverified.",
        "Separate groups have independent coordinates. Do not join their outlines.",
        "Polygons are tentative visible enclosures. No apartment footprint or dimensions inferred.",
    ]
    models, registered = [], 0
    for part in components:
        if len(part) < 2:
            continue
        coords = np.concatenate([views[i][0] for i in part])
        normals = np.concatenate([views[i][1] for i in part])
        ids = np.repeat(part, [len(views[i][0]) for i in part])
        axes = frame(poses[part], normals)
        if axes is None:
            warnings.append("Skipped views with inconsistent camera verticals.")
            continue
        origin = np.median(poses[part, :3, 3], axis=0)
        scale = np.median(np.linalg.norm(coords - poses[ids, :3, 3], axis=1))
        xyz = ((coords - origin) @ axes) / scale
        xy = ((poses[part, :3, 3] - origin) @ axes[:, :2]) / scale
        facing = unit(poses[part, :3, 2] @ axes[:, :2])
        walls = surfaces(xyz, normals @ axes, ids)
        align(walls, xyz, xy, facing)
        rooms = enclosures(walls, xy)
        for wall in walls:
            wall["views"] = [names[i] for i in wall["views"]]
        cameras = [dict(photo=names[i], x=p[0], y=p[1], dx=d[0], dy=d[1])
                   for i, p, d in zip(part, xy, facing)]
        visible = xyz[np.linalg.norm(xyz, axis=1) < 5, :2]
        models.append(dict(photos=[names[i] for i in part], cameras=cameras, walls=walls,
                           rooms=rooms, warnings=[] if rooms else ["No supported enclosure."],
                           dense_points=len(xyz), points=visible[::max(1, math.ceil(len(visible)/2500))].tolist()))
        registered += len(part)
    return dict(status="partial" if any(m["walls"] for m in models) else "insufficient",
                units="relative", photos=len(names), registered=registered, warnings=warnings,
                components=[[names[i] for i in part] for part in components], models=models,
                pairs=[[names[i], names[j], count, "DEPTH_AGREEMENT"] for i,j,count in pairs],
                coverage=dict(views=registered, groups=len(models), supported_points=sum(m["dense_points"] for m in models),
                              wall_candidates=sum(len(m["walls"]) for m in models),
                              estimated_enclosures=sum(len(m["rooms"]) for m in models)))


def diagram(plan):
    body = [
        label(24, 44, "Estimated surfaces", 30, 700),
        label(24, 78, f'{plan["registered"]} of {plan["photos"]} views linked  ·  Relative scale', 20),
        label(24, 109, "Independent groups cannot be joined into a floor plan."),
    ]
    y = 132
    for index, model in enumerate(plan["models"], 1):
        walls, rooms, cameras = model["walls"], model["rooms"], model["cameras"]
        points = model["points"] + [[c["x"], c["y"]] for c in cameras]
        points += [w[k] for w in walls for k in ("a", "b")]
        points += [p for room in rooms for p in room["polygon"]]
        lo, hi = np.min(points, axis=0), np.max(points, axis=0)
        scale = min(np.array([456, 460]) / np.maximum(hi - lo, .001))
        height = max(160, math.ceil((hi[1]-lo[1]) * scale) + 72)
        offset = np.array([300, y+48+height/2]) - (lo+hi)*scale/2

        def project(p):
            x1, y1 = np.asarray(p)*scale + offset
            return f"{x1:.2f} {y1:.2f}"

        surfaces = "possible wall" if len(walls) == 1 else "possible walls"
        count = "enclosure" if len(rooms) == 1 else "enclosures"
        body.append(label(24, y+25, f"Group {index}  ·  {len(walls)} {surfaces}  ·  {len(rooms)} {count}", 19, 650))
        body.append(f'<rect x="24" y="{y+48}" width="552" height="{height}" rx="14" fill="#eef2f4"/>')
        for room in rooms:
            polygon = " ".join(project(p) for p in room["polygon"])
            body.append(f'<polygon points="{polygon}" fill="#b9e5d7"/>')
        dots = "".join(f"M{project(p)}h.1" for p in model["points"])
        body.append(f'<path d="{dots}" stroke="#476861" opacity=".3" stroke-width="2"/>')
        for wall in walls:
            body.append(f'<path d="M{project(wall["a"])}L{project(wall["b"])}" stroke="#15463b" stroke-width="5"/>')
        for cam in cameras:
            xy = project((cam["x"], cam["y"]))
            angle = math.degrees(math.atan2(cam["dy"], cam["dx"]))
            body.append(f'<path transform="translate({xy}) rotate({angle:.2f})" d="M-5 -4 L9 0 L-5 4 L-3 0 Z" '
                        'fill="#1148bc" stroke="white" stroke-width="1.5"/>')
        y += height + 68
    if not plan["models"]:
        body.append(label(24, y+25, "Too little agreement between photographs.", 20, 650))
        y += 52
    else:
        body.append(label(24, y+22, "Blue arrows show camera direction. Green areas are estimates."))
        y += 34
    body.extend([label(24, y+22, "Furniture may look like walls. Dimensions remain unknown."),
                 label(24, y+48, "A shared viewpoint does not establish a room boundary.")])
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="100%" preserveAspectRatio="xMidYMin meet" '
            f'viewBox="0 0 600 {y+76}" font-family="sans-serif" fill="#16342e" stroke-linecap="round">'
            f'<title>Estimated surfaces</title><rect width="100%" height="100%" fill="white"/>'
            + "".join(body) + "</svg>")


def main(source, output):
    result = analyse(source)
    raw = json.dumps(result, allow_nan=False, indent=2)
    svg = diagram(result)
    output.mkdir(parents=True, exist_ok=False)
    (output / "plan.json").write_text(raw, encoding="utf-8")
    (output / "plan.svg").write_text(svg, encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("npz", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.npz, args.output)
