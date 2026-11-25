# No vocabularies

The code holds no hand-written vocabularies, in any language: no word lists, stopword sets,
keyword-to-intent maps, diminutive or kinship dictionaries, junk-name or service-name patterns,
domain lists, role-name lists, ending tables, transliteration tables or month lists. A vocabulary is
any hand-written collection of natural-language words or word-fragments used to match, filter,
classify or normalise text, whether it is a set, a list, a dict, a split string or a regular
expression's alternation.

This is the owner's rule, without exception. A list of words is one person's guess at one language,
written once and never updated. It hides the decision it makes, and it misfires in ways nobody sees.
One example: a "bot" pattern over chat summaries flagged a close friend as a bot.

`scripts/check_vocabularies.py` keeps it so. It runs in `make lint`, in the required "CI verdict"
check, and fails on any new vocabulary.

## What replaces one

Use what the system already knows.

| Instead of | Use | Where it is done |
|---|---|---|
| stopwords, filler words | the statistics of the owner's own notes: a word in a large share of them, written in lower case mid-sentence, is filler in any language; a name is capitalised | `graph-tools/lexicon.py` (`CorpusStats`), `graph-ui/nickname_detect.py` (`corpus_common_words`) |
| case endings, stems | the words that occur in the same data: siblings that differ only in their last letters (`lexicon.inflected`, `CorpusStats.stem`), the registry's own aliases for a name in another case | `graph-tools/ask.py` (`name_variants`) |
| diminutive and kinship tables, intent maps | the people registry's aliases; the embedder (voyage-4-nano, multilingual: Париж and Paris at 0.97) against the graph's own entity names and facts, which Memgraph has indexed | `graph-tools/ask.py` (`near_forms`, `person_facts`, `facts_near`) |
| words that say "flight", "hotel", "trip" | the embeddings of the calendar's own titles | `graph-tools/lexicon.py` (`CalendarIndex`) |
| month names | CLDR locale data (babel, `Intl`, the platform's locale) for `OWNER_LANGUAGES` | `graph-tools/lexicon.py` (`Months`) |
| transliteration tables | Unicode transliteration from a maintained library: `anyascii`, ICU | everywhere a name is compared across scripts |
| keyboard-layout tables (QWERTY ⇄ ЙЦУКЕН key positions) | the operating system's keyboard data: XKB (xkeyboard-config via `xkbcli`, keysymdef.h) for the install's `SUSLIK_KEYBOARD_LAYOUTS` on the server; the apps ask their OS (`UCKeyTranslate` on the Mac) | `suslik/src/keyboard.js` |
| category definitions embedded as prototypes | the LLM, given only the category names | `scripts/salience.py` (`classify_facts`) |
| bot, service, channel and newsletter names | what the data says: the export's chat type, bot commands in the owner's messages, one-way traffic, mail headers (`List-Unsubscribe`, `Precedence`, `Auto-Submitted`), Gmail's own categories | `graph-tools/graphs_api.py` (`chat_junk_reason`), the importers |
| webmail and role-address lists | how the addresses behave: an organisation's people share mail threads, a role's local part recurs at many domains | `graph-tools/graphs_api.py` (`MailThreads`), `graph-ui/app.py` (`_role_localparts`) |
| media type names | the export's structured fields; the lines a chat repeats | importers, `graph-ui/nickname_detect.py` |
| a decision that needs understanding (is this a promise, is this a nickname) | the LLM the component already calls, batched and cached, failing safe | the feeders, graph-ui, proactive |

Libraries are allowed for exactly two things: Unicode transliteration and locale data (CLDR); the
OS's own keyboard layouts are platform data, like the locale. The check also flags a string that
lists characters rather than spelling anything (a keyboard row, an alphabet to map letter by letter). A
library's stopword list, synonym list, stemmer or name-diminutive list is still a vocabulary.

## What is not a vocabulary

`scripts/check_vocabularies.py` names each of these by exact file and symbol in `ALLOWED`, with a
one-line reason. Add an entry only for one of these kinds:

- **Interface text shown to the user**: labels, messages, pluralised units, and month names used
  only to display a date in the interface language.
- **Settings read from config**: `OWNER_*`, `config/rules/*.json`.
- **Protocol and format identifiers**: HTTP methods and headers, MIME types, file extensions, HTML
  tags and attributes, JSON-schema and field names, CLI sub-commands, service and container names,
  API error codes, commit types, currency codes, a format's own fixed markers.
- **LLM prompts**: instructions to a model, including their examples. A word list hidden in a prompt
  for the code to match against is still a vocabulary.

## How the guard finds them

By structure, with no word list of its own. It parses every Python file (`ast`) and every JavaScript
file (tree-sitter, `tree-sitter-javascript` in `requirements-dev.txt`), and JavaScript embedded in a
Python string. It looks at two things:
- literal collections kept as data: assigned to a name, tested with `in`, or handed to `set`, `join`,
  `startswith`;
- every string used as a pattern.

It counts the word-like strings in each. A word-like string is letters of any script, at most three
words, not an identifier or a capitalised protocol constant. Four or more in one collection or one
alternation make a finding. JSON payloads, argument lists, messages, docstrings and Markdown tables
are shapes it leaves alone.

    python3 scripts/check_vocabularies.py            # the tree
    python3 scripts/check_vocabularies.py --all      # also what ALLOWED lets through
    python3 scripts/check_vocabularies.py FILE...    # these files
