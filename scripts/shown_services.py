#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The services that are shown before they move: connectors/shown/<id>/service.json, each with exactly the fields of
Service. Such a file is no description (connectors/catalog): nothing is generated from it, and it has no job, switch,
sign-in or data. Only scripts/connector.py reads it, for a row that changes nothing. Code from before this step never
reads that folder. This reads files and nothing else. Stdlib only."""
import dataclasses
import json
import os
import re

FILE = "service.json"
READ_MAX = 16 * 1024
ID = re.compile(r"[a-z][a-z0-9-]{1,23}")


@dataclasses.dataclass(frozen=True)
class Icon:
    sf: str
    material: str


@dataclasses.dataclass(frozen=True)
class Service:
    """module: the one in MODULES that says whether it is on. connection: the one that switches it and signs it in."""
    id: str
    version: int
    title: str
    blurb: str
    icon: Icon
    order: int
    module: str
    connection: str


def _made(cls, d):
    """`d` as a `cls`: exactly its fields, each of its exact type, and no empty text."""
    if not isinstance(d, dict) or set(d) != {f.name for f in dataclasses.fields(cls)}:
        raise ValueError("it does not have exactly the fields of a " + cls.__name__)
    values = {}
    for f in dataclasses.fields(cls):
        value = _made(f.type, d[f.name]) if dataclasses.is_dataclass(f.type) else d[f.name]
        if type(value) is not f.type or value == "":
            raise ValueError(f"{f.name} is not a usable {f.type.__name__}")
        values[f.name] = value
    return cls(**values)


def _read(folder: str, name: str, taken, modules, connections) -> Service:
    with open(os.path.join(folder, name, FILE), "rb") as f:
        raw = f.read(READ_MAX + 1)
    if len(raw) > READ_MAX:
        raise ValueError("it is too long")
    s = _made(Service, json.loads(raw))
    if s.id != name or not ID.fullmatch(s.id) or s.version != 1:
        raise ValueError("its id is not its folder's name, or its version is not 1")
    if s.module not in modules or s.module not in connections.get(s.connection, ()):
        raise ValueError("its module is not one of its connection's")
    if s.id in taken or s.id in connections or (s.id in modules and s.id != s.module):
        raise ValueError("something else has its id")
    return s


def read(folder: str, taken, modules, connections) -> tuple[list[Service], list[str]]:
    """(the services in `folder`, a line for each that is left out). taken: the ids that descriptions have; modules:
    every module there is; connections: {id: its modules}. What is there already keeps its id."""
    found, problems = [], []
    for name in sorted(os.listdir(folder)):
        try:
            found.append(_read(folder, name, taken, modules, connections))
        except (OSError, ValueError, RecursionError) as e:
            problems.append(f"{name} is left out ({type(e).__name__})")
    return found, problems
