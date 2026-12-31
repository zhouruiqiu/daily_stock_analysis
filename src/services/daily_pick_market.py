"""Bounded public market reads for the daily simulation."""
from __future__ import annotations

import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from data_provider.tencent_fetcher import TencentFetcher, _to_tencent_symbol
from data_provider.tushare_fetcher import _TushareHttpClient, _resolve_tushare_http_url
from src.services.daily_pick_portfolio import INDEX
from src.services.screening.candidate_context import candidate_announcements, collect_candidate_context
from src.services.screening.daily import sector_entry_price
from src.services.screening.disclosures import published_reports
from src.services.screening.normalize import safe_text
from src.services.screening.selection import low_vol_market_down, low_vol_sessions, sector_gap_blocked
from src.services.screening.source_guard import call_with_timeout
from src.services.strategy_outcome_service import StrategyOutcomeService

logger = logging.getLogger(__name__)


def number(value, default=None):
    try:
        result = float(value)
        if math.isfinite(result):
            return result
    except (TypeError, ValueError):
        pass
    return default


def optional(func, *args, timeout=15, **kwargs):
    try:
        return call_with_timeout(func, *args, timeout_sec=timeout, label=func.__name__, **kwargs)
    except Exception as exc:
        logger.warning("Daily picks source %s failed: %s", func.__name__, type(exc).__name__)
        return None


def _ts(api, fields, **params):
    token = os.getenv("TUSHARE_TOKEN") or os.getenv("TUSHARE_API_TOKEN")
    if not token:
        return None
    url = _resolve_tushare_http_url() or "https://api.tushare.pro"
    client = _TushareHttpClient(token, timeout=8, api_url=url)
    return optional(client.query, api, fields=fields, **params)


def _suspended(day):
    frame = _ts("suspend_d", "ts_code,suspend_type", trade_date=day.strftime("%Y%m%d"), suspend_type="S")
    if frame is not None and "ts_code" in frame:
        return set(frame.ts_code.dropna().astype(str).str[:6])
    import akshare as ak

    frame = optional(ak.stock_tfp_em, date=day.strftime("%Y%m%d"))
    if frame is not None and "代码" in frame:
        return set(frame["代码"].astype(str).str.zfill(6))
    return None


def _action_map(day, codes):
    frame = _ts("dividend", "ts_code,ex_date,div_proc,stk_div,cash_div_tax", ex_date=day.strftime("%Y%m%d"))
    if frame is None or "ts_code" not in frame:
        return None
    actions = {}
    for row in frame.itertuples():
        code = row.ts_code[:6]
        if code in codes and row.div_proc == "实施" and str(row.ex_date) == day.strftime("%Y%m%d"):
            if code in actions:
                raise ValueError("Ambiguous ex-date")
            actions[code] = dict(dividend=number(row.cash_div_tax, 0), split=number(row.stk_div, 0))
    return actions


def _bar(row, source):
    result = {key: number(row.get(key)) for key in ("open", "high", "low", "close")}
    if not all(v and v > 0 for v in result.values()):
        return None
    if not (result["low"] <= min(result["open"], result["close"])
            <= max(result["open"], result["close"]) <= result["high"]):
        return None
    result["source"] = source
    return result


def _limits(bar, up, down):
    bar["up_limit"] = up
    bar["up_open"] = bool(up and bar["open"] >= up)
    bar["locked_down"] = bool(down and bar["high"] <= down)
    return bar


def _daily(day, code):
    frame = StrategyOutcomeService._market_bars(code[:6], day, day, is_index=code == INDEX)
    if frame is None or frame.empty:
        return None
    rows = frame[frame.date == day]
    if len(rows) != 1 or number(rows.iloc[0].get("vol"), 0) <= 0:
        return None
    bar = _bar(rows.iloc[0], "tushare" if "ts_code" in rows else "sina")
    if bar:
        bar["previous"] = number(rows.iloc[0].get("pre_close"))
    return bar


class DailyPickMarket:
    def prepare(self, day, previous):
        import akshare as ak

        headlines = optional(ak.stock_info_global_sina)
        news = [] if headlines is None else [str(t)[:200] for t in headlines.get("内容", [])[:100]]
        flow = _ts("moneyflow", "ts_code,net_mf_amount", trade_date=previous.strftime("%Y%m%d"))
        flows = {r.ts_code[:6]: number(r.net_mf_amount) for r in flow.itertuples()} if flow is not None else {}
        basic = _ts("daily_basic", "ts_code,pe_ttm,pb", trade_date=previous.strftime("%Y%m%d"))
        financials = {r.ts_code[:6]: [number(r.pe_ttm), number(r.pb)] for r in basic.itertuples()} if basic is not None else {}
        halted = _suspended(day)
        down = optional(low_vol_market_down, low_vol_sessions(previous), timeout=45)
        return dict(previous=str(previous), news=news, flows=flows, financials=financials, down=down,
                    suspended=sorted(halted) if halted is not None else None)

    def context(self, codes, previous):
        if not codes:
            return {}
        frame = optional(published_reports, previous, timeout=45)
        reports = {r.code: r for r in frame.itertuples() if r.code in codes} if frame is not None else {}
        notices = optional(candidate_announcements, codes, timeout=150) or {}
        rows, _ = optional(collect_candidate_context, pd.DataFrame({"code": sorted(codes)}),
                           max_rows=len(codes), providers=["news"], timeout=180) or ([], [])
        news = {row["code"]: row["news"] for row in rows if row.get("news")}
        logger.info("Daily context: candidates=%d news=%d announcements=%d both=%d",
                    len(codes), len(news), len(notices), len(news.keys() & notices.keys()))
        output = {}
        for code, announcement in notices.items():
            report = reports.get(code)
            output[code] = dict(news=news.get(code, ""), announcement=announcement,
                                growth=number(getattr(report, "growth", None)),
                                industry=safe_text(getattr(report, "sector", "")))
        return output

    def live(self, day, codes, *, closing=False):
        symbols = {("sh000300" if c == INDEX else _to_tencent_symbol(c)): c for c in codes}
        quotes = TencentFetcher()._fetch_market_stats_batch(
            tuple(symbols), trade_date=day.strftime("%Y%m%d"), require_close=closing, deadline=time.monotonic() + 8,
        )
        bars = {}
        for symbol, quote in quotes.items():
            if not quote.fields or quote.amount_yuan <= 0:
                continue
            f = quote.fields
            if f[30][8:] < "093000":
                continue
            bar = _bar(dict(open=f[5], high=f[33], low=f[34], close=f[3]), "tencent")
            if bar:
                bar["previous"] = number(f[4])
                code = symbols[symbol]
                bars[code] = bar if code == INDEX else _limits(bar, number(f[47]), number(f[48]))
        return bars

    def actions(self, day, codes):
        return _action_map(day, codes)

    def sector_entry(self, day, pick, bar):
        """Price a single sector signal without changing the auction or the daily bar."""
        if bar.get("halted"):
            return {"skip": "停牌"}
        previous = number(bar.get("previous")) or number(pick.get("reference"))
        if not previous or previous <= 0:
            raise ValueError("Missing reference for sector entry")
        if sector_gap_blocked(bar["open"], previous):
            return {"skip": "高开达到 3%"}
        if bar.get("limit_unknown") or not bar.get("up_limit"):
            raise ValueError("Unknown price limit for sector entry")
        price = sector_entry_price(pick["code"], day, bar["open"])
        if price >= bar["up_limit"]:
            return {"skip": "入场时涨停"}
        return {"price": price}

    def closing(self, day, codes, prior, *, verify=False, initial=None):
        bars = dict(initial or {}) if verify else optional(self.live, day, codes, closing=True) or {}
        if verify and not bars:
            bars = optional(self.live, day, codes, closing=True) or {}
        missing = codes if verify else codes - bars.keys()
        limits = _ts("stk_limit", "ts_code,up_limit,down_limit", trade_date=day.strftime("%Y%m%d")) if missing else None
        by_code = {r.ts_code[:6]: r for r in limits.itertuples()} if limits is not None else {}
        incomplete = set()
        if missing:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {c: pool.submit(optional, _daily, day, c, timeout=25) for c in missing}
                for code, future in futures.items():
                    bar = future.result()
                    if not bar:
                        incomplete.add(code)
                        continue
                    old = bars.get(code, {})
                    if code in by_code:
                        row = by_code[code]
                        _limits(bar, number(row.up_limit), number(row.down_limit))
                    elif code != INDEX and old:
                        bar.update(up_open=old.get("up_open"), up_limit=old.get("up_limit"), locked_down=old.get("locked_down"))
                    elif code != INDEX:
                        # Without a published limit, avoid crediting an unobservable fill.
                        bar.update(up_open=True, limit_unknown=True, locked_down=bar["high"] == bar["low"])
                    bars[code] = bar
        if codes - bars.keys():
            suspended = _suspended(day) or set()
            for code in (codes - bars.keys()) & suspended:
                last = prior.get(code, {}).get("close", 0)
                bars[code] = dict.fromkeys(("open", "high", "low", "close"), last)
                bars[code].update(halted=True, source="suspension")
        if codes - bars.keys() or any(not bars[c]["close"] for c in codes & prior.keys()):
            raise ValueError("Incomplete daily prices")
        actions = _action_map(day, codes) if len(codes) > 1 else {}
        for code, action in (actions or {}).items():
            bars[code].update(action)
        warnings = []
        if incomplete & {c for c, b in bars.items() if not b.get("halted")}:
            warnings.append("日线复核待补")
        if actions is None:
            warnings.append("分红送转未核验")
        if verify and any(b["source"] not in {"tushare", "suspension"} for b in bars.values()):
            warnings.append("部分行情使用备用源")
        return dict(bars=bars, warning="、".join(warnings), retry="日线复核待补" in warnings)
