#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Salience scoring for the memory graph (design: docs/MEMORY_INTELLIGENCE_DESIGN.md).

Turns "every fact is equal" into importance-aware memory so trivia (a 2019 video link) ranks far
below meaningful facts (an old friendship). PURE functions are unit-tested now; the graph pass is
written but only runs post-backfill (needs the complete graph). Stdlib only; a fact's category
comes from the graph's LLM (classify_facts).

importance = w_c·centrality + w_m·mentions + w_cat·category + w_r·recency   (clamped 0..1)
effective_salience(query_time) = importance × recency_weight(age)          (decays unless reinforced)
"""
import json
import math
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(HERE), "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

# --- tunable weights (finalize against the real graph) ---
W_CENTRALITY, W_MENTIONS, W_CATEGORY, W_RECENCY = 0.30, 0.20, 0.35, 0.15
HALF_LIFE_DAYS = 180.0  # a fact's recency weight halves every ~6 months unless reinforced

# fact categories → base importance. A fact's category is the graph LLM's (classify_facts).
CATEGORY_WEIGHT = {
    "life_event": 1.0, "relationship": 0.95, "health": 0.95, "decision": 0.85,
    "preference": 0.7, "plan": 0.6, "fact": 0.5,
    "logistics": 0.25, "link_share": 0.15, "small_talk": 0.1,
}
# The graph's LLM names each fact's category, given only the category names above: no definitions or example words
# of ours. On 597 of the owner's facts (gpt-5-mini) it agrees with reference labels 0.69 of the time
# (counted over life_event, relationship, health, decision, logistics, link_share and the rest as fact), against 0.65
# for the hand-written category descriptions it replaced, embedded as prototypes; 0.65 over all ten categories.
BATCH = 40
SUBSCRIPTION = "claude-subscription"
PROMPT = ("Classify each numbered fact from a personal memory graph into exactly one of these categories: {cats}. "
          "Use \"fact\" when none fits. Reply with JSON only, one entry per fact number: {{\"1\": \"<category>\", ...}}.")


def _secret(name: str) -> str:
    """A key from the environment, else from the checkout's secrets.env (never printed)."""
    if os.environ.get(name):
        return os.environ[name]
    root = os.environ.get("BOT_ROOT") or settings.get("PROJECT_ROOT") or os.path.dirname(HERE)
    try:
        with open(os.path.join(root, "secrets.env"), encoding="utf-8") as f:
            for line in f:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def llm_config() -> dict:
    """The graph pipeline's model (GRAPH_LLM_PROVIDER / GRAPH_LLM_MODEL / GRAPH_LLM_BASE_URL), as the feeders use it.
    claude-subscription asks through the feeders' client and counts toward their weekly share."""
    provider = (os.environ.get("GRAPH_LLM_PROVIDER") or settings.get("GRAPH_LLM_PROVIDER") or "openai").lower()
    model = os.environ.get("GRAPH_LLM_MODEL") or settings.get("GRAPH_LLM_MODEL") or ""
    base = os.environ.get("GRAPH_LLM_BASE_URL") if "GRAPH_LLM_BASE_URL" in os.environ else settings.get("GRAPH_LLM_BASE_URL", "")
    if provider == "gateway":
        return {"provider": provider, "model": model, "key": "", "root": settings.get("PROJECT_ROOT") or
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    if provider == SUBSCRIPTION:
        # the owner's Claude subscription, through the feeders' client and under their cap (their 0.20 share)
        root = os.environ.get("BOT_ROOT") or settings.get("PROJECT_ROOT") or os.path.dirname(HERE)
        return {"provider": SUBSCRIPTION, "model": model, "key": "", "root": root,
                "openclaw_dir": settings.get("OPENCLAW_CONFIG_DIR", "")}
    if provider == "anthropic":
        return {"provider": "anthropic", "model": model, "key": _secret("ANTHROPIC_API_KEY"),
                "url": "https://api.anthropic.com/v1/messages"}
    key = (_secret("DEEPSEEK_API_KEY") if base else "") or _secret("OPENAI_API_KEY")
    return {"provider": "openai", "model": model, "key": key,
            "url": (base.rstrip("/") if base else "https://api.openai.com/v1") + "/chat/completions"}


def subscription_llm(root: str):
    """graphiti-feeder/subscription_llm.py: the feeders' subscription client and cap, standard library only."""
    d = os.path.join(root, "graphiti-feeder")
    if d not in sys.path:
        sys.path.insert(0, d)
    import subscription_llm as sl
    return sl


def ask_llm(facts: list[str], cfg: dict | None = None) -> dict:
    """The model's answer for one batch: {"1": "<category>", ...}. Raises on any failure (on the subscription,
    subscription_cap.CapPaused while the feeders are paused)."""
    cfg = cfg or llm_config()
    if not cfg["model"] or not (cfg["key"] or cfg["provider"] in (SUBSCRIPTION, "gateway")):
        raise ValueError("no model or key configured for GRAPH_LLM_PROVIDER")
    system = PROMPT.format(cats=", ".join(CATEGORY_WEIGHT))
    items = "\n".join(f"{i + 1}. {' '.join(str(t).split())}" for i, t in enumerate(facts))
    if cfg["provider"] == "gateway":
        sys.path.insert(0, os.path.join(cfg["root"], "graphiti-feeder"))
        import ai_route
        state = os.path.join(settings.openclaw_home(cfg["root"]), "state")
        return json.loads(ai_route.complete(state, system, items, {"type": "object"})["text"])
    if cfg["provider"] == SUBSCRIPTION:
        sl = cfg.get("client") or subscription_llm(cfg["root"])
        text = sl.text_of(sl.messages_sync(
            {"model": cfg["model"], "max_tokens": 4096, "system": system,
             "messages": [{"role": "user", "content": items}]},
            sl.host_env(cfg["root"], openclaw_dir=cfg.get("openclaw_dir") or None)))
        return json.loads(text[text.find("{"):text.rfind("}") + 1])
    if cfg["provider"] == "anthropic":
        body = {"model": cfg["model"], "max_tokens": 4096, "system": system, "messages": [{"role": "user", "content": items}]}
        headers = {"x-api-key": cfg["key"], "anthropic-version": "2023-06-01", "content-type": "application/json"}
    else:
        body = {"model": cfg["model"], "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": items}]}
        headers = {"Authorization": "Bearer " + cfg["key"], "Content-Type": "application/json"}
    req = urllib.request.Request(cfg["url"], json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    text = data["content"][0]["text"] if cfg["provider"] == "anthropic" else data["choices"][0]["message"]["content"]
    return json.loads(text[text.find("{"):text.rfind("}") + 1])


def recency_weight(age_days: float, half_life_days: float = HALF_LIFE_DAYS) -> float:
    """Exponential decay in [0,1]: 1.0 at age 0, 0.5 at one half-life. Reinforcement = reset age."""
    age = max(0.0, float(age_days))
    return 0.5 ** (age / float(half_life_days))


def classify_facts(texts: list[str], ask=None) -> list[str]:
    """Each fact's category (a CATEGORY_WEIGHT name), named by the graph's LLM in batches of BATCH. ask(batch) defaults
    to ask_llm; a failed batch or an answer that is not a category raises (nothing is guessed)."""
    ask = ask or ask_llm
    out: list[str] = []
    for i in range(0, len(texts), BATCH):
        batch = [t or "" for t in texts[i:i + BATCH]]
        answer = ask(batch)
        for j in range(len(batch)):
            cat = str(answer.get(str(j + 1), "")).strip().lower()
            if cat not in CATEGORY_WEIGHT:
                raise ValueError(f"the model gave no category for fact {i + j + 1} ({cat!r})")
            out.append(cat)
    return out


def classify_fact(text: str, ask=None) -> str:
    """classify_facts for one fact."""
    return classify_facts([text], ask)[0]


def _norm(x: float, k: float) -> float:
    """Saturating normalizer to [0,1): x/(x+k). k = the value that maps to ~0.5."""
    x = max(0.0, float(x))
    return x / (x + float(k))


def importance_score(*, centrality: float, mentions: int, category: str, age_days: float) -> float:
    """Static importance in [0,1] from graph centrality, mention frequency, category, and recency."""
    c = _norm(centrality, 8.0)            # ~8 connected facts ≈ 0.5
    m = _norm(mentions, 5.0)              # ~5 mentions ≈ 0.5
    cat = CATEGORY_WEIGHT.get(category, 0.5)
    r = recency_weight(age_days)
    score = W_CENTRALITY * c + W_MENTIONS * m + W_CATEGORY * cat + W_RECENCY * r
    return max(0.0, min(1.0, score))


def effective_salience(importance: float, age_days: float) -> float:
    """Importance faded by recency — used to rank/retrieve and to pick consolidation candidates."""
    return max(0.0, min(1.0, importance)) * recency_weight(age_days)


def rerank(candidates: list[dict], *, alpha: float = 0.6) -> list[dict]:
    """Blend semantic similarity with effective salience for retrieval ordering.
    candidates: list of dicts with 'similarity'(0..1), 'importance'(0..1), 'age_days'
    (age_days is relative to the query time — compute it before calling).
    Returns a NEW list sorted best-first by alpha·similarity + (1-alpha)·effective_salience."""
    def key(c: dict) -> float:
        sal = effective_salience(c.get("importance", 0.5), c.get("age_days", 0.0))
        return alpha * c.get("similarity", 0.0) + (1 - alpha) * sal
    return sorted(candidates, key=key, reverse=True)


# --- graph pass (PARKED: run post-backfill; needs the complete graph) ---
def compute_and_store_salience(uri: str, user: str, password: str,
                               group_id: str, now_ts: float) -> None:  # pragma: no cover
    """Per fact/entity: degree centrality + mention count → importance → write `salience` property.
    (Finalize + tune against the real graph after the backfill completes.)
    Degree via COUNT{} subqueries — deliberately no plugin (APOC/MAGE) dependency."""
    from neo4j import GraphDatabase
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as s:
            recs = list(s.run(
                "MATCH (a:Entity {group_id:$g})-[r:RELATES_TO]->(b) "
                "RETURN id(r) AS rid, r.fact AS fact, r.valid_at AS valid_at, "
                "       coalesce(size(r.episodes),1) AS mentions, "
                "       (COUNT { (a)--() } + COUNT { (b)--() }) AS centrality", g=group_id))
            # every category first, in batches: an embedder failure stops the pass before any write
            cats = classify_facts([rec["fact"] or "" for rec in recs])
            for rec, cat in zip(recs, cats):
                # valid_at is a DateTime (neo4j.time, the Bolt driver's type), not epoch seconds
                valid_ts = rec["valid_at"].to_native().timestamp() if rec["valid_at"] is not None else now_ts
                age_days = max(0.0, (now_ts - valid_ts) / 86400.0)
                imp = importance_score(centrality=rec["centrality"] or 0, mentions=rec["mentions"] or 1,
                                       category=cat, age_days=age_days)
                s.run("MATCH ()-[r]->() WHERE id(r)=$rid SET r.salience=$imp", rid=rec["rid"], imp=imp)
    finally:
        driver.close()


if __name__ == "__main__":  # pragma: no cover
    # demo the pure core
    print("recency_weight(0)=", round(recency_weight(0), 3), " (180d)=", round(recency_weight(180), 3),
          " (3y)=", round(recency_weight(1095), 3))
    trivia = importance_score(centrality=1, mentions=1, category="link_share", age_days=2500)
    bond = importance_score(centrality=20, mentions=12, category="relationship", age_days=2500)
    print("2019 video-link trivia importance:", round(trivia, 3))
    print("old-friendship importance:", round(bond, 3))
