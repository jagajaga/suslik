# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/territories.json, the name of each territory (ISO 3166-1 alpha-2) in each language there is a
render pack for, from CLDR through Babel (requirements-dev.in pins the version). An answer that has to say where one of
his days lies names the country in brackets after the date, "Fri 18 Dec (Germany)" (render.py), so no case or article
is needed and nothing is typed by hand. Only the generator needs Babel: the images read the JSON.

    python3 frontdesk/make_territories.py           write the file
    python3 frontdesk/make_territories.py --check   exit 1 when the file is not what this Babel makes

A new Babel (a new CLDR) changes names: moving the pin and writing the file again is a deliberate change.

REPORTED_UNDER names a territory as the country it belongs to: Svalbard and Jan Mayen are named as Norway, which
they belong to. --check applies it too.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import babel
import babel.core

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "territories.json")
REPORTED_UNDER = {"SJ": "NO"}           # Svalbard and Jan Mayen are named as Norway, which they belong to


def languages() -> list[str]:
    sys.path.insert(0, HERE)
    import render
    return render.languages()


def territories() -> dict:
    names = {}
    for lang in languages():
        got = babel.Locale.parse(lang).territories
        names[lang] = {c: n for c, n in sorted(got.items()) if len(c) == 2 and c.isascii() and c.isalpha() and c.isupper()}
        for c, under in REPORTED_UNDER.items():
            names[lang][c] = names[lang][under]
    return {"source": f"CLDR {babel.core.get_cldr_version()} through Babel {babel.__version__}", "names": names}


def text(d: dict) -> str:
    return json.dumps(d, ensure_ascii=False, indent=0, sort_keys=True) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    want = text(territories())
    if a.check:
        with open(OUT, encoding="utf-8") as f:
            if f.read() != want:
                print(f"{OUT} is not what Babel {babel.__version__} makes: run frontdesk/make_territories.py")
                return 1
        return 0
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(want)
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
