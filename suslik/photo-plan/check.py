#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Run the offline geometry checks with python check.py."""
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from xml.etree import ElementTree

import reconstruct
import numpy as np


def write_png(path, pixels):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    height, width = pixels.shape
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    data = b"".join(b"\0" + row.tobytes() for row in pixels)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                     + chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))


def corner(photos):
    """Render a textured 90 degree corner with a known camera path and pinhole projection."""
    rng = np.random.default_rng(42)
    textures = rng.integers(0, 256, size=(2, 256, 256))
    width, height = 640, 480
    y, x = np.indices((height, width))
    u, v = (x + .5 - width / 2) / (1.2 * width), (y + .5 - height / 2) / (1.2 * width)
    for i, cx in enumerate(np.linspace(-1.3, .9, 7)):
        cz = .4 * np.cos(cx * 2)
        yaw = np.arctan2(2 - cx, 4 - cz)
        dx, dz = np.sin(yaw) + u * np.cos(yaw), np.cos(yaw) - u * np.sin(yaw)
        # Each ray ends at whichever of z=4 or x=2 it strikes first.
        t = np.minimum((4 - cz) / dz, (2 - cx) / np.maximum(dx, 1e-8))
        right = cx + t * dx > 2 - 1e-8
        along = np.where(right, 4 - (cz + t * dz), 2 - (cx + t * dx))
        across = t * v + 3
        image = np.zeros_like(u)
        for freq, weight in [(5, .15), (16, .25), (38, .60)]:
            image += weight * textures[right.astype(int), (across * freq).astype(int) % 256,
                                       (along * freq).astype(int) % 256]
        write_png(photos / f"{i:02}.png", image.astype("uint8"))


class Geometry(unittest.TestCase):
    def test_corner(self):
        with tempfile.TemporaryDirectory() as d:
            photos, out = Path(d) / "photos", Path(d) / "analysis"
            photos.mkdir()
            corner(photos)
            reconstruct.main(photos, out)
            plan = json.loads((out / "plan.json").read_text())
            self.assertEqual(plan["status"], "partial")
            self.assertEqual(plan["units"], "relative")
            self.assertEqual(plan["registered"], 7)
            self.assertEqual(len(plan["models"]), 1)
            model = plan["models"][0]
            self.assertEqual(len(model["walls"]), 2)
            v, w = [np.subtract(line["b"], line["a"]) for line in model["walls"]]
            cos = np.dot(v, w) / (np.linalg.norm(v) * np.linalg.norm(w))
            self.assertLess(abs(cos), np.sin(np.radians(4)))
            self.assertEqual(ElementTree.parse(out / "plan.svg").getroot().tag, "{http://www.w3.org/2000/svg}svg")

    def test_floor_texture_is_not_a_wall(self):
        rng = np.random.default_rng(42)
        xy = rng.random((300, 2))
        self.assertEqual(reconstruct.lines(np.column_stack((xy, np.zeros(len(xy))))), [])

    def test_no_geometry(self):
        with tempfile.TemporaryDirectory() as d:
            photos, out = Path(d) / "photos", Path(d) / "analysis"
            photos.mkdir()
            for n in range(3):
                write_png(photos / f"{n}.png", np.full((300, 500), 50 * n, dtype=np.uint8))
            plan = reconstruct.main(photos, out)
            self.assertEqual(plan["status"], "insufficient")
            self.assertEqual(plan["registered"], 0)
            self.assertEqual(len(plan["components"]), 3)
            self.assertEqual(plan["models"], [])


if __name__ == "__main__":
    unittest.main()
