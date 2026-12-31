# -*- coding: utf-8 -*-
"""Forward-return evaluation and leaderboard aggregation for strategy picks."""
from __future__ import annotations

import heapq
import logging
import math
import os
from collections import defaultdict
from datetime import date, datetime
from statistics import mean, stdev
from typing import Any, Callable, Optional

import pandas as pd

from src.services.strategy_evaluation_service import late_preopen, strategy_display_names
from src.services.screening.daily import sector_entry_price
from src.services.screening.selection import delayed_sector_entry, sector_gap_blocked
from src.storage import DatabaseManager

logger = logging.getLogger(__name__)
OUTCOME_ENGINE_VERSION = "strategy-outcome-v2"
_PREOPEN = "preopen_previous_close"


def _price(value: Any) -> float:
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Invalid evaluation price")
    return price


def _cohort(run: dict) -> str:
    return (run.get("summary") or {}).get("cohort") or _PREOPEN


def _version(cohort: str) -> str:
    # Opening prices remained comparable. Keep immutable preopen results in place.
    return "strategy-outcome-v1" if cohort == _PREOPEN else OUTCOME_ENGINE_VERSION


def _evaluate(stock, benchmark, start, target, signal):
    entry = stock.loc[start]
    end = stock.loc[target]
    if signal is None:
        entry_price = _price(entry["open"])
        benchmark_entry = _price(benchmark.loc[start, "open"])
        lows = stock.loc[start:target, "low"].tolist()
    else:
        entry_price, benchmark_entry = signal
        # The day's low may predate the signal. Only its close is observable afterwards.
        lows = [entry["close"], *stock.loc[start:target, "low"].iloc[1:]]
    if entry.get("vol") == 0 or end.get("vol") == 0:
        return {"status": "unable", "reason_code": "no_trading_volume"}
    close = _price(end["close"])
    index_close = _price(benchmark.loc[target, "close"])
    low = min(_price(value) for value in lows)
    stock_return = round((close / entry_price - 1) * 100, 4)
    index_return = round((index_close / benchmark_entry - 1) * 100, 4)
    return {
        "status": "evaluated", "entry_trade_date": start, "target_trade_date": target,
        "entry_open": entry_price, "target_close": close, "min_low": low,
        "benchmark_entry_open": benchmark_entry, "benchmark_target_close": index_close,
        "stock_return_pct": stock_return, "benchmark_return_pct": index_return,
        "excess_return_pct": round(stock_return - index_return, 4),
        "max_adverse_excursion_pct": round(max(0, 1 - low / entry_price) * 100, 4),
        "evaluated_at": datetime.utcnow(), "reason_code": None,
    }


def _factor_comparison(complete: list) -> dict:
    """Walk forward within the displayed window, using only earlier matured labels."""
    history = defaultdict(list)
    differences = []
    latest = []
    for day, pairs in complete:
        if len(pairs) < 3:
            continue
        pairs = sorted(pairs, key=lambda pair: pair[0]["rank"])
        snapshots = [pick.get("selection_snapshot") or {} for pick, _ in pairs]
        weights = snapshots[0].get("factor_weights")
        version = pairs[0][0].get("strategy_version")
        if not weights or any(pick.get("strategy_version") != version for pick, _ in pairs):
            continue
        if any(s.get("factor_weights") != weights or not weights.keys() <= s.get("factor_scores", {}).keys()
               for s in snapshots):
            continue
        factors = pd.DataFrame([s["factor_scores"] for s in snapshots])[list(weights)]
        returns = pd.Series([row["excess_return_pct"] for _, row in pairs])
        records = history[version, tuple(sorted(weights.items()))]
        prior = [ic for maturity, ic in records if maturity < day]
        latest = []
        multipliers = {}
        for factor in weights:
            values = [ic[factor] for ic in prior if factor in ic]
            if weights[factor] <= 0 or len(values) < 10:
                continue
            deviation = stdev(values)
            if deviation < 1e-8:
                continue
            icir = mean(values) / deviation
            latest.append({"factor": factor, "ic": round(mean(values), 4),
                           "icir": round(icir, 4), "days": len(values)})
            multipliers[factor] = 1 + 0.2 * max(-1, min(1, icir))
        if multipliers:
            adjusted = pd.Series({key: weight * multipliers.get(key, 1) for key, weight in weights.items()})
            delta = adjusted / adjusted.sum() - pd.Series(weights)
            scores = pd.Series([pick["final_score"] for pick, _ in pairs]) + factors.dot(delta)
            differences.append(float(returns.iloc[scores.idxmax()] - returns.iloc[0]))
        maturity = pairs[0][1].get("target_trade_date")
        if maturity and returns.nunique() > 1:
            ranks = factors.rank()
            ic = ranks.loc[:, ranks.nunique() > 1].corrwith(returns.rank()).dropna()
            records.append((maturity, ic.to_dict()))
    return {
        "comparison_days": len(differences),
        "top_pick_delta_pct": round(mean(differences), 4) if differences else None,
        "factors": latest,
    }


def simulate_account(complete, capital: int, horizon: int, cost_bps: int) -> dict | None:
    """Replay fully priced batches. A sale at close cannot fund an earlier entry that day."""
    cash = peak = float(capital)
    drawdown = 0.0
    fee = cost_bps / 20000
    pending = []
    filled = skipped = 0

    def settle(before=None):
        nonlocal cash, peak, drawdown
        while pending and (before is None or pending[0][0] < before):
            day = pending[0][0]
            while pending and pending[0][0] == day:
                _, _, proceeds = heapq.heappop(pending)
                cash += proceeds
            # Open positions remain at acquisition cost until the exit close.
            equity = cash + sum(cost for _, cost, _ in pending)
            peak = max(peak, equity)
            drawdown = max(drawdown, 100 * (1 - equity / peak))

    for day, pairs in complete:
        settle(day)
        budget = min(cash, capital / (horizon + 1)) / len(pairs)
        for _, row in pairs:
            entry, close, target = row.get("entry_open"), row.get("target_close"), row.get("target_trade_date")
            if not entry or not close or not target or target <= day:
                return None
            qty = int(budget / (entry * (1 + fee)) // 100) * 100
            if not qty:
                skipped += 1
                continue
            cost = qty * entry * (1 + fee)
            cash -= cost
            heapq.heappush(pending, (target, cost, qty * close * (1 - fee)))
            filled += 1
    settle()
    if not complete:
        return None
    return {"return_pct": round((cash / capital - 1) * 100, 4), "ending_equity": round(cash, 2),
            "max_drawdown_pct": round(drawdown, 4), "filled": filled, "skipped": skipped}


class StrategyOutcomeService:
    def __init__(self, *, db_manager: Optional[DatabaseManager] = None,
                 bar_provider: Optional[Callable[..., pd.DataFrame]] = None,
                 trade_days_provider: Optional[Callable[[date, int], list[date]]] = None,
                 cost_bps: int = 15, capital: int = 100000) -> None:
        self.db = db_manager or DatabaseManager.get_instance()
        self.bar_provider = bar_provider or self._market_bars
        self.trade_days_provider = trade_days_provider or self._trade_days
        self.cost_bps = cost_bps
        self.capital = capital
        self.overdue = 0

    @staticmethod
    def _trade_days(start: date, count: int) -> list[date]:
        from src.core.trading_calendar import exchange_calendar

        cal = exchange_calendar("XSHG")
        # Never substitute weekdays when an exchange holiday or calendar boundary intervenes.
        sessions = cal.sessions[cal.sessions.searchsorted(pd.Timestamp(start, tz=cal.sessions.tz)):]
        return [item.date() for item in sessions[:count]]

    @staticmethod
    def _tushare_bars(code: str, start: date, end: date, *, is_index: bool = False) -> pd.DataFrame:
        from src.config import setup_env
        from src.services.screening.daily import _to_tushare_code
        from src.services.screening.snapshot import _configure_tushare_client
        from data_provider.base import _is_etf_code

        setup_env()
        token = os.getenv("TUSHARE_TOKEN", "").strip() or os.getenv("TUSHARE_API_TOKEN", "").strip()
        if not token:
            return pd.DataFrame()
        import tushare as ts

        pro = ts.pro_api(token)
        _configure_tushare_client(pro, token=token)
        if is_index:
            code = code.upper()
            if code.startswith(("SH", "SZ")):
                ts_code = f"{code[2:]}.{code[:2]}"
            else:
                ts_code = code if "." in code else code + (".SZ" if code.startswith("399") else ".SH")
        else:
            ts_code = _to_tushare_code(code)
        query = pro.index_daily if is_index else (pro.fund_daily if _is_etf_code(code) else pro.daily)
        frame = query(ts_code=ts_code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
        if frame is None or frame.empty:
            return pd.DataFrame()
        frame = frame.rename(columns={"trade_date": "date"}).copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        return frame

    @classmethod
    def _market_bars(cls, code: str, start: date, end: date, *, is_index: bool = False) -> pd.DataFrame:
        from src.core.trading_calendar import get_market_now
        from src.services.screening.daily import _fetch_daily_sina
        from src.services.screening.source_guard import call_with_timeout

        expected = {day for day in cls._trade_days(start, (end - start).days + 1) if day <= end}
        primary = pd.DataFrame()
        try:
            primary = call_with_timeout(
                cls._tushare_bars, code, start, end, is_index=is_index, timeout_sec=8, label="evaluation daily",
            )
            if not primary.empty and expected.issubset(primary.date):
                return primary
        except Exception as exc:
            logger.warning("Tushare evaluation data unavailable for %s: %s", code, type(exc).__name__)
        # Both providers use unadjusted prices. Never splice bars from different sources.
        try:
            lookback = max(30, (get_market_now("cn").date() - start).days + 1)
            fallback = _fetch_daily_sina(code, lookback_days=lookback, is_index=is_index).rename(columns={"volume": "vol"})
            fallback["date"] = pd.to_datetime(fallback["date"]).dt.date
            fallback = fallback[fallback.date.isin(expected)]
            if len(fallback) > len(primary):
                return fallback
        except Exception as exc:
            logger.warning("Sina evaluation data unavailable for %s: %s", code, type(exc).__name__)
        return primary

    def _bars(self, code, start, end, *, is_index):
        try:
            frame = self.bar_provider(code, start, end, is_index=is_index)
            if frame is not None and not frame.empty:
                if frame["date"].duplicated().any():
                    raise ValueError("Ambiguous daily bars")
                return frame.set_index("date").sort_index()
        except Exception as exc:
            logger.warning("Evaluation bars unavailable for %s: %s", code, type(exc).__name__)
        return pd.DataFrame()

    def run_due(self, as_of_date: date, *, horizons: list[int] | None = None) -> dict[str, Any]:
        self.overdue = 0
        requested = sorted(set(horizons or [1, 3, 5]))
        counts = {"evaluated": 0, "pending": 0, "unable": 0}
        runs = [r for r in self.db.list_strategy_evaluation_runs(limit=365)
                if r.get("status") not in ("running", "failed")]
        run_ids = {r["run_id"] for r in runs}
        terminal = {
            (row["pick_id"], row["horizon"], row.get("engine_version"))
            for row in self.db.list_strategy_evaluation_outcomes(run_ids=run_ids)
            if row["status"] in ("evaluated", "unable")
        }
        batches = defaultdict(list)
        for pick in self.db.list_strategy_evaluation_picks(run_ids=run_ids):
            batches[pick["run_id"]].append(pick)
        for run in runs:
            start = run["selection_date"]
            cohort = _cohort(run)
            version = _version(cohort)
            days = None
            cache = {}
            for pick in batches[run["run_id"]]:
                for horizon in requested:
                    label = f"{horizon}d"
                    if (pick["id"], label, version) in terminal:
                        continue
                    payload = {"pick_id": pick["id"], "horizon": label,
                               "engine_version": version, "status": "pending"}
                    if days is None:
                        days = self.trade_days_provider(start, max(requested) + 1)
                    if late_preopen(run, pick["strategy"]):
                        payload.update(status="unable", reason_code="late_preopen")
                    elif len(days) <= horizon or days[0] != start:
                        payload["reason_code"] = "insufficient_calendar_window"
                    elif days[horizon] <= as_of_date:
                        payload.update(self._due_result(run, pick, days[:horizon + 1], min(days[-1], as_of_date), cache))
                        if payload["status"] == "pending":
                            self.overdue += 1
                    self.db.upsert_strategy_evaluation_outcome(payload)
                    counts[payload["status"]] += 1
        return counts

    def _due_result(self, run, pick, sessions, end, cache):
        target = sessions[-1]
        start = run["selection_date"]
        signal = None
        if _cohort(run) != _PREOPEN:
            try:
                signal = (_price(pick.get("auction_price")), _price(run["summary"].get("benchmark_entry")))
            except (TypeError, ValueError):
                return {"status": "unable", "reason_code": "missing_signal_price"}

        def bars(code, is_index):
            key = (code, is_index)
            if key not in cache:
                cache[key] = self._bars(code, start, end, is_index=is_index)
            return cache[key]

        benchmark = bars(run.get("benchmark_code") or "000300", True)
        if target not in benchmark.index:
            return {"reason_code": "benchmark_pending"}
        stock = bars(pick["stock_code"], False)
        if not set(sessions).issubset(stock.index):
            return {"reason_code": "incomplete_bars"}
        if delayed_sector_entry(pick["strategy"], pick.get("strategy_version")):
            entry = stock.loc[start]
            try:
                opening = _price(entry.open)
                reference = _price(entry.get("pre_close", pick.get("auction_price")))
            except (TypeError, ValueError):
                return {"reason_code": "incomplete_bars"}
            if sector_gap_blocked(opening, reference):
                return {"status": "unable", "reason_code": "sector_gap"}
            key = ("sector_entry", pick["stock_code"])
            if key not in cache:
                try:
                    cache[key] = sector_entry_price(pick["stock_code"], start, opening)
                except Exception as exc:
                    logger.warning("Sector minute bar unavailable for %s: %s", pick["stock_code"], type(exc).__name__)
                    cache[key] = None
            if cache[key] is None or start not in benchmark.index:
                return {"reason_code": "sector_entry_pending"}
            try:
                signal = (cache[key], _price(benchmark.loc[start, "open"]))
            except (TypeError, ValueError):
                return {"reason_code": "benchmark_pending"}
        try:
            return _evaluate(stock.loc[sessions], benchmark, start, target, signal)
        except (KeyError, TypeError, ValueError):
            return {"reason_code": "incomplete_bars"}

    def get_leaderboard(self, horizon: str = "5d", *, window: int = 20, cohort: str = _PREOPEN,
                        as_of_date: date | None = None) -> dict[str, Any]:
        from src.core.trading_calendar import get_effective_trading_date

        closed = as_of_date or get_effective_trading_date("cn")
        runs = [run for run in self.db.list_strategy_evaluation_runs(limit=365) if _cohort(run) == cohort
                and (as_of_date is None or run["selection_date"] <= closed)]
        # Keep upcoming picks visible without letting them crowd out the last five due batches.
        # Missing or failed results after maturity still consume a slot.
        period = int(horizon[:-1])
        upcoming = 0
        for run in runs:
            sessions = self.trade_days_provider(run["selection_date"], period + 1)
            if not sessions or sessions[0] != run["selection_date"]:
                break
            if len(sessions) > period and sessions[period] <= closed:
                break
            upcoming += 1
        selected = runs[:window + upcoming]
        run_ids = {run["run_id"] for run in selected}
        groups = defaultdict(lambda: defaultdict(list))
        for run in selected:
            summary = run.get("summary") or {}
            for name in set(summary.get("strategies") or {}) | set(summary.get("failures") or {}):
                groups.setdefault(name, defaultdict(list))
        for pick in self.db.list_strategy_evaluation_picks(run_ids=run_ids):
            if pick["run_id"] in run_ids:
                groups[pick["strategy"]][pick["run_id"]].append(pick)
        outcomes = {
            row["pick_id"]: row for row in self.db.list_strategy_evaluation_outcomes(
                run_ids=run_ids, horizon=horizon, version=_version(cohort),
            )
            if row["horizon"] == horizon and row.get("engine_version", _version(cohort)) == _version(cohort)
            and (not row.get("target_trade_date") or row["target_trade_date"] <= closed)
        }
        items = []
        names = strategy_display_names()
        for strategy, batches in sorted(groups.items()):
            complete = []
            unavailable = 0
            failures = empty = late = pending = 0
            covered = requested = 0
            environments = defaultdict(list)
            for run in reversed(selected):
                summary = run.get("summary") or {}
                coverage = (summary.get("coverage") or {}).get(strategy, {})
                covered += coverage.get("valid", 0)
                requested += coverage.get("total", 0)
                if strategy in (summary.get("failures") or {}):
                    failures += 1
                    continue
                picks = batches.get(run["run_id"])
                if run.get("status") in ("running", "failed"):
                    continue
                if not picks:
                    if strategy in (summary.get("strategies") or {}):
                        empty += 1
                    continue
                if late_preopen(run, strategy):
                    late += 1
                    continue
                picks = [p for p in picks if outcomes.get(p["id"], {}).get("reason_code") != "sector_gap"]
                if not picks:
                    empty += 1
                    continue
                rows = [outcomes.get(pick["id"], {}) for pick in picks]
                if (cohort != _PREOPEN and not summary.get("benchmark_entry")) or any(
                    row.get("status") == "unable" for row in rows
                ):
                    unavailable += 1
                elif all(row.get("status") == "evaluated" for row in rows):
                    complete.append((run["selection_date"], list(zip(picks, rows))))
                    regime = summary.get("market_regime") or "unknown"
                    environments[regime].append(mean(r["excess_return_pct"] for r in rows) - self.cost_bps / 100)
                else:
                    pending += 1
            item = self._metrics(strategy, complete)
            item.update(
                empty_days=empty, pending_days=pending, late_days=late,
                coverage_pct=round(100 * covered / requested, 2) if requested else None,
                simulation=simulate_account(complete, self.capital, int(horizon[:-1]), self.cost_bps),
                market_breakdown=[{"regime": name, "days": len(values), "net_excess_pct": round(mean(values), 4)}
                                  for name, values in sorted(environments.items())],
            )
            if empty and not (complete or pending or failures or unavailable or late):
                item["sample_status"] = "empty"
            if strategy in names:
                item["display_name"] = names[strategy]
            item.update(unavailable_days=unavailable, failed_days=failures)
            items.append(item)
        ranked = sorted((item for item in items if item["sample_status"] == "ranked"),
                        key=lambda item: item["risk_adjusted_score"], reverse=True)
        for index, item in enumerate(ranked, start=1):
            item["rank"] = index
        simulated = [item for item in ranked if item["simulation"] and item["simulation"]["filled"]]
        for index, item in enumerate(sorted(simulated, key=lambda i: -i["simulation"]["return_pct"]), start=1):
            item["simulation"]["rank"] = index
        remainder = [item for item in items if item["rank"] is None]
        return {"horizon": horizon, "window": window, "cohort": cohort, "cost_bps": self.cost_bps,
                "upcoming_batches": upcoming, "capital": self.capital, "items": ranked + remainder}

    def _metrics(self, strategy, complete):
        days = len(complete)
        rows = [row for _, pairs in complete for _, row in pairs]
        item = {
            "strategy": strategy, "complete_days": days, "evaluated_count": len(rows),
            "avg_return_pct": None, "avg_excess_return_pct": None, "positive_rate_pct": None,
            "beat_benchmark_rate_pct": None, "max_adverse_excursion_pct": None,
            "sample_status": "pending", "rank": None,
        }
        if not rows:
            return item
        net = [mean(row["excess_return_pct"] for _, row in pairs) - self.cost_bps / 100
               for _, pairs in complete]
        returns = [mean(r["stock_return_pct"] for _, r in pairs) - self.cost_bps / 100 for _, pairs in complete]
        wins = [v for v in returns if v > 0]
        losses = [v for v in returns if v < 0]
        streak = longest = 0
        for value in returns:
            streak = streak + 1 if value < 0 else 0
            longest = max(longest, streak)
        volatility = stdev(net) if days > 1 else None
        item.update(
            payoff_ratio=round(-mean(wins) / mean(losses), 3) if wins and losses else None,
            longest_loss_streak=longest,
            avg_return_pct=round(mean(r["stock_return_pct"] for r in rows), 4),
            avg_excess_return_pct=round(mean(r["excess_return_pct"] for r in rows), 4),
            positive_rate_pct=round(mean(r["stock_return_pct"] > 0 for r in rows) * 100, 2),
            beat_benchmark_rate_pct=round(mean(r["excess_return_pct"] > 0 for r in rows) * 100, 2),
            max_adverse_excursion_pct=max(r.get("max_adverse_excursion_pct") or 0 for r in rows),
            sample_status="ranked" if days >= 5 else "insufficient",
            net_excess_pct=round(mean(net), 4),
            excess_volatility_pct=round(volatility, 4) if volatility is not None else None,
            risk_adjusted_score=round(mean(net) - 0.5 * volatility, 4) if days >= 5 else None,
            factor_comparison=_factor_comparison(complete),
            underperforming=days >= 3 and all(value < 0 for value in net[-3:]),
        )
        return item
