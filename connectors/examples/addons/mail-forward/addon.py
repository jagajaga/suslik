# SPDX-License-Identifier: AGPL-3.0-only
"""Airline mail forward: every email Suslik read for it (the new mail from the airline's addresses, as the gmail input
names them) forwarded to the address the description names. Suslik forwards each email once, whole with its
attachments, and keeps the cap a day; this code only says which of the emails it was given to forward: all of them."""


def run(ctx):
    emails = ctx.inputs.get("gmail", [])
    for email in emails:
        ctx.forward(email)
    n = len(emails)
    ctx.did(f"Forwarded {n} email{'' if n == 1 else 's'} from the airline." if n else "No new email from the airline.",
            emails=n)
