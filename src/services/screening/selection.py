"""Deterministic screening rules using the latest completed CN session."""

from collections import Counter
from datetime import date, timedelta
import math

import pandas as pd

from src.core.trading_calendar import get_trading_dates
from src.services.screening import snapshot
from src.services.screening.config import _has_tushare_token, get_screening_env, screening_runtime_env
from src.services.screening.daily import _fetch_daily_sina, aligned_history, enrich_daily_features
from src.services.screening.disclosures import earnings_candidates, published_reports
from src.services.screening.models import Pick
from src.services.screening.normalize import normalize_code, safe_text
from src.services.screening.scorer import factor_score_columns

LOW_VOL_RULE = "low_vol_relative_strength"
SECTOR_RULE = "sector_rotation"
SECTOR_VERSION = "1.1"


def delayed_sector_entry(strategy, version):
    return strategy == SECTOR_RULE and version == SECTOR_VERSION


def sector_gap_blocked(opening, previous):
    # Compare integer cents so a gap of exactly 3% is rejected.
    return round(opening * 100) * 100 >= round(previous * 100) * 103


RULE_REQUIREMENTS = {
    LOW_VOL_RULE: ("snapshot", "daily_k", "benchmark", "industry_context"),
    SECTOR_RULE: ("snapshot", "daily_k", "benchmark", "industry_context"),
    "vcp_breakout": ("snapshot", "daily_k"),
    "peg_growth": ("snapshot", "financial_report"),
    "earnings_surprise": ("snapshot", "financial_report", "earnings_forecast"),
    "etf_rotation": ("daily_k", "etf_pool"),
}
_MAIN_BOARD = ("600", "601", "603", "605", "000", "001", "002", "003")
LOW_VOL_HOLD_DAYS = 5
_MARKET_INDICES = ("000001", "399001", "399006")


def closing_snapshot(session: date, required: list[str]) -> pd.DataFrame:
    with screening_runtime_env({**get_screening_env(), "TUSHARE_TRADE_DATE": session.strftime("%Y%m%d")}):
        sources = ["tencent_close"]
        if _has_tushare_token(get_screening_env()):
            sources.insert(0, "tushare")
        return snapshot.fetch_snapshot_with_fallback(sources, required_columns=required, required_snapshot_mode="eod")


class InsufficientCoverage(RuntimeError):
    def __init__(self, valid: int, total: int):
        self.valid = valid
        self.total = total
        super().__init__(f"Insufficient daily coverage: {valid}/{total}")


def etf_candidates(session: date) -> pd.DataFrame:
    from data_provider import DataFetcherManager
    from src.config import get_config
    from src.core.etf_rotation import latest_ranking, select_holdings
    from src.services.etf_rotation_service import load_closes, params_from_config, _resolve_names

    config = get_config()
    params = params_from_config(config)
    pool = list(dict.fromkeys(config.etf_rotation_pool))
    manager = DataFetcherManager()
    years = max(1, math.ceil(max(params.lookback_days * 2, params.vol_lookback_days) / 220))
    loaded = load_closes(manager, pool, years, end=session)
    if loaded.closes.empty:
        raise InsufficientCoverage(0, len(pool))
    day, scores = latest_ranking(loaded.closes, pool, params)
    scores = scores[scores.map(math.isfinite)]
    if day.date() != session:
        raise InsufficientCoverage(0, len(pool))
    if scores.empty or len(scores) < 0.8 * len(pool):
        raise InsufficientCoverage(len(scores), len(pool))
    chosen = select_holdings(scores, (), params)
    names = _resolve_names(manager, chosen)
    rows = []
    for code in chosen:
        prices = loaded.closes[code].dropna()
        rows.append({
            "code": code, "name": names[code], "price": prices.iloc[-1],
            "change_pct": (prices.iloc[-1] / prices.iloc[-2] - 1) * 100,
            "signal": scores[code], "daily_source": loaded.sources.get(code, ""),
            "reason": f"{params.lookback_days} 日 ETF 轮动因子 {params.scoring_mode} = {scores[code]:.4f}",
        })
    result = pd.DataFrame(rows)
    result.attrs.update(snapshot_source="etf_daily", snapshot_mode="eod", daily_success_count=len(scores),
                        universe_size=len(pool), missing_count=len(pool) - len(scores))
    return result


def _price_features(frame, session, config, fetcher, cache):
    pool = frame[frame.code.str.startswith(_MAIN_BOARD)].nlargest(300, "total_mv").reset_index(drop=True)
    dates = get_trading_dates("cn", session - timedelta(days=130), session)
    if dates is None or len(dates) < 61 or dates[-1].date() != session:
        raise RuntimeError("Incomplete CN trading calendar")
    sessions = dates[-61:]
    key = ("daily", session, tuple(pool.code))
    if key not in cache:
        enriched = enrich_daily_features(
            pool, max_rows=len(pool), lookback_days=max(65, config.daily_lookback_days),
            source=config.daily_source, fetch_retries=config.daily_fetch_retries,
            cache_dir=config.daily_history_cache_dir, cache_ttl_seconds=config.daily_history_cache_ttl_hours * 3600,
            max_workers=config.daily_fetch_max_workers, history_fetcher=fetcher, sessions=sessions,
        )
        cache[key] = enriched
    enriched = cache[key]
    valid = int(enriched.attrs.get("daily_success_count", 0))
    if not valid or valid < len(pool) * 0.8:
        raise InsufficientCoverage(valid, len(pool))
    valid_data = enriched.dropna(subset=["return_20d"]).copy()
    if "industry" in pool:
        valid_data["industry"] = pool.loc[valid_data.index, "industry"]
    valid_data.attrs["daily_requested_count"] = len(pool)
    return valid_data, sessions


def _relative_strength(frame, sessions, cache):
    key = ("000300.SH", sessions[-1])
    if key not in cache:
        bars = _fetch_daily_sina("000300", lookback_days=120, is_index=True)
        index = aligned_history(bars, sessions)
        cache[key] = {n: (index.close.iloc[-1] / index.close.iloc[-n - 1] - 1) * 100 for n in (5, 20)}
    frame["excess"] = frame.return_20d - cache[key][20]
    frame["excess_5d"] = frame.return_5d - cache[key][5]


def low_vol_market_down(sessions: pd.DatetimeIndex) -> bool:
    """Use only completed sessions. A pre-open signal cannot use today's intraday trend."""
    from src.config import get_config
    from src.services.intraday_market_monitor import IntradayMarketMonitor, MarketTrendState

    config = get_config()
    monitor = IntradayMarketMonitor(
        threshold_pct=config.intraday_market_trend_threshold_pct,
        drop_alert_pct=config.intraday_market_drop_alert_pct,
        notifications_enabled=False,
    )
    samples = [{}, {}, {}]
    for code in _MARKET_INDICES:
        bars = _fetch_daily_sina(code, lookback_days=120, is_index=True)
        try:
            closes = aligned_history(bars, sessions[-3:]).close
        except ValueError as exc:
            raise RuntimeError(f"Incomplete market index history for {code}") from exc
        for sample, close in zip(samples, closes):
            sample[code] = float(close)
    changes = {code: (samples[-1][code] / samples[-2][code] - 1) * 100 for code in _MARKET_INDICES}
    state, _ = monitor.classify(samples, changes)
    return state == MarketTrendState.SUSTAINED_DOWN


def low_vol_sessions(session: date) -> pd.DatetimeIndex:
    days = get_trading_dates("cn", session - timedelta(days=30), session)
    if days is None or len(days) < LOW_VOL_HOLD_DAYS or days[-1].date() != session:
        raise RuntimeError("Cannot determine the active low-volatility trading sessions")
    return days[-LOW_VOL_HOLD_DAYS:]


def industry_key(label: str) -> str:
    """Use industry labels, not broad theme matches such as 白酒 inside 非白酒."""
    label = safe_text(label).removesuffix("Ⅱ").strip()
    if label in {"-", "--", "未知", "未分类"}:
        return ""
    return "银行" if label.endswith("银行") else label


def limit_low_vol_picks(picks: list[Pick], active: dict[str, str], limit: int) -> list[Pick]:
    """Reserve both industry slots and stock codes through the T+5 closing sale."""
    counts = Counter(industry_key(label) for label in active.values())
    retained = []
    seen = set(active)
    for pick in picks:
        sector = industry_key(pick.industry)
        if not sector or pick.code in seen or counts[sector] >= 2:
            continue
        seen.add(pick.code)
        counts[sector] += 1
        retained.append(pick)
        if len(retained) >= limit:
            break
    return retained


def low_vol_industries(
    frame: pd.DataFrame, active: dict[str, str], session: date,
) -> tuple[dict[str, str], dict[str, str]]:
    """Use current classifications for old signals that predate industry snapshots."""
    labels = frame.get("industry", pd.Series("", index=frame.index)).map(industry_key)
    mapping = dict(zip(frame.code.map(normalize_code), labels))
    if not labels.ne("").any() or any(not (mapping.get(code) or label) for code, label in active.items()):
        reported = published_reports(session).set_index("code").sector.map(industry_key)
        mapping.update({code: label for code, label in reported.items() if not mapping.get(code)})
    reserved = {code: mapping.get(code) or industry_key(label) for code, label in active.items()}
    if not all(reserved.values()):
        raise RuntimeError("Missing industry for a prior low-volatility selection")
    return mapping, reserved


def _sector_leaders(frame: pd.DataFrame, session: date) -> pd.DataFrame:
    industry = frame.get("industry", pd.Series("", index=frame.index)).fillna("").str.strip()
    if not industry.ne("").any():
        industry = frame.code.map(published_reports(session).set_index("code").sector)
    frame["industry"] = industry.replace("", pd.NA)
    grouped = frame.groupby("industry").excess
    frame["signal"] = grouped.transform("median")
    frame["sector_5d"] = frame.groupby("industry").excess_5d.transform("median")
    if not grouped.transform("count").ge(3).any():
        raise RuntimeError("Insufficient sector membership data")
    strong = frame[grouped.transform("count").ge(3) & frame.signal.gt(0)
                   & frame.excess.gt(frame.signal) & frame.close_0.gt(frame.ma20)]
    leaders = strong.sort_values(["excess", "code"], ascending=[False, True]).drop_duplicates("industry").copy()
    leaders["sector_eligible"] = (
        leaders.sector_5d.gt(0) & leaders.close_0.gt(leaders.ma60) & leaders.close_0.le(leaders.ma20 * 1.10)
    )
    leaders["reason"] = [
        f"{r.industry} 5日/20日超额中位数 {r.sector_5d:+.2f}/{r.signal:+.2f} 个百分点，"
        f"个股20日超额 {r.excess:+.2f} 个百分点，站上MA60且高出MA20不超过10%"
        for r in leaders.itertuples()
    ]
    return leaders


def _technical_candidates(frame, session, rule, config, fetcher, cache):
    data, sessions = _price_features(frame, session, config, fetcher, cache)
    if rule == "vcp_breakout":
        chosen = data[data.close_0.gt(data.ma20) & data.ma20.gt(data.ma60)
                      & data.contraction.lt(0.7) & data.breakout_20d_pct.gt(0)
                      & data.volume_ratio_20d.ge(1.5)].copy()
        chosen["signal"] = chosen.volume_ratio_20d
        chosen["reason"] = [
            f"振幅收敛至 {r.contraction:.2f} 倍，突破前20日高点 {r.breakout_20d_pct:.2f}%，量比 {r.signal:.2f}"
            for r in chosen.itertuples()
        ]
        return chosen
    _relative_strength(data, sessions, cache)
    if rule == SECTOR_RULE:
        return _sector_leaders(data, session)
    quiet = data.volatility_20d_pct.rank(pct=True).le(0.30)
    chosen = data[quiet & data.excess.gt(0) & data.close_0.gt(data.ma20)].copy()
    chosen["signal"] = chosen.excess
    chosen["reason"] = [
        f"20日年化波动率 {r.volatility_20d_pct:.2f}%，跑赢沪深300 {r.signal:.2f} 个百分点，站上MA20"
        for r in chosen.itertuples()
    ]
    return chosen


def rank_candidates(frame, screening, session, config, fetcher, cache):
    rule = screening.selection_rule
    if rule != "etf_rotation":
        frame = frame.copy()
        frame["code"] = frame.code.map(normalize_code)
        frame = frame[frame.code.ne("") & frame.name.fillna("").ne("")].drop_duplicates("code")
        if rule in {"peg_growth", "earnings_surprise"}:
            frame = earnings_candidates(frame, session, rule)
        else:
            frame = _technical_candidates(frame, session, rule, config, fetcher, cache)
    if frame.empty:
        return frame
    ranked = frame.sort_values(["signal", "code"], ascending=[False, True]).copy()
    ranked["screen_score"] = (ranked.signal.rank(pct=True) * 100).round(4)
    factor = next(iter(screening.factor_weights))
    ranked[factor_score_columns()[factor]] = ranked.screen_score
    return ranked
