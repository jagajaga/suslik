#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One Google Drive folder for the owner's add-ons (docs/modules/connectors.md "Add-ons"): what the google-actions
service does for Suslik's trusted add-on side, and for nobody else (sidecar.py, like addonmail.py). Read-only. Stdlib only.

    POST /addon/files/list  {account, folder, match: [globs], list?: [globs], look?: [globs]}
                            every file in the folder and the folders in it whose path matches (all of them without
                            `match`): {files: [{id, path, name, mimeType, size, modified, stamp}]}. `stamp` changes when
                            the file's content does. A file whose path one of `list` matches is there too, with
                            `listed: true`: the add-on gets its name only, and its bytes are never asked for. A listed
                            photo or video one of `look` matches has `look: true` as well (scripts/addon_look.py).
    POST /addon/files/get   {account, folder, id}
                            that file's bytes, only when it is inside the folder. A Google Doc comes as text, a Sheet
                            (its first tab) as CSV.
    POST /addon/files/picture {account, folder, id}
                            a small picture of that photo or video (one moment of a video), Google's own, only when it
                            is inside the folder.
    POST /media             {account, id, size}
                            a photo or video of the Drive for a widget the assistant made (suslik/src/widget-media.js):
                            Google's own JPEG of it at `size` pixels, or with size 0 a video's bytes.

Drive must be allowed for the account (gactions.drive_token), as for the assistant."""
from __future__ import annotations

import fnmatch
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import gactions

ACCOUNT = re.compile(r"[a-z0-9_]{1,40}")
ID = re.compile(r"[A-Za-z0-9_-]{10,128}")
FILES_MAX = 20_000              # files one folder may list
FOLDERS_MAX = 5_000
DEPTH_MAX = 20
FOLDERS_A_QUERY = 40
KNOWN_SECONDS = 900             # how long a listing's folders are taken as still inside the folder
_known: dict[tuple[str, str], tuple[float, set[str]]] = {}     # (account, folder): when it was listed, the folders in it
FOLDER = "application/vnd.google-apps.folder"
GOOGLE = "application/vnd.google-apps."
# What a Google-made document is read as: (the export's type, the ending its path gets).
EXPORTS = {"application/vnd.google-apps.document": ("text/plain", ".txt"),
           "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv")}


class Download:
    """An answer that is a file: sidecar.py sends its bytes as they come."""

    def __init__(self, stream, size: int, mime: str = "application/octet-stream", original: str = ""):
        self.stream, self.size, self.mime, self.original = stream, size, mime, original


def _match(pattern: list[str], parts: list[str], inside: bool) -> bool:
    """Whether the path `parts` matches (`**` any folders, `*` and `?` within one name); with `inside`, whether
    something below the folder `parts` still could."""
    if not parts:
        return inside or all(p == "**" for p in pattern)
    if not pattern:
        return False
    if pattern[0] == "**":
        return any(_match(pattern[1:], parts[i:], inside) for i in range(len(parts) + 1)) or \
            (inside or len(pattern) == 1)
    return fnmatch.fnmatchcase(parts[0], pattern[0]) and _match(pattern[1:], parts[1:], inside)


def matches(path: str, match: list[str], inside: bool = False) -> bool:
    return not match or any(_match(m.split("/"), path.split("/"), inside) for m in match)


def _fields(payload, allowed: tuple[str, ...]) -> dict:
    if not isinstance(payload, dict) or set(payload) - set(allowed):
        gactions.fail("fields are " + ", ".join(allowed))
    if not isinstance(payload.get("account"), str) or not ACCOUNT.fullmatch(payload["account"]):
        gactions.fail("account must be a label such as 'personal'")
    for key in ("folder", "id"):
        if key in allowed and (not isinstance(payload.get(key), str) or not ID.fullmatch(payload[key])):
            gactions.fail(f"{key} must be a Google Drive id")
    return payload


def _meta(fid: str, tok: str, get) -> dict:
    return get(f"{gactions.DRIVE_API}/files/{fid}?fields=id,mimeType,size,parents,trashed&supportsAllDrives=true", tok)


def list_files(payload, *, get=None, token=None) -> dict:
    p = _fields(payload, ("account", "folder", "match", "list", "look"))
    match, only, look = p.get("match") or [], p.get("list") or [], p.get("look") or []
    for globs in (match, only, look):
        if not isinstance(globs, list) or len(globs) > 20 or not all(isinstance(m, str) and 0 < len(m) <= 200 for m in globs):
            gactions.fail("match, list and look are lists of up to 20 paths such as **/*.json")
    wanted = [*match, *only] if match else []       # without match, every file there
    get = get or gactions.api_get
    tok = (token or gactions.drive_token)(p["account"])
    top = _meta(p["folder"], tok, get)
    if top.get("mimeType") != FOLDER or top.get("trashed"):
        gactions.fail("that is not a folder of this Google Drive")
    if get(f"{gactions.DRIVE_API}/files/root?fields=id", tok).get("id") == top.get("id"):
        gactions.fail("that is the whole Drive: an add-on reads one folder of it")
    files, level, seen = [], {p["folder"]: ""}, {p["folder"]}
    for _ in range(DEPTH_MAX):
        below: dict[str, str] = {}
        ids = list(level)
        for i in range(0, len(ids), FOLDERS_A_QUERY):
            some = ids[i:i + FOLDERS_A_QUERY]
            page = ""
            while True:
                q = {"q": "trashed = false and (" + " or ".join(f"'{x}' in parents" for x in some) + ")",
                     "pageSize": "1000", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
                     "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,md5Checksum,parents)",
                     **({"pageToken": page} if page else {})}
                got = get(f"{gactions.DRIVE_API}/files?{urllib.parse.urlencode(q)}", tok)
                for f in got.get("files") or []:
                    parent = next((x for x in f.get("parents") or [] if x in level), None)
                    fid, mime = str(f.get("id") or ""), str(f.get("mimeType") or "")
                    if parent is None or not ID.fullmatch(fid):
                        continue
                    name = re.sub(r"[\x00-\x1f/\\]", "_", str(f.get("name") or "")) or fid
                    path = level[parent] + name
                    if mime == FOLDER:
                        if fid not in seen and matches(path, wanted, inside=True):
                            seen.add(fid)
                            below[fid] = path + "/"
                        continue
                    if mime in EXPORTS:
                        path += EXPORTS[mime][1]
                    elif mime.startswith(GOOGLE):
                        continue                    # a shortcut, a form, a map: no bytes to hand over
                    listed = bool(only) and matches(path, only)
                    if listed or matches(path, match):
                        files.append({"id": fid, "path": path, "name": path.rsplit("/", 1)[-1], "mimeType": mime,
                                      "size": int(f.get("size") or 0), "modified": str(f.get("modifiedTime") or ""),
                                      "stamp": str(f.get("md5Checksum") or f.get("modifiedTime") or ""),
                                      **({"listed": True} if listed else {}),
                                      **({"look": True} if listed and look and seen_by_eye(mime) and matches(path, look)
                                         else {})})
                if len(files) > FILES_MAX or len(seen) > FOLDERS_MAX:
                    gactions.fail("this folder has too many files for an add-on: name fewer of them (match)")
                page = got.get("nextPageToken") or ""
                if not page:
                    break
        if not below:
            break
        level = below
    _known[(p["account"], p["folder"])] = (time.monotonic(), seen)
    return {"files": files}


def _inside(meta: dict, account: str, folder: str, tok: str, get) -> bool:
    """Whether the file is in `folder`, at any depth: in a folder its last listing found there, else up its parents, one
    at a time."""
    at = list(meta.get("parents") or [])
    when, folders = _known.get((account, folder), (0.0, set()))
    if folders & set(at) and time.monotonic() - when < KNOWN_SECONDS:
        return True
    for _ in range(DEPTH_MAX):
        if folder in at:
            return True
        if not at or not ID.fullmatch(at[0]):
            return False
        at = list(_meta(at[0], tok, get).get("parents") or [])
    return False


def _open(url: str, tok: str):
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"}), timeout=120)
    except urllib.error.HTTPError as e:
        e.close()
        gactions.fail(f"Google Drive answered HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        gactions.fail(f"Google Drive could not be reached ({e.__class__.__name__})")
    raise AssertionError  # unreachable


def get_file(payload, *, get=None, token=None, open_url=None) -> Download:
    import io
    p = _fields(payload, ("account", "folder", "id"))
    get = get or gactions.api_get
    open_url = open_url or _open
    tok = (token or gactions.drive_token)(p["account"])
    meta = _meta(p["id"], tok, get)
    if meta.get("trashed") or not _inside(meta, p["account"], p["folder"], tok, get):
        gactions.fail("refused: that file is not in the folder the add-on reads")
    mime = str(meta.get("mimeType") or "")
    if mime in EXPORTS:
        url = f"{gactions.DRIVE_API}/files/{p['id']}/export?mimeType={urllib.parse.quote(EXPORTS[mime][0], safe='')}"
        with open_url(url, tok) as r:               # Google exports at most 10 MB
            data = r.read()
        return Download(io.BytesIO(data), len(data))
    if mime.startswith(GOOGLE):
        gactions.fail("refused: this Google file has no content to read")
    return Download(open_url(f"{gactions.DRIVE_API}/files/{p['id']}?alt=media&supportsAllDrives=true", tok),
                    int(meta.get("size") or 0))


THUMB_MAX = 12 * 1024 * 1024
THUMB_PX = 2048
LOOK_PX = 1024                  # words in a photo can be read at this size; a larger picture costs more


def seen_by_eye(mime: str) -> bool:
    return mime.split("/")[0] in ("image", "video")


def _shown(fid: str, tok: str, get) -> tuple[dict, str, int]:
    """(what Drive says of that photo or video, its type, its size)."""
    meta = get(f"{gactions.DRIVE_API}/files/{fid}?fields=id,mimeType,size,trashed,parents,thumbnailLink&supportsAllDrives=true", tok)
    mime = str(meta.get("mimeType") or "")
    if meta.get("trashed") or not seen_by_eye(mime):
        gactions.fail("refused: that file is not a photo or a video")
    return meta, mime, int(meta.get("size") or 0)


def _picture(meta: dict, px: int, tok: str, open_url, original: str = "") -> Download:
    """Google's own picture of it, `px` pixels at its longer side."""
    import io
    link = str(meta.get("thumbnailLink") or "")
    at = urllib.parse.urlsplit(link)
    if at.scheme != "https" or not (at.hostname or "").endswith(".googleusercontent.com"):
        gactions.fail("Google Drive has no picture of that file yet")
    with open_url(f"{link.rsplit('=', 1)[0]}=s{px}", tok) as r:
        data = r.read(THUMB_MAX + 1)
    # a transparent picture comes as PNG: the apps take that too
    mime = next((m for head, m in ((b"\xff\xd8", "image/jpeg"), (b"\x89PNG", "image/png")) if data.startswith(head)), None)
    if len(data) > THUMB_MAX or not mime:
        gactions.fail("Google Drive gave no usable picture of that file")
    return Download(io.BytesIO(data), len(data), mime, original)


def get_picture(payload, *, get=None, token=None, open_url=None) -> Download:
    p = _fields(payload, ("account", "folder", "id"))
    get = get or gactions.api_get
    tok = (token or gactions.drive_token)(p["account"])
    meta, _, _ = _shown(p["id"], tok, get)
    if not _inside(meta, p["account"], p["folder"], tok, get):
        gactions.fail("refused: that file is not in the folder the add-on reads")
    return _picture(meta, LOOK_PX, tok, open_url or _open)


def get_media(payload, *, get=None, token=None, open_url=None) -> Download:
    """One photo or video as a phone shows it at once. `original` tells what the file itself is: "<type> <bytes>"."""
    p = _fields(payload, ("account", "id", "size"))
    size = p.get("size")
    if type(size) is not int or not 0 <= size <= THUMB_PX:
        gactions.fail(f"size is 0 to {THUMB_PX}")
    get = get or gactions.api_get
    open_url = open_url or _open
    tok = (token or gactions.drive_token)(p["account"])
    meta, mime, total = _shown(p["id"], tok, get)
    if not size:
        if not mime.startswith("video/"):
            gactions.fail("refused: a photo is given as a picture of some size")
        return Download(open_url(f"{gactions.DRIVE_API}/files/{p['id']}?alt=media&supportsAllDrives=true", tok), total, mime)
    return _picture(meta, size, tok, open_url, f"{mime} {total}")


OPERATIONS = {"/addon/files/list": list_files, "/addon/files/get": get_file, "/addon/files/picture": get_picture,
              "/media": get_media}
