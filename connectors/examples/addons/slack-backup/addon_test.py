# SPDX-License-Identifier: AGPL-3.0-only
import addon


def test_one_note_per_channel_per_day(ctx):
    addon.run(ctx)
    assert sorted(ctx.written) == ["Demo Team/alex-example/2026-12-05.md", "Demo Team/general/2026-12-05.md",
                                   "Demo Team/general/2026-12-06.md"]


def test_messages_are_message_blocks_oldest_first(ctx):
    addon.run(ctx)
    text = ctx.written["Demo Team/general/2026-12-06.md"]
    assert text.index("**2026-12-06 09:15 · Bella Fictional**") < text.index("**2026-12-06 10:02 · Alex Example**")


def test_a_line_shaped_like_a_header_is_escaped(ctx):
    addon.run(ctx)
    assert "\\**2026-01-01 09:00 · Somebody**" in ctx.written["Demo Team/general/2026-12-05.md"]


def test_it_says_what_it_did(ctx):
    addon.run(ctx)
    assert ctx.said == "Saved 5 Slack messages from 2 channels."


def test_nothing_new_writes_nothing(ctx):
    ctx.inputs["slack"] = []
    addon.run(ctx)
    assert ctx.written == {} and ctx.said == "Saved 0 Slack messages from 0 channels."
