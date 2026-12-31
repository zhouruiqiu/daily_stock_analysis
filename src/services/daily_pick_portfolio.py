"""Replay frozen Shanghai-session inputs. No quotes or broker calls on the read path."""
from __future__ import annotations

from collections import Counter
from datetime import date
from math import isclose
from statistics import mean

from src.core.trading_calendar import get_trading_dates
from src.schemas.trading_plan import RiskProfile
from src.services.portfolio_trading_plan_service import floor_to_lot
from src.services.screening.selection import industry_key

PROFILE = RiskProfile()
INDEX = "000300.SH"
HORIZON = 5
STOP = 0.05
TARGET = 0.10


def pct(value, base):
    return round((value / base - 1) * 100, 4)


def sessions_between(start, end):
    sessions = get_trading_dates("cn", start, end)
    if sessions is None:
        raise ValueError("Missing CN trading calendar")
    return [d.date() for d in sessions]


def _allocate(batch, quotes, active, cash, limit, entries):
    # Earlier positions are marked at the opening auction. Today's sale proceeds
    # cannot finance purchases at the same opening auction.
    exposure = Counter()
    for p in active:
        if p.get("quantity") and not p.get("exit"):
            bar = quotes[p["code"]]
            value = bar["open"] * p["multiplier"] * (1 + bar.get("split", 0))
            exposure[p["industry"]] += p["quantity"] * value
    nav = cash + sum(exposure.values())
    available = min(batch["capital"] / 6, cash - nav * PROFILE.min_cash_pct,
                    nav * limit - sum(exposure.values()))
    fee = batch["fee_bps"] / 20000
    # A later fill cannot change an earlier opening allocation. Reserve its share
    # until the 09:35 decision and never reallocate a rejected order retroactively.
    orders = sorted(batch["picks"], key=lambda p: bool(p.get("delayed_entry")))
    remaining = sum(not (quotes[p["code"]].get("halted") or quotes[p["code"]].get("up_open"))
                    for p in orders)
    for p in orders:
        bar = quotes[p["code"]]
        p.update(points=[], quantity=0, entry=None, exit=None)
        price = bar["open"]
        if p.get("delayed_entry"):
            confirm = entries.get(p["code"])
            if not confirm or confirm.get("skip"):
                if not bar.get("halted") and not bar.get("up_open"):
                    remaining -= 1
                if confirm:
                    p["skip"] = confirm["skip"]
                continue
            price = confirm["price"]
        budget = min(available, nav * .10, nav * PROFILE.industry_cap - exposure[p["industry"]])
        unit = 200 if p["code"].startswith(("688", "689")) else 100
        if not bar.get("halted") and not bar.get("up_open"):
            budget = min(budget, max(price * unit * (1 + fee), available / remaining))
            remaining -= 1
        quantity = floor_to_lot(budget / (price * (1 + fee)), unit) if price > 0 and budget > 0 else 0
        if bar.get("halted") or bar.get("up_open") or not quantity:
            if bar.get("limit_unknown"):
                p["skip"] = "涨停价未确认"
            else:
                p["skip"] = "停牌" if bar.get("halted") else "涨停开盘" if bar.get("up_open") else "仓位不足"
            continue
        amount = price * quantity
        cash -= amount * (1 + fee)
        available -= amount * (1 + fee)
        exposure[p["industry"]] += amount
        p.update(entry=price, quantity=quantity, multiplier=1, dividends=0, peak=price,
                 max_gain_pct=0, max_drawdown_pct=0, previous=price, fee=fee, index_entry=quotes[INDEX]["open"])
    return cash


def exit_levels(entry, shares=1, dividends=0):
    """Translate total-return thresholds back to quoted prices after corporate actions."""
    return ((entry * (1 - STOP) - dividends) / shares, (entry * (1 + TARGET) - dividends) / shares)


def exit_signal(p, bar, age, *, at_close=False):
    """Use the same total-return thresholds for alerts and the closing simulation."""
    shares, dividends = p["multiplier"], p["dividends"]
    if age:
        dividends += shares * bar.get("dividend", 0)
        shares *= 1 + bar.get("split", 0)
    high, close = bar["high"] * shares + dividends, bar["close"] * shares + dividends
    reason, value = "", 0
    if age and not p["exit"] and not bar.get("halted") and not bar.get("locked_down"):
        stop, target = exit_levels(p["entry"], shares, dividends)
        opening = bar["open"]
        if opening >= target or isclose(opening, target):
            reason, value = "止盈", opening
        elif bar["low"] <= stop or isclose(bar["low"], stop):
            reason, value = "止损", min(opening, stop)
        elif bar["high"] >= target or isclose(bar["high"], target):
            reason, value = "止盈", target
        elif at_close and age >= HORIZON:
            reason, value = "到期", bar["close"]
        if reason:
            value = value * shares + dividends
    return reason, value, shares, dividends, high, close


def _mark(p, bar, index, day, age):
    """Corporate actions apply only to existing positions, never to ex-day purchases."""
    reason, value, shares, dividends, high, close = exit_signal(p, bar, age, at_close=True)
    p.update(multiplier=shares, dividends=dividends)
    entry = p["entry"]
    proceeds = 0
    if reason:
        p["exit"] = {"day": day.isoformat(), "reason": reason, "price": round((value - dividends) / shares, 4)}
        p["received"] = dividends + (value - dividends) * (1 - p["fee"])
        proceeds = p["received"] * p["quantity"]
    if age <= HORIZON:
        raw = pct(close, entry)
        benchmark = pct(index["close"], p["index_entry"])
        # The daily high can precede a delayed entry.
        visible_high = close if age == 0 and p.get("delayed_entry") else high
        p["max_gain_pct"] = max(p["max_gain_pct"], pct(visible_high, entry))
        p["peak"] = max(p["peak"], close)
        p["max_drawdown_pct"] = min(p["max_drawdown_pct"], pct(close, p["peak"]))
        p["points"].append(dict(
            day=day.isoformat(), age=age, close=bar["close"], daily_pct=pct(close, p["previous"]),
            raw_pct=raw, benchmark_pct=benchmark, excess_pct=round(raw - benchmark, 4),
            net_pct=pct(p.get("received", close), entry * (1 + p["fee"])),
            halted=bool(bar.get("halted")),
        ))
    p["previous"] = close
    return proceeds, 0 if p["exit"] else close * p["quantity"]


def replay(events: dict[date, dict], through: date, capital: float) -> dict:
    publications = sorted(d for d in events if d <= through and "publish" in events[d])
    if publications:
        capital = events[publications[0]]["publish"]["capital"]
    nav = cash = peak = week_peak = capital
    week = first_index = pending = None
    curve, batches, active = [], [], []
    locked = pause = reduced = False
    days = sessions_between(publications[0], through) if publications else []
    warnings = []
    for day in days:
        data = events.get(day, {})
        batch = None
        if "publish" in data:
            signal = data["publish"]
            batch = {**signal, "day": day.isoformat(), "picks": [
                {**p, "day": day.isoformat(), "age": 0, "points": []} for p in signal["picks"]]}
            batches.append(batch)
        active = [p for p in active if p["age"] < HORIZON or (p.get("quantity") and not p.get("exit"))]
        for p in active:
            p["age"] += 1
        if week != day.isocalendar()[:2]:
            week, week_peak, reduced = day.isocalendar()[:2], nav, False
        final = data.get("verify") or data.get("close")
        quotes = (final or data.get("open") or {}).get("bars", {})
        required = {INDEX} | {p["code"] for p in active if p.get("quantity")}
        if batch:
            required.update(p["code"] for p in batch["picks"])
        if not required.issubset(quotes):
            pending = day.isoformat()
            if batch:
                active.extend(batch["picks"])
            break
        if batch:
            limit = 0 if locked or pause else .40 if reduced else 1 - PROFILE.min_cash_pct
            entries = data.get("sector_entry", {})
            if final and any(p.get("delayed_entry") and p["code"] not in entries for p in batch["picks"]):
                pending = day.isoformat()
                break
            cash = _allocate(batch, quotes, active, cash, limit, entries)
            active.extend(batch["picks"])
        if not final:
            pending = day.isoformat()
            break
        if final.get("warning"):
            warnings.append(f"{day} {final['warning']}")
        index = quotes[INDEX]
        first_index = first_index or index["open"]
        holdings = 0
        for p in active:
            if not p.get("quantity"):
                continue
            proceeds, value = _mark(p, quotes[p["code"]], index, day, p["age"])
            cash += proceeds
            holdings += value
        prev, nav = nav, cash + holdings
        peak, week_peak = max(peak, nav), max(week_peak, nav)
        locked |= nav <= peak * (1 - PROFILE.max_drawdown_pct)
        pause = nav <= prev * (1 - PROFILE.daily_loss_circuit_pct)
        reduced |= nav <= week_peak * (1 - PROFILE.weekly_drawdown_reduce_pct)
        curve.append(dict(day=day.isoformat(), nav=round(nav, 2), cash=round(cash, 2), daily_pct=pct(nav, prev),
                          return_pct=pct(nav, capital), benchmark_pct=pct(index["close"], first_index),
                          drawdown_pct=pct(nav, peak), verified="verify" in data))
    reservations = {p["code"]: p["industry"] for p in active
                    if (p["age"] < HORIZON or (p.get("quantity") and not p.get("exit")))
                    and p.get("skip") != "高开达到 3%"}
    reason = "组合回撤锁定" if locked else "单日亏损暂停" if pause else "历史行情待补" if pending else ""
    recorded = {batch["day"] for batch in batches}
    for day in publications:
        if str(day) not in recorded:
            signal = events[day]["publish"]
            batches.append({**signal, "day": str(day), "picks": [{**p, "points": []} for p in signal["picks"]]})
    regimes = {}
    for batch in batches:
        returns = [p["points"][-1]["net_pct"] for p in batch["picks"] if len(p["points"]) == HORIZON + 1]
        if returns:
            regimes.setdefault(batch["regime"], []).append(mean(returns))
    tracking = [p["code"] for p in active if p.get("quantity") and p["code"] in reservations]
    return dict(capital=capital, batches=batches[::-1], curve=curve, pending=pending, pause=reason, tracking=tracking,
                reduced=reduced, reservations=reservations, warnings=warnings[-6:],
                regimes=[dict(regime=k, batches=len(v), net_pct=round(mean(v), 4)) for k, v in regimes.items()])


def select(candidates, account):
    seen = dict(account["reservations"])
    counts = Counter(industry_key(v) for v in seen.values())
    retained = []
    for item in sorted(candidates, key=lambda x: (-x["score"], x["code"])):
        industry = industry_key(item["industry"])
        if not industry or counts[industry] >= 2 or item["code"] in seen:
            continue
        retained.append({**item, "industry": industry})
        counts[industry] += 1
        seen[item["code"]] = industry
        if len(retained) == 3:
            break
    return retained
