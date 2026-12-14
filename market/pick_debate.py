"""Bull vs bear AI debate on one Intraday Pick (research only; never places orders).

The pick's figures come from the bot's own picker snapshot, plus optional context (global cues tally,
Qlib percentile). The model must argue both sides from those facts alone and answer in a fixed JSON
shape, which is validated before it is shown. Results are cached briefly so repeated clicks don't
call the model again.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable, Optional

import requests

from market.llm import LLMError, chat_json, settings

VERDICTS = ("take", "wait", "skip")
CACHE_SECONDS = 15 * 60
_cache: dict = {}
_lock = threading.Lock()

SYSTEM = (
    "You run a short bull-vs-bear debate on one intraday setup in an Indian (NSE) stock, for a trader "
    "deciding whether to take it. Use ONLY the facts given; do not invent news, earnings, levels or numbers, "
    "and say so when something important is missing. The bull argues for the setup's direction, the bear "
    "against it (for a SHORT setup the bull argues for the short). Then weigh both sides.\n"
    'Reply with JSON only: {"bull": [3-5 short points], "bear": [3-5 short points], '
    '"verdict": "take"|"wait"|"skip", "confidence": 0-100, "summary": "one or two sentences", '
    '"invalidation": "the price or condition that would prove the setup wrong"}. '
    "This is research, not investment advice."
)


def _facts(pick: dict, context: dict) -> str:
    side = pick.get("side")
    lines = [
        f"Stock: {pick.get('symbol')} ({pick.get('name')}), setup side {side}, signal {pick.get('signal')}, "
        f"score {pick.get('score')}/100 (the picker shows setups scoring 80+).",
        f"Price ₹{pick.get('price')} ({pick.get('change_pct'):+.2f}% today). Entry ₹{pick.get('entry')}, "
        f"stop ₹{pick.get('stop')}, target ₹{pick.get('target')} (2R).",
        f"Daily trend {pick.get('trend')}; distance from MA5 {pick.get('bias_ma5'):+.2f}%; "
        f"volume pace {pick.get('volume_pace')}x the 10-day average for this time of day.",
        "Supporting factors from the scoring model: " + ("; ".join(pick.get("reasons") or []) or "none"),
        "Risk factors from the scoring model: " + ("; ".join(pick.get("risks") or []) or "none"),
    ]
    if context.get("cues"):
        lines.append(f"Global cues for Indian equities: {context['cues']}.")
    if context.get("qlib"):
        lines.append(f"Qlib research ranking (daily model): {context['qlib']}.")
    if context.get("market_open") is not None:
        lines.append(f"NSE market is {'open' if context['market_open'] else 'closed'} right now.")
    return "\n".join(lines)


def _clean(raw: dict) -> dict:
    def points(key):
        items = raw.get(key)
        if not isinstance(items, list):
            raise LLMError(f"AI reply is missing the {key} points")
        out = [str(x).strip()[:300] for x in items if str(x).strip()][:6]
        if not out:
            raise LLMError(f"AI reply has no {key} points")
        return out

    verdict = str(raw.get("verdict", "")).lower().strip()
    if verdict not in VERDICTS:
        raise LLMError("AI reply has no valid verdict")
    try:
        confidence = max(0, min(100, int(float(raw.get("confidence", 0)))))
    except (TypeError, ValueError):
        confidence = 0
    return {"bull": points("bull"), "bear": points("bear"), "verdict": verdict, "confidence": confidence,
            "summary": str(raw.get("summary", "")).strip()[:600],
            "invalidation": str(raw.get("invalidation", "")).strip()[:300]}


def debate(pick: dict, context: Optional[dict] = None, post: Callable = requests.post,
           now: Callable[[], float] = time.monotonic) -> dict:
    context = context or {}
    cfg = settings()
    if cfg is None:
        raise LLMError("No AI model configured. Set SCREENER_LLM_MODEL (and its URL and key) in .env to enable the debate.")
    key = json.dumps([pick.get("symbol"), pick.get("side"), pick.get("entry"), pick.get("stop"), cfg["model"]])
    with _lock:
        hit = _cache.get(key)
        if hit and now() - hit[0] < CACHE_SECONDS:
            return dict(hit[1], cached=True)
    facts = _facts(pick, context)
    result = _clean(chat_json(SYSTEM, facts, post=post, temperature=0.3))
    result.update(symbol=pick.get("symbol"), side=pick.get("side"), model=cfg["model"], facts=facts, cached=False,
                  disclaimer="AI-written debate from the figures above; research, not advice. No orders are placed.")
    with _lock:
        _cache[key] = (now(), result)
        for k in [k for k, (t, _) in _cache.items() if now() - t >= CACHE_SECONDS]:
            _cache.pop(k, None)
    return result
