# SPDX-License-Identifier: AGPL-3.0-only
import addon


def test_every_email_it_was_given_is_forwarded(ctx):
    addon.run(ctx)
    assert ctx.forwards == [m["id"] for m in ctx.inputs["gmail"]]
    assert ctx.said == "Forwarded 2 emails from the airline."


def test_nothing_new_forwards_nothing(ctx):
    ctx.inputs["gmail"] = []
    addon.run(ctx)
    assert ctx.forwards == [] and ctx.said == "No new email from the airline."


def test_one_email(ctx):
    ctx.inputs["gmail"] = ctx.inputs["gmail"][:1]
    addon.run(ctx)
    assert len(ctx.forwards) == 1 and ctx.said == "Forwarded 1 email from the airline."
