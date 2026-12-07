# SPDX-License-Identifier: AGPL-3.0-only
import addon


def test_only_the_banks_notes_are_copied(ctx):
    addon.run(ctx)
    assert sorted(ctx.written) == ["personal/Example Bank/Example Bank (2026).md",
                                   "personal/Threads/2026/Your statement is ready.md"]


def test_a_copy_is_the_note_as_it_is(ctx):
    addon.run(ctx)
    path = "personal/Example Bank/Example Bank (2026).md"
    assert ctx.written[path] == ctx.inputs["vault"][path]


def test_an_exact_address_matches_only_itself(ctx):
    ctx.params["from"] = "alerts@examplebank.test"
    addon.run(ctx)
    assert sorted(ctx.written) == ["personal/Threads/2026/Your statement is ready.md"]


def test_it_says_what_it_did(ctx):
    addon.run(ctx)
    assert ctx.said == "Kept 2 email notes from your bank in Bank."
