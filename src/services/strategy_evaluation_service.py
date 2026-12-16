# -*- coding: utf-8 -*-
"""Deterministic daily all-strategy screening experiment."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo
import inspect
import logging
import math
import threading
from typing import Any, Callable, Optional

from src.storage import DatabaseManager

logger = logging.getLogger(__name__)

STRATEGY_EVALUATION_ENGINE_VERSION = "strategy-eval-v1"
_COHORT_ENGINE_SUFFIX = {
    "preopen_previous_close": "pc",
    "opening_0945": "o945",
    "intraday_1000": "i1000",
}


_COHORT_LOCKS = {name: threading.Lock() for name in _COHORT_ENGINE_SUFFIX}


def late_preopen(run: dict, strategy: str) -> bool:
    """Stored timestamps are UTC. On partial reruns keep the original per-rule completion."""
    summary = run.get("summary") or {}
    if summary.get("cohort", "preopen_previous_close") != "preopen_previous_close":
        return False
    completed = (summary.get("completed_by_strategy") or {}).get(strategy)
    stamp = datetime.fromisoformat(completed) if completed else run.get("completed_at")
    if stamp is None:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp >= datetime.combine(run["selection_date"], time(9, 30), ZoneInfo("Asia/Shanghai"))


def strategy_display_names() -> dict[str, str]:
    from src.services.screening.config import Config
    from src.services.screening.strategy import load_all_strategies

    return {name: strategy.display_name
            for name, strategy in load_all_strategies(Config.from_env().strategies_dir).items()}


def low_vol_reservations(db: DatabaseManager, sessions: list[date]) -> dict[str, str]:
    """A scheduled signal reserves a slot until the close of its fifth following session."""
    from src.services.screening.selection import LOW_VOL_RULE

    active = {}
    for run in db.list_strategy_evaluation_runs(selection_dates=sessions):
        summary = run["summary"]
        if (run["status"] not in {"completed", "partial"} or run["market"] != "cn"
                or summary.get("cohort") != "preopen_previous_close"
                or LOW_VOL_RULE in (summary.get("failures") or {}) or late_preopen(run, LOW_VOL_RULE)):
            continue
        for pick in (summary.get("strategies") or {}).get(LOW_VOL_RULE, []):
            active.setdefault(pick["stock_code"], pick.get("industry") or "")
    return active


class StrategyEvaluationService:
    def __init__(
        self,
        *,
        db_manager: Optional[DatabaseManager] = None,
        strategy_loader: Optional[Callable[[], Any]] = None,
        snapshot_provider: Optional[Callable[[date], Any]] = None,
        screen_runner: Optional[Callable[..., Any]] = None,
        top_n: int = 5,
        benchmark_code: str = "000300",
    ) -> None:
        self.db = db_manager or DatabaseManager.get_instance()
        self.strategy_loader = strategy_loader or self._load_strategies
        self.snapshot_provider = snapshot_provider or self._load_snapshot
        self._builtin_runner = screen_runner is None
        self.screen_runner = screen_runner or self._screen
        self.top_n = max(1, min(int(top_n), 20))
        self.benchmark_code = benchmark_code.strip().upper()

    @staticmethod
    def _load_strategies() -> dict[str, str]:
        from src.services.screening.config import Config
        from src.services.screening.strategy import load_all_strategies

        strategies = load_all_strategies(Config.from_env().strategies_dir)
        return {
            name: item.evaluation_profile.cohort
            for name, item in strategies.items()
            if item.screening.enabled and "cn" in item.screening.market_scope
        }

    def _benchmark_entry(self) -> float | None:
        from data_provider.base import DataFetcherManager
        from src.services.screening.normalize import normalize_code
        from src.services.screening.source_guard import call_with_timeout

        try:
            rows = call_with_timeout(
                DataFetcherManager().get_main_indices, region="cn", require_realtime=True,
                timeout_sec=8, label="evaluation benchmark",
            )
            code = normalize_code(self.benchmark_code)
            for row in rows or []:
                if code and normalize_code(row.get("code")) == code:
                    value = float(row["current"])
                    if math.isfinite(value) and value > 0:
                        return value
        except Exception as exc:
            logger.warning("Realtime benchmark unavailable: %s", type(exc).__name__)
        return None

    @staticmethod
    def save_close(day: date) -> bool | None:
        from src.services.screening.config import Config, screening_runtime_env
        from src.services.screening.snapshot import save_verified_close

        with screening_runtime_env(Config.from_env().runtime_env):
            return save_verified_close(day)

    def _load_snapshot(self, selection_date: date, *, cohort: str = "preopen_previous_close"):
        from src.core.trading_calendar import resolve_historical_daily_bar_date
        from src.services.screening.config import Config, screening_runtime_env
        from src.services.screening.snapshot import fetch_snapshot_with_fallback
        from src.services.screening.strategy import list_strategies

        preopen = cohort == "preopen_previous_close"
        config = Config.from_env()
        required = sorted({
            field for strategy in list_strategies(config.strategies_dir)
            if strategy.evaluation_profile.get("cohort") == cohort and "cn" in strategy.market_scope
            for field in strategy.required_snapshot_fields
        })
        # An EOD snapshot or the last-good cache cannot stand in for an intraday signal.
        with screening_runtime_env(config.runtime_env):
            if preopen:
                from src.services.screening.selection import closing_snapshot

                previous = resolve_historical_daily_bar_date("cn", selection_date, "premarket")
                if previous is None:
                    raise ValueError("Previous trading session unavailable")
                frame = closing_snapshot(previous, required)
                frame.attrs.update(snapshot_mode="previous_close", bar_date=previous.isoformat())
            else:
                priority = [s for s in config.snapshot_source_priority if s not in {"tushare", "tencent_close"}]
                frame = fetch_snapshot_with_fallback(
                    priority, required_columns=required, required_snapshot_mode="realtime",
                )
                frame.attrs["benchmark_entry"] = self._benchmark_entry()
        return frame

    def _snapshot_for(self, selection_date: date, cohort: str) -> Any:
        parameters = inspect.signature(self.snapshot_provider).parameters.values()
        accepts_cohort = any(
            item.name == "cohort" or item.kind == inspect.Parameter.VAR_KEYWORD
            for item in parameters
        )
        if accepts_cohort:
            return self.snapshot_provider(selection_date, cohort=cohort)
        return self.snapshot_provider(selection_date)

    def _screen(self, strategy: str, **kwargs):
        from src.services.screening.config import Config
        from src.services.screening.pipeline import screen

        return screen(strategy, config=Config.from_env(), evaluation_db=self.db, **kwargs)

    @staticmethod
    def _pick_payload(item: Any, rank: int, strategy_version: str, weights: dict) -> dict[str, Any]:
        return {
            "stock_code": str(getattr(item, "code", "")),
            "stock_name": str(getattr(item, "name", "") or ""),
            "industry": str(getattr(item, "industry", "") or ""),
            "rank": rank,
            "screen_score": getattr(item, "screen_score", None),
            "final_score": getattr(item, "final_score", None),
            "strategy_version": strategy_version,
            "auction_price": getattr(item, "price", None),
            "risk_level": getattr(item, "risk_level", ""),
            "ranking_reason": getattr(item, "ranking_reason", ""),
            "board_heat_score": getattr(item, "board_heat_score", None),
            "pe_ratio": getattr(item, "pe_ratio", None),
            "pb_ratio": getattr(item, "pb_ratio", None),
            "factor_scores": dict(getattr(item, "factor_scores", None) or {}),
            "factor_weights": weights,
        }

    def run_daily(self, selection_date: date) -> dict[str, Any]:
        return self.run_cohort(selection_date, "preopen_previous_close")

    def record_notification_status(
        self,
        result: dict[str, Any],
        *,
        success: bool,
        error: str = "",
        queued: bool = False,
    ) -> dict[str, Any]:
        updated = dict(result)
        summary = dict(updated.get("summary") or {})
        notification = {"status": "queued" if queued else ("sent" if success else "failed")}
        if error:
            notification["error"] = str(error)
        summary["notification"] = notification
        updated["summary"] = summary
        self.db.upsert_strategy_evaluation_run(updated)
        return updated

    def run_cohort(self, selection_date: date, cohort: str) -> dict[str, Any]:
        # The scheduler and the manual endpoint can target the same batch concurrently.
        with _COHORT_LOCKS[cohort]:
            return self._run_cohort(selection_date, cohort)

    def _run_cohort(self, selection_date: date, cohort: str) -> dict[str, Any]:
        loaded = self.strategy_loader()
        if isinstance(loaded, dict):
            strategies = [name for name, item_cohort in loaded.items() if item_cohort == cohort]
        else:
            strategies = list(loaded) if cohort == "preopen_previous_close" else []
        engine_version = (
            f"{STRATEGY_EVALUATION_ENGINE_VERSION}-"
            f"{_COHORT_ENGINE_SUFFIX.get(cohort, 'custom')}"
        )
        run_id = f"strategy-eval-{selection_date.isoformat()}-{engine_version}"
        existing = getattr(self.db, "get_strategy_evaluation_run", lambda _: None)(run_id)
        preopen = cohort == "preopen_previous_close"
        if existing and (existing.get("status") == "completed"
                         or (not preopen and existing.get("status") == "partial")):
            # Never mix two different intraday entry snapshots.
            return {**existing, "cohort": cohort}
        prior = (existing or {}).get("summary") or {}
        from src.services.screening.selection import InsufficientCoverage

        results = dict(prior.get("strategies") or {})
        coverage = dict(prior.get("coverage") or {})
        pauses = dict(prior.get("pauses") or {})
        completed_by_strategy = dict(prior.get("completed_by_strategy") or {})
        if existing and existing.get("completed_at"):
            for name in results:
                completed_by_strategy.setdefault(name, existing["completed_at"].isoformat())
        strategies = list(dict.fromkeys([*strategies, *results]))
        completed = len(results)
        top_n = existing["top_n"] if results else self.top_n
        benchmark = existing["benchmark_code"] if results else self.benchmark_code
        self.db.upsert_strategy_evaluation_run({
            "run_id": run_id, "market": "cn", "selection_date": selection_date,
            "status": "running", "engine_version": engine_version,
            "top_n": top_n, "benchmark_code": benchmark,
            "strategy_count": len(strategies), "completed_strategy_count": completed,
            "snapshot_mode": "previous_close" if preopen else "realtime",
            "summary": {**prior, "cohort": cohort},
        })
        failures: dict[str, str] = {}
        pending = [name for name in strategies if name not in results]
        stock_strategies = [name for name in pending if name != "etf_rotation"]
        options = {}
        if preopen and self._builtin_runner:
            from src.core.trading_calendar import resolve_historical_daily_bar_date

            session = resolve_historical_daily_bar_date("cn", selection_date, "premarket")
            if session is None:
                failures = dict.fromkeys(pending, "calendar_unavailable")
                pending = stock_strategies = []
            else:
                options.update(signal_date=session, batch_cache={})
        snapshot = None
        try:
            if stock_strategies:
                snapshot = self._snapshot_for(selection_date, cohort)
        except Exception as exc:
            logger.warning("Cohort snapshot unavailable for %s: %s", cohort, type(exc).__name__)
            failures = dict.fromkeys(stock_strategies, "snapshot_unavailable")
        attrs = getattr(snapshot, "attrs", {})
        regime = prior.get("market_regime", "unknown")
        if snapshot is not None and "change_pct" in snapshot:
            import pandas as pd
            changes = pd.to_numeric(snapshot["change_pct"], errors="coerce").dropna()
            if len(changes):
                median = changes.median()
                regime = "up" if median > 0.5 else "down" if median < -0.5 else "neutral"
        for strategy in pending:
            if strategy in failures:
                continue
            try:
                raw = self.screen_runner(
                    strategy,
                    market="cn",
                    max_output=top_n,
                    use_llm=False,
                    post_analyzers=["scorecard"],
                    selection_seed="",
                    snapshot_df=snapshot,
                    allow_snapshot_mode_override=True,
                    **options,
                )
                total = getattr(raw, "daily_requested_count", 0)
                if getattr(raw, "pause_reason", ""):
                    pauses[strategy] = raw.pause_reason
                if total:
                    coverage[strategy] = {"valid": raw.daily_enrich_count, "total": total}
                version = str(getattr(raw, "strategy_version", "") or "")
                weights = getattr(raw, "effective_factor_weights", None) or {}
                picks = [
                    self._pick_payload(item, rank, version, weights)
                    for rank, item in enumerate(list(getattr(raw, "picks", []))[:top_n], start=1)
                ]
                self.db.replace_strategy_evaluation_picks(run_id, strategy, picks)
                results[strategy] = [
                    {k: v for k, v in pick.items() if k not in ("factor_scores", "factor_weights")}
                    for pick in picks
                ]
                completed += 1
                completed_by_strategy[strategy] = datetime.now(timezone.utc).isoformat()
            except InsufficientCoverage as exc:
                coverage[strategy] = {"valid": exc.valid, "total": exc.total}
                failures[strategy] = "insufficient_coverage"
            except Exception as exc:  # noqa: BLE001 - one strategy must not stop the batch.
                failures[strategy] = type(exc).__name__
                logger.warning("Strategy %s failed: %s", strategy, type(exc).__name__)
        failed = len(failures)
        status = "completed" if failed == 0 else ("partial" if completed else "failed")
        payload = {
            "run_id": run_id, "market": "cn", "selection_date": selection_date,
            "status": status, "engine_version": engine_version,
            "top_n": top_n, "benchmark_code": benchmark,
            "strategy_count": len(strategies), "completed_strategy_count": completed,
            "failed_strategy_count": failed, "completed_at": datetime.utcnow(),
            "cohort": cohort,
            "snapshot_mode": "previous_close" if cohort == "preopen_previous_close" else "realtime",
            "summary": {
                "cohort": cohort, "strategies": results, "failures": failures,
                "market_regime": regime, "pauses": pauses,
                "coverage": coverage, "completed_by_strategy": completed_by_strategy,
                "snapshot_source": attrs.get("snapshot_source") or prior.get("snapshot_source"),
                "benchmark_entry": attrs.get("benchmark_entry"),
            },
        }
        self.db.upsert_strategy_evaluation_run(payload)
        return payload
