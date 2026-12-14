"""Minimal client for an OpenAI-compatible chat model (OpenAI, Gemini, DeepSeek, OpenRouter, Ollama...).

Configured by SCREENER_LLM_MODEL, SCREENER_LLM_BASE_URL and SCREENER_LLM_API_KEY in .env. The key is
sent only in the Authorization header and is never logged or returned.
"""
from __future__ import annotations

import json
import os
import re
from typing import Callable, Optional

import requests


class LLMError(ValueError):
    pass


def settings() -> Optional[dict]:
    model = os.getenv("SCREENER_LLM_MODEL", "").strip()
    if not model:
        return None
    base = os.getenv("SCREENER_LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    return {"model": model, "base": base, "key": os.getenv("SCREENER_LLM_API_KEY", "").strip()}


def chat_json(system: str, user: str, post: Callable = requests.post, timeout: float = 60.0,
              temperature: float = 0.0) -> dict:
    """Send one system + user message and return the JSON object in the reply."""
    cfg = settings()
    if cfg is None:
        raise LLMError("No AI model configured (set SCREENER_LLM_MODEL in .env)")
    headers = {"Content-Type": "application/json"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    body = {"model": cfg["model"], "temperature": temperature, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    resp = post(f"{cfg['base']}/chat/completions", json=body, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise LLMError(f"AI model returned HTTP {resp.status_code}")
    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise LLMError("AI model returned an unexpected response") from exc
    match = re.search(r"\{.*\}", content or "", re.S)
    if not match:
        raise LLMError("AI model did not return JSON")
    try:
        return json.loads(match.group(0))
    except ValueError as exc:
        raise LLMError("AI model returned invalid JSON") from exc
