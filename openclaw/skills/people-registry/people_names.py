# SPDX-License-Identifier: AGPL-3.0-only
"""Name normalisation for identity resolution: one scheme for every stage.

key(name) folds spelling and script differences so the same name compares equal:
  "Евгений", "Evgeniy", "Evgenii", "Evgenij"  -> "evgeni"
  "Юлия", "Yulia", "Julia"                   -> "iulia"
Families group diminutives and full forms ("Саша" ~ "Александр" ~ "Alex"); they only ever
*suggest* a match, never prove one (Саша is also Александра).

_CYR_TO_LAT must stay identical to graphiti-feeder/gmail_feeder.py (tests/test_translit_consistency.py).
"""
import re
import unicodedata

_CYR_TO_LAT: dict[str, str] = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
}

# Phonetic folds applied after transliteration (order matters).
_FOLDS = [
    (r"x", "ks"), (r"ck", "k"), (r"ph", "f"), (r"w", "v"), (r"q", "k"), (r"kh", "h"), (r"j", "y"),
    (r"yo", "e"), (r"ye", "e"), (r"ie(?=[^aeiou]|$)", "i"), (r"(?:iy|ij|ii|yi)$", "i"), (r"y", "i"),
    (r"(.)\1", r"\1"),
]

# Diminutive / full-form families (Russian + common English). Any member hints at any other.
_FAMILIES = [
    "Александр Александра Саша Саня Шура Санёк Alexander Alexandra Alex Sasha Sanya Aleksandr Aleksandra",
    "Алексей Лёша Алёша Лёха Aleksey Alexey Alexei Alex Lesha Alyosha",
    "Дмитрий Дима Митя Dmitry Dmitriy Dmitri Dima",
    "Михаил Миша Michael Mikhail Misha Mike",
    "Евгений Евгения Женя Evgeny Evgeniy Yevgeny Evgenia Zhenya Eugene",
    "Павел Паша Pavel Pasha Paul",
    "Пётр Петр Петя Peter Pyotr Petr Petya",
    "Николай Коля Nikolay Nikolai Kolya Nick Nicholas",
    "Владимир Вова Володя Vladimir Vova Volodya",
    "Сергей Серёжа Серега Sergey Sergei Serezha Serge",
    "Андрей Андрюша Andrey Andrei Andrew",
    "Иван Ваня Ivan Vanya",
    "Константин Костя Konstantin Kostya",
    "Максим Макс Maxim Maksim Max",
    "Григорий Гриша Grigory Grigoriy Grisha",
    "Борис Боря Boris Borya",
    "Виктор Витя Victor Viktor Vitya",
    "Вячеслав Святослав Ярослав Слава Slava Vyacheslav Svyatoslav Yaroslav",
    "Станислав Стас Stanislav Stas",
    "Артём Артем Тёма Artem Artyom Tema",
    "Леонид Лёня Leonid Lenya",
    "Илья Илюша Ilya Ilia",
    "Роман Рома Roman Roma",
    "Арсений Сеня Arseniy Arsenii Senya",
    "Семён Семен Сеня Semyon Semen Senya",
    "Юрий Юра Yuri Yuriy Yura",
    "Анатолий Толя Anatoly Anatoliy Tolya",
    "Геннадий Гена Gennady Gena",
    "Фёдор Федор Федя Fedor Fyodor Fedya",
    "Тимофей Тимур Тима Timofey Timur Tima Tim",
    "Кирилл Кирюша Kirill Kiril Cyril",
    "Владислав Влад Vladislav Vlad",
    "Даниил Данила Даня Daniil Danila Danya Daniel Dan",
    "Мария Маша Maria Mariya Masha Mary",
    "Екатерина Катя Ekaterina Katya Kate Katherine Catherine",
    "Елена Лена Elena Lena Helen",
    "Ольга Оля Olga Olya",
    "Татьяна Таня Tatiana Tatyana Tanya",
    "Наталья Наталия Наташа Natalia Natalya Natasha",
    "Анастасия Настя Anastasia Nastya",
    "Анна Аня Anna Anya Ann",
    "Юлия Юля Yulia Julia Yulya",
    "Ирина Ира Irina Ira",
    "Светлана Света Svetlana Sveta",
    "Дарья Даша Darya Daria Dasha",
    "Виктория Вика Victoria Viktoria Vika",
    "Ксения Ксюша Ksenia Kseniya Ksusha",
    "Елизавета Лиза Elizaveta Liza Elizabeth",
    "Надежда Надя Nadezhda Nadya",
    "Софья София Соня Sofia Sofya Sonya Sophie",
    "Валентина Валя Valentina Valya",
    "Галина Галя Galina Galya",
    "Людмила Люда Lyudmila Lyuda",
    "Robert Bob Rob", "William Bill Will", "Thomas Tom", "James Jim Jimmy", "Richard Rick Dick",
    "Benjamin Ben", "Jonathan Jon John", "Samuel Sam", "Joseph Joe", "Christopher Chris",
]


def is_cyrillic(s: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", s))


def translit(s: str) -> str:
    return "".join(_CYR_TO_LAT.get(c, c) for c in s.lower())


def fold(token: str) -> str:
    """One spelling-, script- and accent-insensitive form of a single name token."""
    t = unicodedata.normalize("NFKD", translit(token.strip()))
    t = "".join(c for c in t if c.isalpha() and not unicodedata.combining(c))
    for pat, rep in _FOLDS:
        t = re.sub(pat, rep, t)
    return t


def tokens(name: str) -> list[str]:
    """Name words (letters only; initials and noise like '(#123)' or emoji dropped)."""
    name = re.sub(r"\(#?[^)]*\)", " ", name or "")
    return [w for w in re.findall(r"[^\W\d_][^\W\d_'\-]*", name) if len(w) > 1]


def key(name: str) -> str:
    """Order-insensitive folded full name: 'Иванов Сергей' == 'Sergey Ivanov'."""
    return " ".join(sorted(fold(t) for t in tokens(name)))


def skeleton(name: str) -> str:
    """Consonant skeleton of the folded full name (catches 'Aleksandr' vs 'Alexander')."""
    return " ".join(sorted(re.sub(r"(?<=.)[aeiou]", "", fold(t)) for t in tokens(name)))


_FAMILY_OF: dict[str, set[int]] = {}
for _i, _line in enumerate(_FAMILIES):
    for _w in _line.split():
        _FAMILY_OF.setdefault(fold(_w), set()).add(_i)


def families(first: str) -> set[int]:
    """Name families a first name belongs to ({} if unknown)."""
    return set(_FAMILY_OF.get(fold(first), set()))


def same_first(a: str, b: str) -> bool:
    fa, fb = fold(a), fold(b)
    return fa == fb or bool(families(a) & families(b))
