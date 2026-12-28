# SPDX-License-Identifier: AGPL-3.0-only
import addon


def clean(ctx):
    (ctx.state / "likes.json").unlink(missing_ok=True)


def test_one_note_a_day_and_no_like_twice(ctx):
    clean(ctx)
    addon.run(ctx)
    assert sorted(ctx.written) == ["2026/2026-12-01.md", "2026/2026-12-02.md"]
    assert ctx.written["2026/2026-12-01.md"].count("- [") == 2
    assert ctx.said == "Saved 3 liked posts from 2 days."


def test_the_same_export_again_adds_nothing(ctx):
    clean(ctx)
    addon.run(ctx)
    ctx.written.clear()
    addon.run(ctx)
    clean(ctx)
    assert ctx.written == {} and ctx.said == "No new liked posts."
