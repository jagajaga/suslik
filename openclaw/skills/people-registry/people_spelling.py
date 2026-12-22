# SPDX-License-Identifier: AGPL-3.0-only
"""Learn the spellings people's names take in other sources ("Artyom Barsukov" for "Артём Барсуков").

Names are compared by people_names.key (anyascii transliteration), so a romanisation other than
anyascii's ("Yulia" where anyascii writes "Yuliya") does not resolve by itself. This step finds the
registry aliases a name could be a spelling of (Registry.spelling_candidates: same words up to a few
letter edits) and asks the graph's LLM (GRAPH_LLM_PROVIDER / GRAPH_LLM_MODEL / GRAPH_LLM_BASE_URL in
config/instance.env) whether each pair is the same name, in batches. Verdicts are stored, so a pair
is asked once. A name judged the same as exactly one person's alias becomes that person's spelling
alias; from then on every stage resolves it by the exact key. With GRAPH_LLM_PROVIDER=claude-subscription it asks
the owner's Claude subscription through the feeders' client (graphiti-feeder/subscription_llm.py), and its calls
count toward the feeders' weekly share: while the feeders are paused it sends nothing.

Fail-safe: a batch the provider refuses or answers badly gets no verdict (nothing is learned, the
pair is asked again next run); nothing already learned is ever removed by an error.

  people_spelling.py < names.txt            one name per line (e.g. the graph's unlinked entity names)
  people_spelling.py --dry-run < names.txt  print the candidate pairs and verdicts, store nothing
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from people_registry import Registry

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

BATCH = 25
SUBSCRIPTION = "claude-subscription"
PROMPT = ("Each item is two names of a person. Answer true when both name the same person: the same full name "
          "written differently (another alphabet, romanisation or spelling, diacritics, letter case, word order, an "
          "initial or patronymic more), or the same surname with a short or familiar form of the same first name. "
          "Answer false when the surname differs, the first names are different names, the grammatical gender "
          "differs, or either is not a person's name. Reply with JSON only, one entry per item number: "
          "{\"1\": true, \"2\": false, ...}.")


def _root() -> str:
    return os.environ.get("BOT_ROOT") or settings.get("PROJECT_ROOT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")


def _secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    root = _root()
    try:
        with open(os.path.join(root, "secrets.env"), encoding="utf-8") as f:
            for line in f:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def llm_config() -> dict:
    """The graph pipeline's model, as the feeders use it (an OpenAI-compatible endpoint, or Anthropic)."""
    provider = (os.environ.get("GRAPH_LLM_PROVIDER") or settings.get("GRAPH_LLM_PROVIDER") or "openai").lower()
    model = os.environ.get("GRAPH_LLM_MODEL") or settings.get("GRAPH_LLM_MODEL") or ""
    base = os.environ.get("GRAPH_LLM_BASE_URL") if "GRAPH_LLM_BASE_URL" in os.environ else settings.get("GRAPH_LLM_BASE_URL", "")
    if provider == "gateway":
        return {"provider": provider, "model": model, "key": "", "root": _root()}
    if provider == SUBSCRIPTION:
        # the owner's Claude subscription, through the feeders' client and under their cap (their 0.20 share)
        return {"provider": SUBSCRIPTION, "model": model, "key": "", "root": _root(),
                "openclaw_dir": settings.get("OPENCLAW_CONFIG_DIR", "")}
    if provider == "anthropic":
        return {"provider": "anthropic", "model": model, "key": _secret("ANTHROPIC_API_KEY"),
                "url": "https://api.anthropic.com/v1/messages"}
    # the feeders' order: a custom endpoint's key (DEEPSEEK_API_KEY, the documented one), else OpenAI's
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


def _ask(cfg: dict, batch: list[dict]) -> list:
    items = "\n".join(f"{i + 1}. {c['name']} | {c['alias']}" for i, c in enumerate(batch))
    if cfg["provider"] == "gateway":
        sys.path.insert(0, os.path.join(cfg["root"], "graphiti-feeder"))
        import ai_route
        state = os.path.join(settings.openclaw_home(cfg["root"]), "state")
        text = ai_route.complete(state, PROMPT, items, {"type": "object"})["text"]
    elif cfg["provider"] == SUBSCRIPTION:
        sl = cfg.get("client") or subscription_llm(cfg["root"])
        text = sl.text_of(sl.messages_sync(
            {"model": cfg["model"], "max_tokens": 1024, "system": PROMPT,
             "messages": [{"role": "user", "content": items}]},
            sl.host_env(cfg["root"], openclaw_dir=cfg.get("openclaw_dir") or None)))
    elif cfg["provider"] == "anthropic":
        body = {"model": cfg["model"], "max_tokens": 1024, "system": PROMPT,
                "messages": [{"role": "user", "content": items}]}
        headers = {"x-api-key": cfg["key"], "anthropic-version": "2023-06-01", "content-type": "application/json"}
    else:
        body = {"model": cfg["model"], "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": items}]}
        headers = {"Authorization": "Bearer " + cfg["key"], "Content-Type": "application/json"}
    if cfg["provider"] != SUBSCRIPTION:
        req = urllib.request.Request(cfg["url"], json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=300) as r:
            data = json.load(r)
        text = data["content"][0]["text"] if cfg["provider"] == "anthropic" else data["choices"][0]["message"]["content"]
    text = text[text.find("{"):text.rfind("}") + 1]
    v = json.loads(text)
    return [v.get(str(i + 1)) if isinstance(v.get(str(i + 1)), bool) else None for i in range(len(batch))]


def judge(candidates: list[dict], cfg: dict | None = None, log=sys.stderr) -> list[dict]:
    """The candidates with "same": True/False, or None where no verdict came back. On the subscription, once the
    feeders' cap pauses (subscription_cap.CapPaused) no further batch is sent: the rest wait for the next run."""
    cfg = cfg or llm_config()
    out, paused = [], None
    for i in range(0, len(candidates), BATCH):
        batch = candidates[i:i + BATCH]
        verdicts = [None] * len(batch)
        if paused is None:
            try:
                if not cfg["model"] or not (cfg["key"] or cfg["provider"] in (SUBSCRIPTION, "gateway")):
                    raise ValueError("no model or key configured for GRAPH_LLM_PROVIDER")
                verdicts = _ask(cfg, batch)
            except (OSError, ValueError, KeyError, IndexError, RuntimeError, urllib.error.URLError) as e:
                print(f"people_spelling: batch {i // BATCH + 1} got no verdict ({type(e).__name__}: {e})", file=log)
            except Exception as e:     # noqa: BLE001  only the cap's pause; anything else is a bug
                if type(e).__name__ != "CapPaused":
                    raise
                paused = e
                print(f"people_spelling: the subscription cap paused the feeders ({e}); "
                      f"the remaining batches wait for the next run", file=log)
        out += [{**c, "same": v} for c, v in zip(batch, verdicts)]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    names = [line.strip() for line in sys.stdin if line.strip()]
    from people_registry import default_db
    if not names or not default_db().exists():
        print(json.dumps({"names": len(names), "candidates": 0, "judged": 0, "learned": 0}))
        return 0                       # nothing to learn, and no registry is created for it
    reg = Registry()
    cands = reg.spelling_candidates(names)
    cfg = llm_config()
    verdicts = judge(cands, cfg)
    if a.dry_run:
        print(json.dumps(verdicts, ensure_ascii=False, indent=1))
        return 0
    added = reg.learn_spellings(verdicts, judge=f"{cfg['provider']}:{cfg['model']}")
    print(json.dumps({"names": len(names), "candidates": len(cands),
                      "judged": sum(v["same"] is not None for v in verdicts), "learned": added}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
