# SPDX-License-Identifier: AGPL-3.0-only
"""Whether a country keeps one clock on a day (frontdesk/hisdays.py): the day signer names his country beside his
days only where it does."""
import datetime as dt

import pytest

import hisdays as HD


@pytest.mark.parametrize("country, one", [("DE", True), ("JP", True), ("ES", False), ("US", False), ("PT", False),
                                          ("AU", False)])
def test_a_country_has_one_clock_only_when_every_zone_of_it_shows_the_same_time(country, one):
    """Spain has the Canaries an hour behind, Portugal the Azores: naming either beside his days could be wrong."""
    assert HD.one_clock(country, dt.date(2027, 1, 13)) is one
