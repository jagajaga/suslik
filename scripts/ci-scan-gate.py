#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Decide what a Trivy scan of one of our images means (.github/workflows/images.yml).

    ci-scan-gate.py REPORT.json BASE_LAYERS.json [--name N] [--base REF] [--summary FILE]

REPORT.json      `trivy image --format json` of the built image
BASE_LAYERS.json the layer ids of the image its last stage starts FROM
                 (`docker image inspect BASE --format '{{json .RootFS.Layers}}'`)

Every finding belongs to the layer that installed the package. A layer that is also in the
base image is upstream's: its findings are REPORTED, and the fix is to move the pin
(scripts/pins.py). Any other layer is ours — what the Dockerfile installs and copies:

    exit 1   a CRITICAL finding with a fixed version exists in one of our layers
    exit 0   otherwise

Stdlib only. Prints a summary; with --summary also appends it as Markdown.
"""
from __future__ import annotations

import argparse
import json
import sys

ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]


def findings(report: dict, base_layers: set[str]) -> list[dict]:
    out = []
    for result in report.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            layer = (v.get("Layer") or {}).get("DiffID", "")
            out.append({"id": v.get("VulnerabilityID", "?"), "pkg": v.get("PkgName", "?"),
                        "installed": v.get("InstalledVersion", ""), "fixed": v.get("FixedVersion", ""),
                        "severity": (v.get("Severity") or "UNKNOWN").upper(),
                        "target": result.get("Target", ""),
                        # no layer recorded: count it as ours rather than wave it through
                        "ours": layer not in base_layers})
    return out


def counts(items: list[dict]) -> dict[str, int]:
    return {sev: sum(1 for i in items if i["severity"] == sev) for sev in ORDER}


def blocking(items: list[dict]) -> list[dict]:
    return [i for i in items if i["ours"] and i["severity"] == "CRITICAL" and i["fixed"]]


def markdown(name: str, base: str, items: list[dict]) -> str:
    ours, theirs = [i for i in items if i["ours"]], [i for i in items if not i["ours"]]
    row = lambda label, group: f"| {label} | " + " | ".join(str(counts(group)[s]) for s in ORDER) + " |"  # noqa: E731
    lines = [f"#### Scan: {name}", "", "| Layers | " + " | ".join(s.title() for s in ORDER) + " |",
             "|---|" + "---|" * len(ORDER), row("ours", ours), row(f"base `{base.split('@')[0]}`", theirs), ""]
    stop = blocking(items)
    if stop:
        lines += ["**Fails the build** — critical, fixable, in a layer this repository adds:", ""]
        lines += [f"- {i['id']} {i['pkg']} {i['installed']} → {i['fixed']}" for i in stop] + [""]
    worst_base = [i for i in theirs if i["severity"] in ("CRITICAL", "HIGH")]
    if worst_base:
        seen, shown = set(), []
        for i in sorted(worst_base, key=lambda i: (ORDER.index(i["severity"]), i["pkg"], i["id"])):
            if (i["id"], i["pkg"]) not in seen:
                seen.add((i["id"], i["pkg"]))
                shown.append(f"- {i['severity'].lower()} {i['id']} {i['pkg']} {i['installed']}"
                             + (f" → {i['fixed']}" if i["fixed"] else " (no fix yet)"))
        lines += [f"Base image, critical and high ({len(shown)}; reported, not failing — move the pin to fix):", ""]
        lines += shown[:40] + ([f"- … and {len(shown) - 40} more in the report artifact"] if len(shown) > 40 else []) + [""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("report")
    ap.add_argument("base_layers")
    ap.add_argument("--name", default="image")
    ap.add_argument("--base", default="base")
    ap.add_argument("--summary")
    args = ap.parse_args(argv)
    with open(args.report, encoding="utf-8") as f:
        report = json.load(f)
    with open(args.base_layers, encoding="utf-8") as f:
        base_layers = set(json.load(f) or [])
    items = findings(report, base_layers)
    text = markdown(args.name, args.base, items)
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    stop = blocking(items)
    if stop:
        print(f"scan gate: {len(stop)} critical fixable finding(s) in our layers", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
