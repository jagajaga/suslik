# SPDX-License-Identifier: AGPL-3.0-only
"""The signed connector changes (connector.approve, connector.on, connector.delete, addon.rollback) and the backup key's two
(backup.key.export, backup.key.confirm), host side of the web panel.

The host checks the phone's signature and the op's arguments (appops.py), writes down the decision, and answers ok
with an instruction naming the op and its identifying arguments. It does not call the connector service: the Suslik
gateway is the one on that network, and it carries out the instruction only when this answer is ok and the instruction
is exactly what the owner signed. A pasted token never reaches this host: it travels beside the signed request and
the request holds only its sha256 (`secretHash`); the gateway keeps the token in memory. The backup key's two take no
arguments: the key, and the groups the owner types back to confirm it, never reach this host, not even as a hash.
"""
from __future__ import annotations

import hashlib
import re

PROPOSAL_RE = re.compile(r"^p[a-f0-9]{16}$")
CONNECTOR_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
DIGEST_RE = re.compile(r"^[a-f0-9]{64}$")
# The host's redactor hides anything that looks like a secret (a 64-hex digest does), so the instruction names the digest by
# its first 12 characters: enough for the gateway to tell the signed change from another.
HEAD = 12
KEY_OPS = {"backup.key.export", "backup.key.confirm"}
# Where backups go (scripts/backup_dest.py; suslik/src/connect.js destInstruction): the endpoint, the bucket and the
# access key id are signed, the secret key never reaches this host (its sha256 is in the request). The instruction names
# them by one 12-hex head (an access key id would be redacted).
DEST_OP = "backup.destination"
DEST_HOST_RE = re.compile(r"^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
DEST_BUCKET_RE = re.compile(r"^$|^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
DEST_ACCESS_RE = re.compile(r"^[A-Za-z0-9_.:/+=-]{4,256}$")


def dest_head(endpoint: str, bucket: str, access_key: str, secret_hash: str) -> str:
    return hashlib.sha256("\n".join((endpoint, bucket, access_key, secret_hash)).encode()).hexdigest()[:HEAD]


def dest_instruction(a: dict) -> dict:
    if sorted(a) != ["accessKey", "bucket", "endpoint", "secretHash"]:
        raise Refused("The change names the endpoint, the bucket, the access key and the secret key's hash, and the "
                      "secret key goes beside it")
    endpoint, bucket, access = (a[k] if isinstance(a[k], str) else None for k in ("endpoint", "bucket", "accessKey"))
    if endpoint is None or not DEST_HOST_RE.match(endpoint):
        raise Refused("The address is a host name such as fsn1.your-objectstorage.com.", "bad_endpoint")
    if bucket is None or not DEST_BUCKET_RE.match(bucket) or ".." in bucket:
        raise Refused("A bucket name has 3 to 63 lower-case letters, digits, dots and dashes.", "bad_bucket")
    if access is None or not DEST_ACCESS_RE.match(access) or not DIGEST_RE.match(str(a["secretHash"])):
        raise Refused("The access key and the secret key have only letters, digits and _ . : / + = -", "bad_keys")
    return {"op": DEST_OP, "destHead": dest_head(endpoint, bucket, access, a["secretHash"])}


class Refused(ValueError):
    """A sentence for the owner, with a code the apps act on."""

    def __init__(self, message: str, code: str = "bad_request"):
        super().__init__(message)
        self.code = code


def instruction(op: str, a: dict) -> dict:
    """Check one signed connector change; the instruction the gateway carries out: {op, id, digestHead}, {op, id, data}
    or (the backup key's) {op}."""
    if op in KEY_OPS:
        if a:
            raise Refused("The backup key's changes have no arguments")
        return {"op": op}
    if op == DEST_OP:
        return dest_instruction(a)
    ident, digest = str(a.get("id") or ""), str(a.get("digest") or "")
    if op == "connector.approve":
        if not PROPOSAL_RE.match(ident) or not DIGEST_RE.match(digest):
            raise Refused("No such proposal")
        # the token itself never comes here: it travels beside the signed request, and the request holds its sha256
        if "secret" in a or (a.get("secretHash") is not None and not DIGEST_RE.fullmatch(str(a["secretHash"]))):
            raise Refused("The token goes beside the signed request, as its hash")
        return {"op": op, "id": ident, "digestHead": digest[:HEAD]}
    if not CONNECTOR_RE.match(ident):
        raise Refused("No such connector", "unknown")
    if op == "connector.on":
        if not DIGEST_RE.match(digest):
            raise Refused("digest is the installed definition's")
        return {"op": op, "id": ident, "digestHead": digest[:HEAD]}
    if op == "addon.rollback":
        if not DIGEST_RE.match(digest):
            raise Refused("digest is the earlier version's")
        return {"op": op, "id": ident, "digestHead": digest[:HEAD]}
    if a.get("data") not in ("keep", "forget"):
        raise Refused("data is keep or forget")
    return {"op": op, "id": ident, "data": a["data"]}
