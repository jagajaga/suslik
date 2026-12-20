# SPDX-License-Identifier: AGPL-3.0-only
"""Static SVG. Never interpolate filenames, input text or embedded image references."""

import math


def label(x, y, text, size=17, weight=450):
    return f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}">{text}</text>'


def panel(model, index):
    points, cameras, walls = model["points"], model["cameras"], model["walls"]
    bounds = points + [[c["x"], c["y"]] for c in cameras] + [w[k] for w in walls for k in ("a", "b")]
    x, y = zip(*bounds)
    dx, dy = max(x) - min(x), max(y) - min(y)
    scale = min(464 / max(dx, 1e-8), 500 / max(dy, 1e-8))
    height = max(176, math.ceil(dy * scale) + 88)
    x0 = 300 - (max(x) + min(x)) * scale / 2
    y0 = 58 + height / 2 - (max(y) + min(y)) * scale / 2

    def project(p):
        return f"{x0 + p[0] * scale:.2f} {y0 + p[1] * scale:.2f}"

    content = [
        label(24, 35, f"View group {index}  ·  {len(cameras)} cameras  ·  {len(points):,} points", 19, 650),
        f'<rect x="24" y="58" width="552" height="{height}" rx="14" fill="#eaf0ef"/>',
    ]
    # Downsample the dots for display only. All points remain available in the JSON file.
    dots = "".join(f"M{project(p)}h.1" for p in points[::math.ceil(len(points) / 2500)])
    content.append(f'<path d="{dots}" stroke="#386861" opacity=".58" stroke-width="3"/>')
    for wall in walls:
        content.append(f'<path d="M{project(wall["a"])}L{project(wall["b"])}" '
                       f'stroke="#a63b14" stroke-width="6"><title>{wall["support"]} points</title></path>')
    for i, camera in enumerate(cameras, 1):
        angle = math.degrees(math.atan2(camera["dy"], camera["dx"]))
        position = project((camera["x"], camera["y"]))
        content.append(f'<g transform="translate({position}) rotate({angle:.2f})">'
                       f'<title>Camera {i}</title><path d="M-9 -7 L16 0 L-9 7 L-5 0 Z" '
                       'fill="#124aaa" stroke="white" stroke-width="1.5"/></g>')
    return "".join(content), height + 72


def render(plan):
    count = plan["registered"]
    total = plan["photos"]
    title = "Partial reconstruction" if plan["status"] == "partial" else "Insufficient wall evidence"
    body = [
        label(24, 46, title, 30, 700),
        label(24, 82, f"{count} of {total} photos registered  ·  Relative scale", 21),
        label(24, 112, "Separate groups have independent positions and scales."),
    ]
    y = 131
    for i, model in enumerate(plan["models"], 1):
        if model["points"]:
            svg, height = panel(model, i)
            body.append(f'<g transform="translate(0 {y})">{svg}</g>')
            y += height
    if y == 131:
        body.append(label(24, y + 34, "More overlapping, upright views are needed.", 20, 650))
        y += 68
    else:
        body.extend([
            f'<circle cx="32" cy="{y+22}" r="4" fill="#386861"/>',
            label(46, y + 28, "Surface points"),
            f'<path transform="translate(207 {y+22})" d="M-9 -7 L12 0 L-9 7 L-5 0 Z" fill="#124aaa"/>',
            label(228, y + 28, "Camera"),
            f'<path d="M325 {y+22}h22" stroke="#a63b14" stroke-width="6"/>',
            label(360, y + 28, "Possible wall"),
        ])
        y += 54
    body.extend([
        label(24, y + 21, "Vertical surfaces may be furniture or artwork."),
        label(24, y + 48, "Room boundaries and dimensions remain unknown."),
    ])
    height = y + 76
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="100%" preserveAspectRatio="xMidYMin meet" '
            f'viewBox="0 0 600 {height}" font-family="sans-serif" fill="#16342e" stroke-linecap="round">'
            f'<title>{title}</title><rect width="100%" height="100%" fill="white"/>'
            + "".join(body) + "</svg>")
