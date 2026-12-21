#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Run with python check_dense.py. Only numpy is required."""
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

import dense
import numpy as np


def scene(path, repeat=False, gap=False):
    """Ray-cast an L-shaped room with a distinct concave corner and optional missing wall."""
    h, w = 88, 112
    y, x = np.indices((h, w))
    intrinsic = np.array([[54, 0, w/2], [0, 54, h/2], [0, 0, 1]])
    rays = np.stack((x, y, np.ones_like(y)), axis=-1) @ np.linalg.inv(intrinsic).T
    outline = [(-3, -2), (2, -2), (2, .5), (.5, .5), (.5, 2), (-3, 2)]
    cameras, points, masks = [], [], []
    rng = np.random.default_rng(42)
    for yaw in np.linspace(0, 2*np.pi, 16, endpoint=False):
        c, s = np.cos(yaw), np.sin(yaw)
        pose = np.eye(4)
        pose[:3, :3] = [[c, 0, s], [0, 1, 0], [-s, 0, c]]
        pose[:3, 3] = [-.5, 0, 0] if repeat else [-.5+.32*c, .03*s, -.32*s]
        origin = pose[:3, 3]
        dirs = rays @ pose[:3, :3].T
        depth = 1.3 / np.maximum(np.abs(dirs[..., 1]), 1e-8)
        for a, b in zip(outline, outline[1:] + outline[:1]):
            axis = 0 if a[0] == b[0] else 2
            with np.errstate(divide="ignore", invalid="ignore"):
                t = (a[axis//2] - origin[axis]) / dirs[..., axis]
                along = origin[2-axis] + dirs[..., 2-axis]*t
            lo, hi = sorted((a[1-axis//2], b[1-axis//2]))
            depth = np.where((t > 0) & (along >= lo) & (along <= hi), np.minimum(t, depth), depth)
        p = origin + dirs * depth[..., None]
        good = p[..., 0] < 1.95 if gap else np.ones((h, w), bool)
        cameras.append(pose)
        points.append(p + rng.normal(0, .001, p.shape))
        masks.append(good)
    np.savez(path, points=points, poses=cameras, names=[f"{k}.jpg" for k in range(len(points))],
             mask=masks, intrinsics=np.repeat(intrinsic[None, :, :], len(points), axis=0))


class DenseGeometry(unittest.TestCase):
    def test_irregular_room(self):
        with tempfile.TemporaryDirectory() as d:
            source, out = Path(d)/"views.npz", Path(d)/"result"
            scene(source)
            dense.main(source, out)
            plan = json.loads((out/"plan.json").read_text())
            self.assertEqual(ElementTree.parse(out/"plan.svg").getroot().tag, "{http://www.w3.org/2000/svg}svg")
            self.assertEqual(plan["status"], "partial")
            self.assertEqual(plan["units"], "relative")
            self.assertEqual(plan["registered"], 16)
            self.assertEqual(plan["coverage"]["estimated_enclosures"], 1)
            polygon = np.asarray(plan["models"][0]["rooms"][0]["polygon"])
            self.assertEqual(len(polygon), 6)
            # The simulated room has area 17.75 in a 5 by 4 envelope.
            area = sum(dense.cross(p, q) for p, q in zip(polygon, np.roll(polygon, -1, axis=0))) / 2
            ratio = area / np.prod(np.ptp(polygon, axis=0))
            self.assertAlmostEqual(ratio, 17.75/20, delta=.025)

    def test_do_not_bridge_missing_wall(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)/"views.npz"
            scene(source, gap=True)
            plan = dense.analyse(source)
            self.assertEqual(plan["status"], "partial")
            self.assertEqual(plan["coverage"]["estimated_enclosures"], 0)

    def test_t_junctions(self):
        # A continuous wall at either end of two rooms is split at the partition.
        segments = [([0, 0], [4, 0]), ([4, 0], [4, 2]), ([4, 2], [0, 2]),
                    ([0, 2], [0, 0]), ([2, 0], [2, 2])]
        walls = [dict(a=a, b=b, views=[1, 2, 3]) for a, b in segments]
        self.assertEqual(len(dense.enclosures(walls, [[1, 1], [3, 1]])), 2)
        self.assertEqual(len(dense.enclosures(walls, [[1, 1]])), 1)
        self.assertEqual(dense.enclosures(walls, [[5, 5]]), [])

    def test_parallel_slices(self):
        primary = dict(a=[0, 0], b=[2, 0], support=800)
        duplicate = dict(a=[1.9, .04], b=[.4, .02], support=300)
        extension = dict(a=[2.5, 0], b=[4, 0], support=200)
        skew = dict(a=[0, .08], b=[2, .02], support=200)
        separate = dict(a=[0, .2], b=[2, .2], support=100)
        self.assertEqual(dense.distinct([extension, duplicate, skew, separate, primary]),
                         [primary, extension, separate])

    def test_small_and_one_way_overlaps(self):
        counts = np.array([[0, 1000, 950], [100, 0, 45], [440, 42, 0]])
        expected = [[False, False, True], [False, False, False], [True, False, False]]
        np.testing.assert_array_equal(dense.overlap_graph(counts, [15000, 12000, 20000]), expected)
        self.assertFalse(dense.overlap_graph(counts, [1000, 1000, 1000])[1, 2])

    def test_bad_inputs(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)/"views.npz"
            np.savez(source, points=np.ones((2, 2)))
            with self.assertRaises(ValueError):
                dense.analyse(source)

    def test_no_parallax(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)/"views.npz"
            scene(source, repeat=True)
            plan = dense.analyse(source)
            self.assertEqual(plan["status"], "insufficient")
            self.assertEqual(plan["registered"], 0)


if __name__ == "__main__":
    unittest.main()
