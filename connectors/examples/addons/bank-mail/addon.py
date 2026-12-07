# SPDX-License-Identifier: AGPL-3.0-only
"""Bank mail: every Gmail note from the bank's address (params.from: an address, or @domain for all of its
addresses) copied into Add-ons/Bank/, under the same name as in Gmail/. A note already copied and unchanged is
written again with the same bytes, which changes nothing."""
import re

FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def sender(text):
    m = FRONT.match(text)
    if not m:
        return ""
    for line in m.group(1).splitlines():
        if line.startswith("email:"):
            return line[6:].strip().strip("'\"").lower()
    return ""


def from_bank(address, want):
    want = want.lower()
    return address.endswith(want) if want.startswith("@") else address == want


def run(ctx):
    want = str(ctx.params.get("from", "")).strip()
    if not want:
        ctx.fail("No bank address is set (params.from).")
    notes = ctx.inputs.get("vault", {})
    found = 0
    for path, text in sorted(notes.items()):
        if from_bank(sender(text), want):
            ctx.write(path, text)
            found += 1
    ctx.did(f"Kept {found} email note{'' if found == 1 else 's'} from your bank in Bank.", notes=found)
