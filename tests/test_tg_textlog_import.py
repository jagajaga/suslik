# SPDX-License-Identifier: AGPL-3.0-only
"""telegram-backup/bin/tg-textlog-import.py: the inline markers of a text-log export are read by
what they carry, not by their label words, so an export in any language converts the same."""
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tl():
    os.environ.setdefault("MYBOT_CONFIG_DIR", str(ROOT / "config"))
    spec = importlib.util.spec_from_file_location("tg_textlog_import", ROOT / "telegram-backup/bin/tg-textlog-import.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CASES = [
    ("<{a}: telegram-cloud-photo-size-1-2-y>", "🖼 photo"),
    ("<{a}: telegram-cloud-document-1-23 song.mp3>", "🎵 song.mp3"),
    ("<{a}: telegram-cloud-document-1-23 sticker.webp>", "🔖 sticker"),
    ("<{a}: telegram-cloud-document-1-23>", "📎 attachment"),
    ("<{a}: something else>", "📎 attachment"),
    ("see <{l}: https://example.com/a?b=1>", "see https://example.com/a?b=1"),
    ("<{e}: Type.phoneCall duration=3>", "📞 Call"),
    ("<{e}: Type.chatEditTitle>", "• chatEditTitle"),
    ("<{e}: weird>", "• event"),
    ("plain <b> text, <note: hi>", "plain <b> text, <note: hi>"),      # an unknown label is left alone
]


@pytest.mark.parametrize("labels", [("прикреплено", "ссылка", "событие"), ("attached", "link", "event")])
def test_markers_convert_the_same_in_any_language(tl, labels):
    a, l, e = labels
    texts = [t.format(a=a, l=l, e=e) for t, _ in CASES]
    roles = tl.learn_roles(texts)
    assert roles == {a: "attach", l: "link", e: "event"}
    assert [tl.convert_markers(t, roles) for t in texts] == [want for _, want in CASES]


def test_a_label_with_mixed_payloads_is_not_guessed(tl):
    roles = tl.learn_roles(["<x: telegram-cloud-photo-1>", "<x: Type.phoneCall>"])
    assert "x" not in roles
    assert tl.convert_markers("<x: Type.phoneCall>", roles) == "<x: Type.phoneCall>"
