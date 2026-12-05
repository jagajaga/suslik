# SPDX-License-Identifier: AGPL-3.0-only
"""Run inside a fresh install's graph-tools container (scripts/e2e-install-test.sh): the shipped image's raw index
and `ask` answer the public memory eval (tests/memory_eval, an invented person's records) on a throwaway vault.
Prints the score; exits 1 below the floor. Copied in with tests/memory_eval/ next to it."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ask  # noqa: E402
import rawindex  # noqa: E402
from memory_eval import questions, vault  # noqa: E402

FLOOR = 0.90
root = vault.write(Path(tempfile.mkdtemp()))
ix = rawindex.RawIndex(root, Path(tempfile.mkdtemp()) / "raw.sqlite", ("Telegram/Assistant/",))
ix.update()
ask.SKIP_DIRS = ("Telegram/Assistant/",)
a = ask.Asker(str(root), lexicon=ask.Lexicon(), raw=ix)
hits = 0
for q, terms, answer in questions.Q:
    pack = a.ask(q, terms=terms)
    part = next((s for s in pack.split("\n## ") if s.startswith("Passages from his own records")), "")
    hits += answer.casefold() in part.casefold()
print(f"memory eval: {hits}/{len(questions.Q)}")
sys.exit(0 if hits / len(questions.Q) >= FLOOR else 1)
