"""One pre-open shortlist, using only completed pre-open strategies and matured history."""
from collections import defaultdict
from statistics import mean

from src.services.daily_pick_market import number
from src.services.daily_pick_portfolio import select
from src.services.screening.candidate_context import classify_context_events, classify_negative_events
from src.services.screening.selection import delayed_sector_entry, industry_key
from src.services.strategy_evaluation_service import late_preopen, strategy_display_names

WEIGHTS = dict(history=25, technical=20, flow=15, sector=15, financial=10, news=10, market=5)


def _bound(value):
    return max(0, min(100, value))


def shortlist(run, prep, board, account, market, previous):
    summary = run["summary"]
    regime = summary.get("market_regime", "unknown")
    result = dict(regime=regime, picks=[], reason=account["pause"], warnings=[])
    if not result["reason"]:
        if prep["down"]:
            result["reason"] = "大盘持续下跌"
        elif prep["down"] is None or prep["suspended"] is None or regime == "unknown":
            result["reason"] = "市场或停牌信息不完整"
        elif run["status"] == "failed":
            result["reason"] = "策略执行失败"
    if result["reason"]:
        return result
    if not prep["flows"]:
        result["warnings"].append("资金流缺失，按中性计分")
    if not any(i.get("rank") for i in board["items"]):
        result["warnings"].append("历史样本不足的策略按中性计分")
    if not prep["news"]:
        result["warnings"].append("新浪快讯缺失")
    if summary.get("failures"):
        result["warnings"].append("部分策略缺失")
    history = {i["strategy"]: _bound(50 + 5 * i["net_excess_pct"]) for i in board["items"] if i.get("rank")}
    names = strategy_display_names()
    groups = defaultdict(list)
    for strategy, picks in summary["strategies"].items():
        if strategy == "etf_rotation" or late_preopen(run, strategy) or strategy in summary.get("failures", {}):
            continue
        for item in picks:
            code = item["stock_code"]
            if code not in prep["suspended"] and code not in account["reservations"]:
                groups[code].append((strategy, item))
    context = market.context(set(groups), previous)
    candidates = []
    for code, rows in groups.items():
        if code not in context:
            continue
        first = rows[0][1]
        name, price = first["stock_name"], number(first.get("auction_price"))
        unit = 200 if code.startswith(("688", "689")) else 100
        if (not price or price <= 0 or price * unit > account["capital"] * .1 or not name
                or "ST" in name.upper() or "退" in name or not code.isdigit() or len(code) != 6):
            continue
        if any(str(r.get("risk_level")).lower() in {"high", "critical", "高", "高风险"} for _, r in rows):
            continue
        info = context[code]
        sector = industry_key(first.get("industry") or info["industry"])
        headlines = " ".join(t for t in prep["news"] if name in t)
        news = " ".join([info["announcement"], info["news"], headlines]).strip()
        if not sector or not news or classify_negative_events({"text": news}) or "停牌" in news:
            continue
        technical = [number(r.get("screen_score")) for _, r in rows]
        if None in technical:
            continue
        growth = info.get("growth")
        pe, pb = prep.get("financials", {}).get(code, (None, None))
        pe = pe or number(first.get("pe_ratio"))
        pb = pb or number(first.get("pb_ratio"))
        valuation = 50 + (10 if pe and 0 < pe < 30 else 0) + (5 if pb and 0 < pb <= 3 else 0)
        flow = prep["flows"].get(code)
        inputs = dict(
            history=mean(history.get(s, 50) for s, _ in rows), technical=mean(technical),
            flow=50 if not flow else 75 if flow > 0 else 25,
            sector=number(first.get("board_heat_score"), 50),
            financial=(50 + growth + valuation) / 2 if growth is not None else valuation,
            news=80 if classify_context_events({"text": news}) else 50,
            market={"up": 85, "neutral": 50, "down": 15}.get(regime, 50),
        )
        factors = {k: round(_bound(v), 2) for k, v in inputs.items()}
        score = round(sum(factors[k] * weight for k, weight in WEIGHTS.items()) / 100, 2)
        if score < 60:
            continue
        strategies = [names.get(s, s) for s, _ in rows]
        candidates.append(dict(
            code=code, name=name, score=score, factors=factors, strategies=strategies,
            delayed_entry=any(delayed_sector_entry(s, r.get("strategy_version")) for s, r in rows),
            industry=sector, news=news[:240], reference=price, watch_low=round(price * .98, 2),
            watch_high=round(price * 1.02, 2), breakout=round(price * 1.03, 2),
            risk="偏高" if regime == "down" or code.startswith(("30", "68", "92")) else "一般",
            reason=first.get("ranking_reason") or f"{sector} · {'、'.join(strategies)} · 技术分 {factors['technical']:.1f}",
        ))
    result["picks"] = select(candidates, account)
    if groups.keys() - context.keys():
        result["warnings"].append(f"{len(groups.keys() - context.keys())} 只候选缺少可核验公告，已排除")
    if any(not info.get("news") for info in context.values()):
        result["warnings"].append("部分个股新闻缺失，消息评分仅参考可用公告及快讯")
    if not result["picks"]:
        result["reason"] = "无满足数据、评分和风控要求的标的"
    return result
