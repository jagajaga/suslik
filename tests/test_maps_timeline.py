# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/maps_timeline.py: the country of a Google address, with no country list.

Names come from CLDR (babel): the owner's languages plus each country's own official languages.
Labels CLDR does not name ("USA", "UK") are settled by the coordinates of the places carrying them."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
pytest.importorskip("babel")
import maps_timeline as M  # noqa: E402


@pytest.fixture(autouse=True)
def langs(monkeypatch):
    monkeypatch.setenv("OWNER_LANGUAGES", "en,ru")


@pytest.mark.parametrize("address, country", [
    ("Дворцовая площадь 2, Санкт-Петербург, Россия, 190000", "Russia"),
    ("1 Rue de l'Exemple, 75099 Paris, France", "France"),
    ("Bahnhofstrasse 1, 8001 Zürich, Schweiz", "Switzerland"),
    ("Rue du Lac 3, 1003 Lausanne, Suisse", "Switzerland"),
    ("Brīvības iela 1, Rīga, LV-1050, Latvija", "Latvia"),
    ("Platzl 9, 80331 München, Бавария, Германия", "Germany"),            # in the owner's language
    ("Майдан Незалежності, Київ, Украина, 01001", "Ukraine"),             # not "Cyrillic, so Russia"
    ("日本、〒150-0042 東京都渋谷区宇田川町", "Japan"),                        # East Asian order
    ("대한민국 서울특별시 중구 세종대로 110", "South Korea"),                   # no separators
])
def test_country_of_names_cldr_knows(address, country):
    assert M.country_of(address) == country
    assert M.is_country(country)


def test_country_of_keeps_an_unknown_label_as_written():
    assert M.country_of("350 5th Ave, New York, NY 10118, USA") == "USA"
    assert not M.is_country("USA")
    assert M.country_of("") is None


def test_settle_gives_labels_the_country_of_the_places_around_them():
    r = M.Resolver()
    r.add(40.7484, -73.9857, "USA", "a")
    r.add(40.7527, -73.9772, "USA", "b")
    r.add(40.7580, -73.9855, "United States", "c")
    r.add(22.2800, 114.1600, "Hong Kong", "d")
    r.add(22.2810, 114.1580, "Hong Kong", "e")
    r.add(22.2850, 114.1550, "香港中環", "f")
    r.add(-33.86, 151.21, "Nowhere Land", "g")                           # nothing around: stays
    assert r.settle() == {"USA": "United States", "香港中環": "Hong Kong"}
    assert r.lookup(40.7484, -73.9857)[0] == "United States"
    assert r.lookup(22.2850, 114.1550)[0] == "Hong Kong"
    assert r.lookup(-33.86, 151.21)[0] == "Nowhere Land"
