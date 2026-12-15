# SPDX-License-Identifier: AGPL-3.0-only
"""Plural forms of counted words: CLDR's cardinal categories for the languages the desk speaks.

A word with a count ({n}) has no bare key in core_words.json, only "<key>#<form>", one per form of its language:
en one and other, ru one, few, many and other. A reader picks plural(lang, n) and fills the placeholders. The apps
and the asker page do the same against frontdesk/plural_vectors.json ({lang: {n: form}}), so the readers cannot
drift. Like the page's, it never throws: a language without rules, or a count that is not a whole number, is "other".
"""
from numbers import Integral

FORMS = {"en": ("one", "other"), "ru": ("one", "few", "many", "other")}


def plural(lang: str, n) -> str:
    """The CLDR cardinal category of n in lang."""
    if lang not in FORMS or not isinstance(n, Integral) or isinstance(n, bool):
        return "other"
    n = abs(int(n))
    if lang == "en":
        return "one" if n == 1 else "other"
    if n % 10 == 1 and n % 100 != 11:
        return "one"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "few"
    return "many"


def counted(words: dict, key: str, n, **values) -> str:
    """The word `key` for the count n in the words map of one language (whose "lang" says which), filled."""
    text = words[f"{key}#{plural(words['lang'], n)}"].replace("{n}", str(n))
    for k, v in values.items():
        text = text.replace("{" + k + "}", str(v))
    return text
