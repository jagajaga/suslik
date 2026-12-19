# Language support: English and Russian

The importers, the people registry and the assistant's tools recognise names, promises, group
chats and dates in whatever language the owner writes, with no word lists of any language in the
code: no stop words, endings, diminutives, kinship words or month lists
([NO_VOCABULARIES.md](NO_VOCABULARIES.md), kept so by the vocabulary guard in CI). What
they read with is the owner's own data, the embedder, the language model, Unicode transliteration
(anyascii) and CLDR locale data for the languages in `OWNER_LANGUAGES`. What depends on one person
(folder names, their own name forms) is in `config/instance.env` and `config/rules/*.json`
([PACKAGING.md §1](PACKAGING.md#1-three-kinds-of-configuration-three-places)).

Cyrillic text is still in some files: examples in prompts and docstrings, and interface text.
`tests/test_language_pack.py` keeps this page honest: every file outside the test folders (`tests/`, `suslik/test/`,
`suslik/meetings/server/tests/`) that contains Cyrillic text must be listed below, and every file listed must still contain some.

## Examples in two languages

These files contain Russian only as *examples* — in docstrings, in the tool descriptions and
prompts the model reads, and in skill instructions — so that the model handles a
Russian-speaking owner as well as an English-speaking one. Every person in them is invented,
as in the tests.

`graph-tools/server.py`, `graph-tools/engine.py`, `graph-tools/people_link.py`, `graph-tools/ask.py`,
`graph-tools/lexicon.py`, `graph-tools/evidence.py`, `graph-tools/graphs_api.py`, `graph-ui/app.py`,
`graph-ui/nickname_detect.py` (graph-tools and graph-ui read questions and chats with no word lists),
`graph-tools/CONTEXT_ENGINE.md`, `graph-ui/index.html`, `gmail-importer/gmail_backup.py`,
`graphiti-feeder/entity_merge.py`, `graphiti-feeder/feeder.py`, `graphiti-feeder/gmail_feeder.py`,
`graphiti-feeder/notes_feeder.py`,
`openclaw/skills/advise/SKILL.md`, `openclaw/skills/google-actions/SKILL.md`,
`openclaw/skills/meeting-discuss/SKILL.md`, `openclaw/skills/meeting-voices/SKILL.md`,
`openclaw/skills/people-registry/SKILL.md`,
`openclaw/skills/people-registry/people_names.py`, `openclaw/skills/people-registry/people_seed.py`,
`openclaw/skills/people-registry/people_spelling.py`, `openclaw/skills/telegram-chats/tgchats.py`,
`openclaw/skills/proactive/SKILL.md`,
`openclaw/skills/promises/SKILL.md`, `scripts/whatsapp-render.py`, `scripts/build-roster.py`,
`scripts/resolve-aliases.py`, `scripts/infer-aliases.py`, `scripts/infer-fullnames.py` (the model's
prompts), `scripts/resolve-entities.py`, `scripts/installer.py` (a sample name in the question),
`scripts/import-export.py`
(the shape of WhatsApp's file-name template, shown in a docstring).

Likewise: `docs/NO_VOCABULARIES.md` (a name in two scripts), `config/graph_backend.py` (case folding of a Cyrillic name in Memgraph),
`docs/SELF_ADMIN.md`, `graphiti/memgraph/test_build.py`, `openclaw/skills/payments/SKILL.md`,
`openclaw/skills/self-admin/SKILL.md`, `openclaw/skills/slack/SKILL.md`,
`openclaw/skills/telegram-chats/SKILL.md`, `openclaw/skills/tennis-cut/SKILL.md`,
`secrets-panel/app.py` (the owner's words in chat that a skill or a page quotes),
`selfadmin/payments.py` (the sentences it suggests the owner say, e.g. "поставь лимит 200 за платёж";
what he says is read by the host's model, not matched), `selfadmin/selfupdate.py` (the owner's
"обновись" in the update tool's description), `proactive/promises_sync.py` (examples in the
prompts that decide which of his messages are promises).

`selfadmin/domains.py` and `docs/modules/logins.md` contain Cyrillic letters only as look-alike
addresses ("rес.us" with Cyrillic е and с) that logins must refuse: not language at all.

`graph-tools/graph_view.py` contains Cyrillic only in the pattern that takes the "Встреча:" prefix off a
recorded meeting's name (data from the meetings service); its labels are English.

## Russian-only interface text

Not a language pack, and not localised yet. They work, but an English-speaking user sees
Russian:

| File | What |
|---|---|
| `telegram-backup/restore-app/app.py` | the web form a friend uses to restore their side of an old chat is written in Russian |
| `openclaw/skills/flight-search/scripts/google_flights.py`, `openclaw/skills/flight-search/scripts/aviasales.py`, and the sample output in `openclaw/skills/flight-search/SKILL.md` | durations and stops are printed with Russian unit letters ("ч", "м", "ст") |

## The asker page (stack/public/asker/)

The static page an invited asker opens to ask the owner's Suslik is written in English and Russian, picked by
the asker's browser language: `stack/public/asker/words.js` holds both sets of its interface words, and
`stack/public/asker/sw.js` the two languages of its one notification ("Для вас что-то есть…"). One line stands
in both languages in the page itself, `stack/public/asker/index.html`: "If nothing happens, reload this
page.", shown while the scripts have not started and no language is picked yet. They are a language pack in
three files, not examples: the page is pinned by integrity hashes and loads nothing else, so its words ship
inside it. All are generated from `frontdesk/core_words.json`, the circles' shared words in both languages,
which is the same language pack at its source.

## The Suslik server (suslik/)

The gateway of the Suslik apps and its meetings service show English interface text only: the apps ship no
other UI language. What Cyrillic remains is the owner's language, not the interface's:

| Kind | Files |
|---|---|
| **Answering in the owner's language**: the live assistant's quick-action words for a Russian session ("Решения:") and its "nothing said yet" in the question's language; read-aloud's language detection, its two-language voice preview and its "code block skipped" in the answer's language | `suslik/src/live.js`, `suslik/src/tts.js` |
| **Examples** in prompts, docstrings, sample settings and API documentation; every person in them is invented | `suslik/src/naming.js`, `suslik/src/circle-names.js`, `suslik/src/find-text.js`, `suslik/src/find.js`, `suslik/src/bridge.js`, `suslik/scripts/naming-probe.mjs`, `suslik/scripts/avatar-sheet.mjs`, `suslik/meetings/server/app/match.py`, `suslik/meetings/server/app/suggest.py`, `suslik/meetings/server/app/voice_eval.py`, `suslik/meetings/server/app/lines.py`, `suslik/meetings/server/app/people.py`, `suslik/meetings/server/app/vault.py`, `suslik/meetings/server/app/config.py`, `suslik/deploy/meetings.env.example`, `suslik/meetings/README.md`, `suslik/docs/API.md`, `suslik/docs/MENTIONS.md` |

Its tests (`suslik/test/`, `suslik/meetings/server/tests/`) are treated like `tests/` below.

## The front desk's answer templates

`frontdesk/lang/ru.json` is a language pack: the Russian templates the circles front desk renders an answer from
(dates, day states, trips, the polite no), beside the English pack. A body goes out in the asker's language
when there is a pack for it, with a preview in the owner's.
`frontdesk/territories.json` is locale data: CLDR's country names in each pack's language, generated by
make_territories.py from Babel, for the bracket that says where one of his days lies, and (`address`) each
country's name in its own official languages and its alpha-3 code, by which the day signer tells a country at the
end of an event's place from its town.

`frontdesk/core_words.json` (the circles' shared words: the owner apps' circles screens and the asker page's, which
are generated from it) and `frontdesk/vectors/words.json` (the few words the apps keep themselves) are language packs
too, each holding English and Russian. So is `frontdesk/circle_parts.json`, the circles registry, whose `words` name
its circles, kinds of data and levels in both (the apps take them from its generated vectors, where the same words
are written as escapes). `frontdesk/vectors/dates.json` is examples: dates as the apps write them in both.

## Tests

Files under `tests/` use an invented Russian- and English-speaking cast (the owner is "Alex
Example"; `tests/fixtures/`), chosen so that each property is exercised: transliteration
pairs, diminutive families, oblique cases, a surname that is also a place. They are not listed
here.

## Adding a language

Set `OWNER_LANGUAGES` (ISO 639-1 codes) in `config/instance.env`: it says whose CLDR month names
dates are read with. Nothing else: names, filler words, case forms and intent come from the data
and the models, in any language.
