# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the salience scoring core (scripts/salience.py)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import salience  # noqa: E402


def test_recency_weight_decays():
    assert salience.recency_weight(0) == 1.0
    assert abs(salience.recency_weight(salience.HALF_LIFE_DAYS) - 0.5) < 1e-9
    assert salience.recency_weight(10 * salience.HALF_LIFE_DAYS) < 0.01
    # monotonically decreasing
    assert salience.recency_weight(30) > salience.recency_weight(60) > salience.recency_weight(365)


def test_classify_facts_takes_the_models_category_per_fact_in_batches():
    asked = []

    def ask(batch):
        asked.append(list(batch))
        return {str(i + 1): ("Link_Share" if "link" in t else "relationship") for i, t in enumerate(batch)}
    facts = ["a link"] + ["friends"] * salience.BATCH
    got = salience.classify_facts(facts, ask)
    assert got == ["link_share"] + ["relationship"] * salience.BATCH
    assert [len(b) for b in asked] == [salience.BATCH, 1]
    assert salience.classify_facts([], ask) == []


def test_the_prompt_names_the_categories_and_nothing_else_of_ours():
    prompt = salience.PROMPT.format(cats=", ".join(salience.CATEGORY_WEIGHT))
    assert all(c in prompt for c in salience.CATEGORY_WEIGHT)
    assert not hasattr(salience, "CATEGORY_DESCRIPTIONS")


def test_classify_facts_raises_on_a_missing_or_unknown_category():
    for answer in ({}, {"1": "gossip"}):
        try:
            salience.classify_facts(["x"], lambda batch, a=answer: a)
        except ValueError:
            continue
        raise AssertionError("an answer that is not a category must not turn into a guessed one")


def test_classify_facts_raises_when_the_model_fails():
    def broken(batch):
        raise OSError("model down")
    try:
        salience.classify_facts(["x"], broken)
    except OSError:
        return
    raise AssertionError("a model failure must not turn into a guessed category")


def test_trivia_scores_far_below_a_real_bond():
    # the headline: a trivial old 2019 video-link << an old, central friendship
    trivia = salience.importance_score(centrality=1, mentions=1, category="link_share", age_days=2500)
    bond = salience.importance_score(centrality=20, mentions=12, category="relationship", age_days=2500)
    assert bond > trivia
    assert bond - trivia > 0.4          # a big, decisive gap
    assert trivia < 0.25                # trivia is clearly low-salience


def test_effective_salience_fades_unreinforced():
    imp = 0.8
    fresh = salience.effective_salience(imp, age_days=0)
    old = salience.effective_salience(imp, age_days=3 * salience.HALF_LIFE_DAYS)
    assert fresh == 0.8
    assert old < 0.15                    # same importance, but old + unreinforced -> faded


def test_rerank_prefers_salient_over_marginally_similar():
    cands = [
        {"id": "trivia", "similarity": 0.55, "importance": 0.1, "age_days": 2500},
        {"id": "bond",   "similarity": 0.50, "importance": 0.9, "age_days": 30},
    ]
    assert salience.rerank(cands)[0]["id"] == "bond"
