"""Installs the dashboard's TradingAgents skill and writes the data it reads.

TradingAgents skills cannot run code, so before each research run the bot copies
``tradingagents_skills/<name>/SKILL.md`` into the user's TradingAgents skills folder and
writes ``references/latest.md`` with the latest saved FII/DII cash report, participant-wise
F&O open interest and global cues. Every section is dated; a source that fails becomes an
explicit "unavailable" note, never invented figures.
"""
from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
SKILL_NAME = "nse-fno-positioning"
PARTICIPANTS = ("FII", "DII", "Pro", "Client")


def skills_home() -> Path:
    """Where TradingAgents reads user skills (first match wins over built-ins)."""
    return Path.home() / ".tauric" / "tradingagents" / "skills"


def _n(value, digits: int = 0) -> str:
    if value is None:
        return "—"
    return f"{value:+,.{digits}f}" if isinstance(value, (int, float)) else str(value)


def _cash_section(report: Optional[dict]) -> list[str]:
    out = ["## Cash market (provisional, ₹ crore)", ""]
    history = (report or {}).get("history") or (report or {}).get("records") or []
    if not history:
        out += [f"Unavailable: {(report or {}).get('error') or 'no report downloaded yet'}.", ""]
        return out
    if (report or {}).get("from_saved"):
        out += [f"NSE was unreachable; these are the last downloaded figures (saved {report.get('saved_at')}).", ""]
    out += ["| Report date | Category | Buy | Sell | Net |", "|---|---|---|---|---|"]
    for row in history[:10]:
        out.append(f"| {row.get('date')} | {row.get('category')} | {_n(row.get('buy'), 2).lstrip('+')} | "
                   f"{_n(row.get('sell'), 2).lstrip('+')} | {_n(row.get('net'), 2)} |")
    out += ["", "Source: NSE FII/FPI & DII trading activity (provisional).", ""]
    return out


def _participants_section(history: Optional[dict], error: Optional[str]) -> list[str]:
    out = ["## Participant-wise F&O open interest (contracts)", ""]
    sessions = (history or {}).get("sessions") or []
    if not sessions:
        out += [f"Unavailable: {error or 'no sessions'}.", ""]
        return out
    latest = sessions[-1]
    out += [f"Latest session: {latest['date']}.", "",
            "| Participant | Idx fut net (chg) | Long % | Stock fut net | Idx call net (chg) | Idx put net (chg) |",
            "|---|---|---|---|---|---|"]
    for name in PARTICIPANTS:
        p = latest["participants"].get(name)
        if not p:
            continue
        out.append(f"| {name} | {_n(p.get('fut_idx_net'))} ({_n(p.get('fut_idx_net_chg'))}) | "
                   f"{p.get('fut_idx_long_pct')} | {_n(p.get('fut_stk_net'))} | "
                   f"{_n(p.get('opt_idx_call_net'))} ({_n(p.get('opt_idx_call_net_chg'))}) | "
                   f"{_n(p.get('opt_idx_put_net'))} ({_n(p.get('opt_idx_put_net_chg'))}) |")
    out += ["", "FII trend, oldest first:", "", "| Session | Idx fut net | Long % | Idx call net | Idx put net |",
            "|---|---|---|---|---|"]
    for session in sessions:
        p = session["participants"].get("FII") or {}
        out.append(f"| {session['date']} | {_n(p.get('fut_idx_net'))} | {p.get('fut_idx_long_pct')} | "
                   f"{_n(p.get('opt_idx_call_net'))} | {_n(p.get('opt_idx_put_net'))} |")
    out += ["", f"Source: {history.get('source', 'NSE participant-wise open interest')}.", ""]
    return out


def _cues_section(cues: Optional[dict], error: Optional[str]) -> list[str]:
    out = ["## Global cues", ""]
    items = (cues or {}).get("cues") or []
    if not items:
        out += [f"Unavailable: {error or 'no quotes'}.", ""]
        return out
    out += [f"As of {cues.get('updated')}: {cues.get('label')} (score {cues.get('score')} of {cues.get('max_score')}; "
            "GIFT Nifty counts twice, moves under 0.15% count as flat).", "",
            "| Cue | Last | Change | Effect for Indian equities |", "|---|---|---|---|"]
    for c in items:
        change = f"{_n(c.get('change_bps'), 1)} bps" if c.get("change_bps") is not None else f"{_n(c.get('change_pct'), 2)}%"
        if c.get("vs_nifty") is not None:
            change += f"; {_n(c['vs_nifty'], 1)} vs NIFTY close"
        out.append(f"| {c.get('name')} | {c.get('close')}{c.get('unit') or ''} | {change} | {c.get('effect')} |")
    out += ["", f"Source: {cues.get('source', 'TradingView scanner')}.", ""]
    return out


def render_context(cash: Optional[dict], participants: Optional[dict], cues: Optional[dict],
                   errors: Optional[dict] = None, now: Optional[datetime] = None) -> str:
    errors = errors or {}
    stamp = (now or datetime.now(IST)).isoformat(timespec="seconds")
    lines = ["# NSE BOT data for the nse-fno-positioning skill", "",
             f"Written {stamp} by the NSE BOT dashboard. Read-only market data; no orders are placed.", ""]
    lines += _cash_section(cash)
    lines += _participants_section(participants, errors.get("participants"))
    lines += _cues_section(cues, errors.get("cues"))
    return "\n".join(lines)


def install_skill(project_root: Path, cash: Callable[[], dict], participants: Callable[[], dict],
                  cues: Callable[[], dict], home: Optional[Path] = None) -> Path:
    """Copy SKILL.md and write fresh references; returns the installed skill folder."""
    source = Path(project_root) / "tradingagents_skills" / SKILL_NAME / "SKILL.md"
    target = (home or skills_home()) / SKILL_NAME
    (target / "references").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target / "SKILL.md")

    errors, data = {}, {}
    for key, fetch in (("cash", cash), ("participants", participants), ("cues", cues)):
        try:
            data[key] = fetch()
        except Exception as exc:
            logger.info("TradingAgents skill data %s unavailable: %s", key, exc)
            errors[key], data[key] = f"{type(exc).__name__}: {exc}", None
    text = render_context(data["cash"], data["participants"], data["cues"], errors)
    tmp = target / "references" / "latest.md.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target / "references" / "latest.md")
    return target
