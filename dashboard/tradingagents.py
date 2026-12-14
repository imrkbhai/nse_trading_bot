"""Optional read-only bridge to the vendored TradingAgents research CLI."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


_ANALYSIS_TYPES = {
    "full": "Full research team: combine relevant company, macro, quantitative, and risk analysis.",
    "company": "Company research: business, financial statements, filings, estimates, ownership, peers, and news.",
    "earnings": "Earnings review or preview: reported results, year-over-year changes, guidance, and key risks.",
    "valuation": "Valuation: intrinsic value, comparable companies, and explicit bull, base, and bear assumptions.",
    "market": "Market and macro research: recent moves, economic drivers, sectors, and cross-asset context.",
    "quant": "Quantitative and technical research: returns, trend, volatility, drawdowns, correlation, and indicators.",
    "portfolio": "Portfolio and risk review: concentration, diversification, downside scenarios, and position sizing context.",
    "thesis": "Thesis review: strongest contrary evidence, downside catalysts, and conditions that would invalidate the thesis.",
    "fno": ("NSE F&O positioning: load the nse-fno-positioning skill and read its references/latest.md (FII/DII cash "
            "flows, participant-wise F&O open interest and global cues written by the NSE BOT dashboard) to give a dated, "
            "sourced next-session bias for NIFTY/BANKNIFTY."),
}
_SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
_MAX_QUESTION_LENGTH = 3000
_MAX_ERROR_LENGTH = 1200
_RUN_TIMEOUT_SECONDS = 300


class TradingAgentsError(ValueError):
    """The submitted analysis request is invalid or conflicts with another run."""


class TradingAgentsUnavailable(RuntimeError):
    """The local TradingAgents CLI is not built or Node.js is unavailable."""


class TradingAgentsBusy(TradingAgentsError):
    """Another research run is already using the local research worker."""


class TradingAgentsRunner:
    def __init__(self, project_root: str | Path, before_run=None):
        self.project_root = Path(project_root).resolve()
        self.package_root = self.project_root / "third_party" / "tradingagents"
        self.cli_path = self.package_root / "dist" / "cli" / "main.js"
        # Optional hook run before each CLI call (refreshes the dashboard's skill data); failures don't stop the run.
        self._before_run = before_run
        self._jobs: dict[str, dict] = {}
        self._lock = threading.RLock()

    def status(self) -> dict:
        node = shutil.which("node")
        available = bool(node and self.cli_path.is_file())
        if not node:
            message = "Node.js 22 or later was not found on PATH."
        elif not self.cli_path.is_file():
            message = "TradingAgents is vendored but not built. Run npm ci and npm run build in third_party\\tradingagents."
        else:
            message = "TradingAgents is ready. Configure a model and data provider before running research."
        return {
            "available": available,
            "engine": "TradingAgents 1.0.2",
            "license": "Apache-2.0",
            "message": message,
            "analysis_types": [{"id": key, "label": key.replace("_", " ").title()}
                               for key in _ANALYSIS_TYPES],
        }

    @staticmethod
    def validate_request(body: object) -> tuple[str, str, str]:
        if not isinstance(body, dict):
            raise TradingAgentsError("Request body must be a JSON object.")
        analysis_type = str(body.get("analysis_type") or "full").strip().lower()
        if analysis_type not in _ANALYSIS_TYPES:
            raise TradingAgentsError(
                f"Unknown analysis type. Choose one of: {', '.join(_ANALYSIS_TYPES)}."
            )
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise TradingAgentsError("Enter a research question.")
        question = question.strip()
        if len(question) > _MAX_QUESTION_LENGTH:
            raise TradingAgentsError(f"Research questions must be {_MAX_QUESTION_LENGTH} characters or fewer.")
        prompt = (
            f"Research focus: {_ANALYSIS_TYPES[analysis_type]}\n"
            "Use the relevant specialist agents, skills, and available data tools. Cite sources for factual "
            "claims, state the period and data limitations, and say plainly when information is unavailable. "
            "Separate sourced facts from calculations and inferences. This is research only: do not place "
            "orders or present conclusions as guaranteed investment advice.\n\n"
            f"User's research request:\n{question}"
        )
        return analysis_type, question, prompt

    def start(self, body: object) -> dict:
        analysis_type, question, prompt = self.validate_request(body)
        status = self.status()
        if not status["available"]:
            raise TradingAgentsUnavailable(status["message"])

        with self._lock:
            if any(job["status"] in {"queued", "running"} for job in self._jobs.values()):
                raise TradingAgentsBusy("A TradingAgents research run is already in progress.")
            run_id = uuid.uuid4().hex[:12]
            self._jobs[run_id] = {
                "id": run_id,
                "status": "queued",
                "analysis_type": analysis_type,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            for old_id in list(self._jobs)[:-10]:
                self._jobs.pop(old_id, None)
        threading.Thread(
            target=self._run,
            args=(run_id, prompt),
            daemon=True,
            name=f"tradingagents-{run_id}",
        ).start()
        return {"id": run_id}

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(run_id)
            return dict(job) if job is not None else None

    def _run(self, run_id: str, prompt: str) -> None:
        self._update(run_id, status="running")
        node = shutil.which("node")
        if not node:
            self._update(run_id, status="failed", error="Node.js 22 or later was not found on PATH.")
            return
        if self._before_run is not None:
            try:
                self._before_run()
            except Exception as exc:
                logger.warning("TradingAgents pre-run hook failed: %s", exc)
        try:
            result = subprocess.run(
                [node, str(self.cli_path), "--prompt", prompt, "--json"],
                cwd=self.package_root,
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_RUN_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._update(
                run_id,
                status="failed",
                error=f"Research exceeded the {_RUN_TIMEOUT_SECONDS}-second time limit. Try a narrower question.",
            )
            return
        except OSError as exc:
            self._update(run_id, status="failed", error=f"Could not start TradingAgents: {self._redact(str(exc))}")
            return

        completed = None
        failed = None
        for line in result.stdout.splitlines():
            try:
                envelope = json.loads(line)
            except json.JSONDecodeError:
                continue
            event = envelope.get("event") if isinstance(envelope, dict) else None
            if isinstance(event, dict) and event.get("type") == "turn.completed":
                completed = event
            elif isinstance(event, dict) and event.get("type") in ("turn.failed", "agent.failed"):
                err = event.get("error")
                failed = err.get("message") if isinstance(err, dict) else str(err or "")

        if completed is None or result.returncode not in (0, 3):
            detail = self._redact((failed or "").strip() or result.stderr.strip())
            error = f"TradingAgents could not answer: {detail[:_MAX_ERROR_LENGTH]}" if detail else (
                f"TradingAgents exited with status {result.returncode} without a completed research answer."
            )
            self._update(run_id, status="failed", error=error)
            return

        self._update(
            run_id,
            status="completed",
            answer=str(completed.get("answer") or ""),
            sources=completed.get("sources") if isinstance(completed.get("sources"), list) else [],
            notice=("TradingAgents reached a configured limit; the answer may be partial."
                    if result.returncode == 3 else None),
            completed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def _redact(self, text: str) -> str:
        for name, value in os.environ.items():
            if value and any(marker in name.upper() for marker in _SECRET_ENV_MARKERS):
                text = text.replace(value, "[redacted]")
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)

    def _update(self, run_id: str, **fields) -> None:
        with self._lock:
            job = self._jobs.get(run_id)
            if job is not None:
                job.update(fields)
