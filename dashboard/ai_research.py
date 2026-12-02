"""Optional adapter from the dashboard's Fyers history to AI Strategy Agents."""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import sys
import tempfile
import threading
import uuid
from pathlib import Path

from storage.research_run_store import ResearchRunStore

logger = logging.getLogger(__name__)

_INTERVALS = {
    "1minute": ("1m", 1),
    "3minute": ("3m", 3),
    "5minute": ("5m", 5),
    "15minute": ("15m", 15),
    "30minute": ("30m", 30),
    "60minute": ("1h", 60),
    "day": ("1d", 0),
}
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._:!\-]{0,39}$")
_PROVIDER = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_MODEL = re.compile(r"^[a-zA-Z0-9._:/-]{1,120}$")
_PROVIDERS = frozenset({
    "offline", "gemini", "openai", "anthropic", "openrouter", "vercel", "groq",
    "deepseek", "xai", "together", "mistral", "ollama", "lmstudio", "custom",
})
_BENCHMARKS = {
    "NIFTY50": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
}


class AIResearchError(ValueError):
    pass


class AIResearchUnavailable(RuntimeError):
    pass


class AIResearchRunner:
    def __init__(self, history_fetch, project_root: str | Path):
        self._history_fetch = history_fetch
        self.project_root = Path(project_root).resolve()
        self._jobs: dict[str, dict] = {}
        self._lock = threading.RLock()
        self._saved_runs: ResearchRunStore | None = None
        self._saved_runs_lock = threading.Lock()

    @staticmethod
    def validate_request(body: dict) -> dict:
        if not isinstance(body, dict):
            raise AIResearchError("Request body must be a JSON object")
        raw_symbols = body.get("symbols", "")
        if isinstance(raw_symbols, str):
            symbols = [part.strip().upper() for part in raw_symbols.split(",") if part.strip()]
        elif isinstance(raw_symbols, list) and all(isinstance(item, str) for item in raw_symbols):
            symbols = [item.strip().upper() for item in raw_symbols if item.strip()]
        else:
            raise AIResearchError("symbols must be a comma-separated string or an array of strings")
        if not symbols or len(symbols) > 5 or len(set(symbols)) != len(symbols):
            raise AIResearchError("Choose 1 to 5 unique symbols")
        if any(not _SYMBOL.fullmatch(symbol) for symbol in symbols):
            raise AIResearchError("Symbols may contain letters, numbers, dot, colon, underscore, dash, or !")
        aliases = [re.sub(r"[^A-Z0-9._-]", "_", symbol) for symbol in symbols]
        if len(set(aliases)) != len(aliases):
            raise AIResearchError("Symbols must map to unique safe data-file names")

        interval = str(body.get("interval") or "5minute")
        if interval not in _INTERVALS:
            raise AIResearchError(f"Unsupported Fyers interval: {interval}")
        try:
            days = int(body.get("days", 30))
            generations = int(body.get("generations", 1))
            fee_bps = float(body.get("fee_bps", 5))
            slippage_bps = float(body.get("slippage_bps", 5))
        except (TypeError, ValueError):
            raise AIResearchError("days, generations, fee_bps, and slippage_bps must be numbers") from None
        if not 1 <= days <= 365:
            raise AIResearchError("days must be from 1 to 365")
        if not 1 <= generations <= 3:
            raise AIResearchError("generations must be from 1 to 3")
        if not 0 <= fee_bps <= 500 or not 0 <= slippage_bps <= 500:
            raise AIResearchError("fee_bps and slippage_bps must be from 0 to 500")

        provider = str(body.get("provider") or "offline").strip().lower()
        if not _PROVIDER.fullmatch(provider) or provider not in _PROVIDERS:
            raise AIResearchError(f"Unknown provider. Choose one of: {', '.join(sorted(_PROVIDERS))}")
        benchmark = str(body.get("benchmark") or "NIFTY50").strip().upper()
        if benchmark not in {"NONE", *_BENCHMARKS}:
            raise AIResearchError(f"Unknown benchmark. Choose one of: NONE, {', '.join(_BENCHMARKS)}")
        model = body.get("model")
        if model is not None:
            model = str(model).strip()
            if not model or not _MODEL.fullmatch(model):
                raise AIResearchError("model may contain letters, numbers, dot, underscore, colon, slash, or dash")
        return {
            "symbols": symbols,
            "interval": interval,
            "days": days,
            "generations": generations,
            "fee_bps": fee_bps,
            "slippage_bps": slippage_bps,
            "provider": provider,
            "model": model,
            "benchmark": benchmark,
        }

    def _run_store(self) -> ResearchRunStore:
        with self._saved_runs_lock:
            if self._saved_runs is None:
                self._saved_runs = ResearchRunStore(self.project_root / ".atsa" / "research_history.sqlite3")
            return self._saved_runs

    def list_saved_runs(self) -> list[dict]:
        return self._run_store().list()

    def get_saved_run(self, run_id: int) -> dict | None:
        return self._run_store().get(run_id)

    @staticmethod
    def _frame_period(frame, symbol: str) -> tuple:
        if frame is None or frame.empty or "close" not in frame:
            raise AIResearchError(f"No close prices are available for {symbol}")
        closes = frame["close"].dropna()
        if len(closes) < 2:
            raise AIResearchError(f"At least two close prices are required for {symbol}")
        return closes

    def _benchmark_returns(self, benchmark: str, interval: str, days: int, frames: dict) -> dict:
        if benchmark == "NONE":
            return {}
        benchmark_symbol = _BENCHMARKS[benchmark]
        try:
            benchmark_frame = self._history_fetch(benchmark_symbol, interval, days)
        except Exception as exc:
            raise AIResearchError(f"Could not fetch {benchmark} benchmark history: {exc}") from exc
        benchmark_closes = self._frame_period(benchmark_frame, benchmark_symbol)
        out = {}
        for symbol, stock_frame in frames.items():
            stock_closes = self._frame_period(stock_frame, symbol)
            start, end = stock_closes.index[0], stock_closes.index[-1]
            try:
                window = benchmark_closes[(benchmark_closes.index >= start) & (benchmark_closes.index <= end)]
            except TypeError as exc:
                raise AIResearchError("Benchmark and symbol candle timestamps use incompatible time zones.") from exc
            if len(window) < 2:
                raise AIResearchError(f"Not enough overlapping {benchmark} benchmark candles for {symbol}.")
            start_close, end_close = float(window.iloc[0]), float(window.iloc[-1])
            benchmark_start, benchmark_end = window.index[0], window.index[-1]
            out[symbol] = {
                "symbol": benchmark_symbol,
                "return_pct": round((end_close / start_close - 1) * 100, 4),
                "start": benchmark_start.isoformat() if hasattr(benchmark_start, "isoformat") else str(benchmark_start),
                "end": benchmark_end.isoformat() if hasattr(benchmark_end, "isoformat") else str(benchmark_end),
            }
        return out

    @staticmethod
    def _candidate_results(cycle, alias_map: dict) -> tuple[list[dict], list[dict], dict, int]:
        evaluations = [evaluation for symbol_result in cycle.symbols for evaluation in symbol_result.evaluations]

        def candidate_dict(evaluation):
            candidate = evaluation.to_dict()
            candidate["symbol"] = alias_map.get(candidate.get("symbol"), candidate.get("symbol"))
            return candidate

        winners = [candidate_dict(evaluation) for evaluation in cycle.distinct_winners[:50]]
        failed_evaluations = [evaluation for evaluation in evaluations if not evaluation.passed]
        failed_evaluations.sort(key=lambda evaluation: evaluation.score, reverse=True)
        failed = [candidate_dict(evaluation) for evaluation in failed_evaluations[:50]]
        failures = {}
        for evaluation in failed_evaluations:
            if evaluation.error:
                failures["error"] = failures.get("error", 0) + 1
            for check, passed in evaluation.checks.items():
                if not passed:
                    failures[check] = failures.get(check, 0) + 1
        return winners, failed, failures, len(failed_evaluations)

    def _load_modules(self):
        source = self.project_root / "third_party" / "ai-trading-strategy-agents" / "src"
        if not source.is_dir():
            raise AIResearchUnavailable("Vendored AI Strategy Agents source is missing")
        source_text = str(source)
        if source_text not in sys.path:
            sys.path.insert(0, source_text)
        try:
            from atsa.config import Settings
            from atsa.pipeline import Pipeline
        except ImportError as exc:
            raise AIResearchUnavailable(
                "AI research dependencies are not installed. Run `python -m pip install -r requirements-research.txt`."
            ) from exc
        return Settings, Pipeline

    def start(self, body: dict) -> dict:
        params = self.validate_request(body)
        self._load_modules()
        with self._lock:
            if any(job["status"] == "running" for job in self._jobs.values()):
                raise AIResearchError("An AI research run is already in progress")
            job_id = uuid.uuid4().hex[:12]
            job = {"id": job_id, "status": "running", "stage": "Starting", "params": params}
            self._jobs[job_id] = job
            for old_id in list(self._jobs)[:-20]:
                self._jobs.pop(old_id, None)
        threading.Thread(target=self._run, args=(job_id, params), daemon=True, name=f"ai-research-{job_id}").start()
        return {"id": job_id}

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job is not None else None

    def _update(self, job_id: str, **values) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(values)

    def _run(self, job_id: str, params: dict) -> None:
        try:
            Settings, Pipeline = self._load_modules()
            interval, minutes = _INTERVALS[params["interval"]]
            safe_symbols = [re.sub(r"[^A-Z0-9._-]", "_", symbol) for symbol in params["symbols"]]
            settings = Settings()
            settings.llm.provider = params["provider"]
            settings.llm.model = params["model"]
            settings.data.source = "csv"
            settings.data.symbols = safe_symbols
            settings.data.interval = interval
            settings.data.periods_per_year = 252.0 if minutes == 0 else 252.0 * 375.0 / minutes
            settings.swarm.generations = params["generations"]
            settings.swarm.concurrency = min(settings.swarm.concurrency, 4)
            settings.runtime.workers = min(4, os.cpu_count() or 1)
            settings.runtime.parallel_symbols = 1
            settings.runtime.db_path = str(self.project_root / ".atsa" / "research.db")
            settings.runtime.reports_dir = str(self.project_root / ".atsa" / "reports")
            settings.backtest.fee_bps = params["fee_bps"]
            settings.backtest.slippage_bps = params["slippage_bps"]

            with tempfile.TemporaryDirectory(prefix="nse-ai-research-") as data_dir:
                settings.data.path = data_dir
                self._update(job_id, stage="Fetching Fyers history")
                stock_frames = {}
                periods = {}
                for original, safe in zip(params["symbols"], safe_symbols):
                    frame = self._history_fetch(original, params["interval"], params["days"])
                    if frame is None or frame.empty:
                        raise AIResearchError(f"Fyers returned no candles for {original}")
                    if len(frame) < 250:
                        raise AIResearchError(
                            f"Only {len(frame)} candles available for {original}; at least 250 are needed for validation"
                        )
                    frame.to_csv(Path(data_dir) / f"{safe}.csv", index=True)
                    closes = self._frame_period(frame, original)
                    stock_frames[original] = frame
                    periods[original] = {
                        "start": closes.index[0].isoformat() if hasattr(closes.index[0], "isoformat") else str(closes.index[0]),
                        "end": closes.index[-1].isoformat() if hasattr(closes.index[-1], "isoformat") else str(closes.index[-1]),
                        "bars": len(closes),
                    }

                async def run_cycle():
                    pipeline = Pipeline(settings, quiet=True)
                    try:
                        return await pipeline.run_cycle()
                    finally:
                        pipeline.close()

                benchmark_returns = self._benchmark_returns(
                    params["benchmark"], params["interval"], params["days"], stock_frames
                )
                self._update(job_id, stage="Researching and applying robustness gates")
                cycle = asyncio.run(run_cycle())
                alias_map = dict(zip(safe_symbols, params["symbols"]))
                winners, failed, failure_summary, failed_count = self._candidate_results(cycle, alias_map)
                result = {
                    "run_id": cycle.run_id,
                    "seconds": round(cycle.seconds, 2),
                    "tested": cycle.tested,
                    "winner_count": len(cycle.distinct_winners),
                    "passed_count": len(cycle.winners),
                    "failed_count": failed_count,
                    "winners": winners,
                    "failed_candidates": failed,
                    "failure_summary": failure_summary,
                    "benchmark_returns": benchmark_returns,
                    "periods": periods,
                    "report_md": Path(cycle.report_md).name if cycle.report_md else None,
                    "report_json": Path(cycle.report_json).name if cycle.report_json else None,
                    "message": "Analysis only: research results are not signals or orders.",
                }
                result["saved_id"] = self._run_store().save(job_id, params, result)
                self._update(job_id, status="done", stage="Complete", result=result)
        except Exception as exc:
            logger.exception("AI research job %s failed", job_id)
            self._update(job_id, status="error", stage="Failed", error=str(exc))

    @property
    def reports_dir(self) -> Path:
        return self.project_root / ".atsa" / "reports"

    def list_reports(self) -> list[dict]:
        if not self.reports_dir.is_dir():
            return []
        allowed = re.compile(r"^(?:run_\d{4,}\.md|winners_latest\.json|winners_run_\d{4,}\.json)$")
        return [
            {"name": path.name, "modified": path.stat().st_mtime}
            for path in sorted(self.reports_dir.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
            if path.is_file() and allowed.fullmatch(path.name)
        ]

    def report_path(self, name: str) -> Path | None:
        if not isinstance(name, str) or not re.fullmatch(
            r"(?:run_\d{4,}\.md|winners_latest\.json|winners_run_\d{4,}\.json)", name
        ):
            return None
        path = self.reports_dir / name
        return path if path.is_file() else None
