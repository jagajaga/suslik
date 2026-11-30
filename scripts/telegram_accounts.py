#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's Telegram accounts the backup takes (docs/modules/telegram.md, "Several accounts").

`main` is the default account: its data home is TELEGRAM_BACKUP_DIR itself, its notes Telegram/, and it is
always first. TELEGRAM_ACCOUNTS lists more by label (`work,family`); each has its data home in
TELEGRAM_BACKUP_DIR/accounts/<label>/ and its notes in Telegram/_<label>/. A label is lowercase letters,
digits and `-`, at most 32 characters, so it is a safe folder name and never a chat folder (those never
start with `_`).

  telegram_accounts.py        prints every account, `main` first, one per line; a label that is not
                              valid is named on stderr, left out, and the exit code is 1
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402

MAIN = "main"
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def parse(items: list[str]) -> tuple[list[str], list[str]]:
    """(the accounts, `main` first and each once; the items that are not labels)."""
    out, bad = [MAIN], []
    for item in items:
        if not LABEL.fullmatch(item):
            bad.append(item)
        elif item not in out:
            out.append(item)
    return out, bad


def accounts() -> tuple[list[str], list[str]]:
    return parse(settings.get_list("TELEGRAM_ACCOUNTS"))


def home(base: str, label: str) -> str:
    """The data home of an account, given TELEGRAM_BACKUP_DIR."""
    return base if label == MAIN else os.path.join(base, "accounts", label)


def notes_dir(label: str) -> str:
    """The account's folder in the vault, relative to it."""
    return "Telegram" if label == MAIN else f"Telegram/_{label}"


def main() -> int:
    labels, bad = accounts()
    for b in bad:
        print(f"TELEGRAM_ACCOUNTS: {b!r} is not a label (lowercase letters, digits and -, at most 32); left out",
              file=sys.stderr)
    print("\n".join(labels))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
