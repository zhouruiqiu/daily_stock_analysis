"""Daily model picks. One durable record per CN session and task, independent of real positions."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import logging
from statistics import mean

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from src.core.trading_calendar import get_market_now, resolve_historical_daily_bar_date
from src.services.daily_pick_market import DailyPickMarket
from src.services.daily_pick_portfolio import (
    HORIZON, INDEX, STOP, TARGET, exit_levels, exit_signal, pct, replay, sessions_between,
)
from src.services.daily_pick_selection import shortlist
from src.services.strategy_evaluation_service import StrategyEvaluationService
from src.services.strategy_outcome_service import StrategyOutcomeService
from src.services.strategy_review_service import COHORT_LABELS, daily_health, finish_review, latest_review
from src.storage import DailyPickEvent, DatabaseManager, utc_naive_now

logger = logging.getLogger(__name__)
INPUTS = ("publish", "open", "sector_entry", "close", "verify")


def read_events(db, through, *, kinds=INPUTS, start=None):
    query = select(DailyPickEvent).where(DailyPickEvent.status == "done", DailyPickEvent.day <= through,
                                         DailyPickEvent.kind.in_(kinds))
    if start:
        query = query.where(DailyPickEvent.day >= start)
    events = {}
    with db.get_session() as session:
        for row in session.scalars(query):
            events.setdefault(row.day, {})[row.kind] = json.loads(row.payload)
    return events


def report(db, through, capital):
    data = replay(read_events(db, through), through, capital)
    data.pop("reservations")
    data.pop("tracking")
    data["opening_review"] = read_events(db, through, start=through, kinds=["opening_review"]).get(
        through, {}).get("opening_review")
    if data["pending"] == str(through) and data["pause"] == "历史行情待补":
        data["pause"] = "等待当日收盘结算"
    data["as_of"] = str(through)
    data["batches"] = data["batches"][:120]
    with db.get_session() as session:
        data["jobs"] = {r.kind: r.status for r in session.scalars(
            select(DailyPickEvent).where(DailyPickEvent.day == through))}
    return data


def morning(day, batch):
    """Keep the mobile text layout readable in both WeCom text and Markdown."""
    picks = batch["picks"]
    lines = [f"☀️ 盘前模拟推荐 · {day}"]
    if picks:
        shared_risk = len({p["risk"] for p in picks}) == 1
        summary = f"今日入选 {len(picks)} 只"
        if shared_risk:
            summary += f" · 风险{picks[0]['risk']}"
        lines.append(summary)
        for rank, p in enumerate(picks, 1):
            sector = p["industry"]
            if not shared_risk:
                sector += f" · 风险{p['risk']}"
            lines.extend([
                "",
                f"{rank:02d}  {p['name']} {p['code']}  ·  {p['score']:.1f} 分",
                f"{sector} · {'、'.join(p['strategies'])}",
                f"观察区间　{p['watch_low']:.2f} – {p['watch_high']:.2f}",
                f"突破参考　{p['breakout']:.2f}",
            ])
            if p.get("delayed_entry"):
                lines.append("高开≥3% 跳过，09:35 后模拟")
        note = "按开盘价模拟，跟踪至 T+5"
        if any(p.get("delayed_entry") for p in picks):
            note = "按标注时间模拟，未标注按开盘价，跟踪至 T+5"
        lines.extend(["", "────────────", note])
        dates = StrategyOutcomeService._trade_days(day, HORIZON + 1)
        if len(dates) > HORIZON and dates[0] == day:
            lines.append(f"模拟退出　{dates[1]:%m-%d} 起监测 · {dates[HORIZON]:%m-%d} 收盘到期")
        else:
            lines.append("模拟退出　T+1 起监测 · T+5 收盘到期")
        lines.append(f"止损 −{STOP:.0%} · 止盈 +{TARGET:.0%}（按模拟入场价）")
    else:
        lines.append("今日暂无入选股票")
    if batch["reason"]:
        lines.append(batch["reason"])
    if batch["warnings"]:
        lines.extend(["", "📌 数据说明"])
        lines.extend(f"• {warning}" for warning in batch["warnings"])
    return "\n".join(lines)


def _trigger_price(level, reason):
    """Show the first tradable cent at or beyond the mathematical threshold."""
    rounding = ROUND_FLOOR if reason == "止损" else ROUND_CEILING
    return Decimal(str(round(level, 8))).quantize(Decimal("0.01"), rounding=rounding)


def evening(day, account):
    lines = [f"📊 模拟推荐复盘 · {day}"]
    if account["pending"]:
        lines.append(f"{account['pending']} 行情待补，暂停更新收益")
    elif account["curve"]:
        point = account["curve"][-1]
        lines.append(f"组合今日 {point['daily_pct']:+.2f}% · 累计 {point['return_pct']:+.2f}%"
                     f" · 沪深300 {point['benchmark_pct']:+.2f}%")
    for batch in account["batches"][:6]:
        if not batch["picks"]:
            lines.append(f"{batch['day']} · {batch['reason']}")
        for p in batch["picks"]:
            if not p["points"] or p["points"][-1]["day"] != str(day):
                if p.get("skip") and batch["day"] == str(day):
                    lines.append(f"{p['name']} · 未成交 · {p['skip']}")
                continue
            pt = p["points"][-1]
            lines.append(f"{batch['day'][5:]} {p['name']} T+{pt['age']} · 持有 {pt['raw_pct']:+.2f}%"
                         f" · 风控 {pt['net_pct']:+.2f}% " + (p.get("exit") or {}).get("reason", ""))
            if batch["day"] == str(day) and p.get("quantity") and not p.get("exit"):
                stop, target = exit_levels(p["entry"])
                lines.append(f"  模拟止损 ≤ {_trigger_price(stop, '止损')} · 止盈 ≥ {_trigger_price(target, '止盈')}")
    lines.extend(w for w in account["warnings"] if w.startswith(str(day)))
    if account["pause"]:
        lines.append(account["pause"])
    elif account["reduced"]:
        lines.append("本周限制新增仓位")
    return "\n".join(lines)


class DailyPickService:
    def __init__(self, config, *, daily=None, outcome=None, market=None, notifier=None, clock=None):
        self.config = config
        self.db = daily.db if daily else DatabaseManager.get_instance()
        self.daily = daily or StrategyEvaluationService(db_manager=self.db, top_n=5, benchmark_code="000300")
        self.capital = config.strategy_evaluation_capital
        self.cost = config.strategy_evaluation_cost_bps
        self.outcome = outcome or StrategyOutcomeService(db_manager=self.db, capital=self.capital, cost_bps=self.cost)
        self.market = market or DailyPickMarket()
        self.notifier = notifier
        self.clock = clock or (lambda: get_market_now("cn"))
        self.frame = None

    def _job(self, day, kind, work):
        stamp = utc_naive_now()
        key = (day, kind)
        with self.db.get_session() as session:
            row = session.get(DailyPickEvent, key)
            if row and row.status == "done":
                return json.loads(row.payload)
            exists = row is not None
        if exists:
            with self.db.session_scope() as session:
                changed = session.execute(update(DailyPickEvent).where(
                    DailyPickEvent.day == day, DailyPickEvent.kind == kind, DailyPickEvent.status != "done",
                    (DailyPickEvent.status == "failed") | (DailyPickEvent.updated_at < stamp - timedelta(minutes=25)),
                ).values(status="running", updated_at=stamp))
                if not changed.rowcount:
                    return None
        else:
            try:
                with self.db.session_scope() as session:
                    session.add(DailyPickEvent(day=day, kind=kind, status="running", updated_at=stamp))
            except IntegrityError:
                return None
        try:
            result = work()
            if result.get("retry"):
                raise ValueError("Daily verification pending")
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
            status = "done"
        except Exception as exc:
            logger.warning("Daily picks %s %s failed: %s", day, kind, type(exc).__name__)
            status, payload, result = "failed", "{}", None
        with self.db.session_scope() as session:
            changed = session.execute(update(DailyPickEvent).where(
                DailyPickEvent.day == day, DailyPickEvent.kind == kind, DailyPickEvent.updated_at == stamp,
            ).values(status=status, payload=payload, updated_at=utc_naive_now()))
            return result if changed.rowcount else None

    def _send_channel(self, day, kind, content, notifier, channel):
        # Keep the job key within the existing 32-character column, including risk_up_XXXXXX.
        key = f"{kind}_{channel.value}"

        def deliver():
            result = notifier.send_with_results(
                content, route_type="alert", bypass_digest=True, only_channel=channel,
                dedup_key=f"daily-picks-{day}-{key}", cooldown_key=f"daily-picks-{channel.value}",
            )
            if not getattr(result, "success", result is True):
                logger.warning("Daily picks %s %s rejected: %s", day, key, getattr(result, "status", "failed"))
                raise RuntimeError("Notification unavailable")
            return {"sent": True}

        return self._job(day, key, deliver)

    def _send(self, day, kind, content):
        from src.notification import NotificationChannel, NotificationService

        if kind == "weekly" and not self.config.strategy_evaluation_weekly_notify:
            return
        if kind in {"morning", "evening"} and not self.config.strategy_evaluation_daily_notify:
            return

        def deliver_all():
            notifier = self.notifier or NotificationService()
            allowed = notifier.get_channels_for_route("alert")
            receipts = {}
            for channel in (NotificationChannel.WECHAT, NotificationChannel.WECHAT_WORK_APP):
                if channel in allowed:
                    receipts[channel.value] = self._send_channel(day, kind, content, notifier, channel)
            if not receipts or not all(receipts.values()):
                raise RuntimeError("Incomplete WeCom delivery")
            return {"sent": True, "channels": list(receipts)}

        # Retain the aggregate key for the scheduler and previously completed jobs.
        return self._job(day, kind, deliver_all)

    def _prepare(self, day, previous):
        if self.daily.snapshot_provider == self.daily._load_snapshot:
            try:
                self.frame = (day, self.daily._load_snapshot(day))
            except Exception as exc:
                logger.warning("Pre-open snapshot warmup unavailable: %s", type(exc).__name__)
        return self.market.prepare(day, previous)

    def _draft(self, day, previous, prep):
        service = self.daily
        if self.frame is not None and self.frame[0] == day:
            frame = self.frame[1]
            service = StrategyEvaluationService(db_manager=self.db, top_n=5, snapshot_provider=lambda _: frame)
        run = service.run_daily(day)
        self.frame = None
        account = replay(read_events(self.db, previous), previous, self.capital)
        board = self.outcome.get_leaderboard("5d", window=20, as_of_date=previous)
        result = shortlist(run, prep, board, account, self.market, previous)
        return dict(**result, capital=account["capital"], fee_bps=self.cost, run_id=run["run_id"])

    def _preopen(self, day, previous, time):
        issued = read_events(self.db, day, start=day, kinds=["publish"]).get(day, {}).get("publish")
        if issued:
            if self.clock().date() == day and self.clock().strftime("%H:%M") < "09:30":
                self._send(day, "morning", morning(day, issued))
            return
        prep = self._job(day, "prepare", lambda: self._prepare(day, previous))
        if time < "09:00" or self.clock().date() != day or self.clock().strftime("%H:%M") >= "09:30":
            return
        draft = self._job(day, "draft", lambda: self._draft(day, previous, prep)) if prep else None
        now = self.clock()
        if now.date() != day or not "09:15" <= now.strftime("%H:%M") < "09:30":
            return
        if not draft and time < "09:25":
            return
        if not draft:
            draft = dict(picks=[], reason="盘前数据未就绪", regime="unknown", warnings=[],
                         capital=self.capital, fee_bps=self.cost)
        batch = self._job(day, "publish", lambda: dict(**draft, published_at=now.isoformat()))
        if batch and self.clock().strftime("%H:%M") < "09:30":
            self._send(day, "morning", morning(day, batch))

    def _inputs(self, day, previous):
        events = read_events(self.db, day)
        history = replay(events, previous, self.capital)
        if history["pending"]:
            raise ValueError("Previous session incomplete")
        codes = set(history["tracking"]) | {INDEX}
        codes.update(p["code"] for p in events.get(day, {}).get("publish", {}).get("picks", []))
        last = events.get(previous, {})
        prior = (last.get("verify") or last.get("close") or {}).get("bars", {})
        return codes, prior, events.get(day, {})

    def _opening(self, day, previous):
        codes, _, _ = self._inputs(day, previous)
        bars = self.market.live(day, codes)
        if codes - bars.keys():
            raise ValueError("Opening prices not ready")
        return dict(bars=bars)

    def _record_entries(self, day, bars, published, *, final=False):
        picks = [p for p in published.get("picks", []) if p.get("delayed_entry")]
        if not picks:
            return {}

        def collect():
            entries = {}
            for pick in picks:
                code = pick["code"]
                receipt = self._job(day, f"entry_{code}", lambda: self.market.sector_entry(day, pick, bars[code]))
                if receipt:
                    entries[code] = receipt
                elif final:
                    entries[code] = {"skip": "入场行情未核验"}
            if len(entries) != len(picks):
                raise ValueError("Waiting for sector entry prices")
            return entries

        return self._job(day, "sector_entry", collect)

    def _exit_alerts(self, day, time, account, bars):
        """Notify only live, sellable-age model positions. No changes to fills or NAV."""
        positions = [p for b in account["batches"] for p in b["picks"]
                     if p.get("quantity") and not p.get("exit") and p["age"] >= 1]
        if not positions:
            return set()

        def actions():
            values = self.market.actions(day, {p["code"] for p in positions})
            if values is None:
                raise ValueError("Corporate actions unavailable")
            return values

        adjustments = self._job(day, "exit_actions", actions)
        signals = read_events(self.db, day, start=day, kinds=[
            f"trigger_{p['code']}" for p in positions
        ]).get(day, {})
        triggered, due = set(), []
        for p in positions:
            code = p["code"]
            bar = bars.get(code)
            key = f"trigger_{code}"
            signal = signals.get(key)
            if not signal and bar and not bar.get("locked_down") and not bar.get("halted"):
                action = (adjustments or {}).get(code, {})
                # If ex-date data is unavailable, only use an unchanged previous close.
                prior = (p["previous"] - p["dividends"]) / p["multiplier"]
                if action or (bar.get("previous") and abs(prior - bar["previous"]) < 0.005):
                    reason, _, shares, dividends, _, close = exit_signal(p, {**bar, **action}, p["age"])
                    if reason:
                        stop, target = exit_levels(p["entry"], shares, dividends)
                        level = _trigger_price(stop if reason == "止损" else target, reason)
                        content = (
                            f"🔔 模拟退出提醒 · {reason} · {time}\n"
                            f"{p['name']} {code} · {p['day'][5:]} 入选 · T+{p['age']}\n"
                            f"盘中触及{reason}线 {level} · 检查价 {bar['close']:.2f}\n"
                            f"当前模拟涨跌 {pct(close, p['entry']):+.2f}%\n"
                            "仅提示触线，收盘复核，未实际下单。"
                        )
                        signal = self._job(day, key, lambda: {"content": content})
            if signal:
                triggered.add(code)
                self._send(day, f"exit_{code}", signal["content"])
            elif p["age"] >= HORIZON and time >= "14:30":
                note = ""
                if not bar or bar.get("halted"):
                    note = " · 暂无有效行情"
                elif bar.get("locked_down"):
                    note = " · 一字跌停，可能顺延"
                due.append(f"{p['name']} {code} · T+{p['age']}{note}")
        if due:
            content = "\n".join([f"⏰ 模拟持仓到期 · {day}", *due,
                                 "计划今日收盘模拟退出，停牌或一字跌停顺延。未实际下单。"])
            self._send(day, "expiry", content)
        return triggered

    def _check(self, day, previous, time):
        codes, _, today = self._inputs(day, previous)
        bars = self.market.live(day, codes)
        alerts = []
        if INDEX in bars and pct(bars[INDEX]["close"], bars[INDEX]["previous"]) <= -1.5:
            alerts.append(("market", "沪深300 跌幅达到 1.5%"))
        if time == "09:45" and INDEX in bars:
            def opening_review():
                index_change = pct(bars[INDEX]["close"], bars[INDEX]["previous"])
                return {"index_pct": index_change, "changes": {
                    p["code"]: pct(bars[p["code"]]["close"], bars[p["code"]]["previous"])
                    for p in today.get("publish", {}).get("picks", []) if p["code"] in bars}}
            self._job(day, "opening_review", opening_review)
        account = replay(read_events(self.db, day), day, self.capital)
        triggered = self._exit_alerts(day, time, account, bars)
        for batch in account["batches"][:6]:
            for p in batch["picks"]:
                code = p["code"]
                if code in triggered:
                    continue
                if p.get("delayed_entry") and not p.get("entry"):
                    continue
                if code not in bars or p.get("exit") or p.get("skip"):
                    continue
                bar = bars[code]
                change = pct(bar["close"], bar["previous"])
                if change <= -3:
                    alerts.append((code, f"{p['name']} 当日 {change:+.2f}%"))
                elif time == "09:45" and change >= 5:
                    alerts.append((f"up_{code}", f"{p['name']} 开盘异动 {change:+.2f}%"))
        if alerts:
            done = read_events(self.db, day, start=day, kinds=[f"risk_{k}" for k, _ in alerts]).get(day, {})
            for key, message in alerts:
                if f"risk_{key}" not in done:
                    self._send(day, f"risk_{key}", f"⚠️ 模拟观察 · {time}\n{message}")

    def _close(self, day, previous, verify):
        codes, prior, current = self._inputs(day, previous)
        result = self.market.closing(day, codes, prior, verify=verify, initial=current.get("close", {}).get("bars"))
        for code, quote in current.get("open", {}).get("bars", {}).items():
            if code != INDEX and code in result["bars"]:
                result["bars"][code].pop("limit_unknown", None)
                result["bars"][code]["up_open"] = quote.get("up_open", False)
                result["bars"][code]["open"] = quote["open"]
                if quote.get("previous"):
                    result["bars"][code]["previous"] = quote["previous"]
                if quote.get("up_limit"):
                    result["bars"][code]["up_limit"] = quote["up_limit"]
        published = current.get("publish", {})
        if any(p.get("delayed_entry") for p in published.get("picks", [])):
            entries = self._record_entries(day, result["bars"], published, final=verify)
            if not entries:
                raise ValueError("Sector entry missing at settlement")
        return result

    def _weekly(self, day, account):
        lines = [f"🏆 策略周报 · {day}"]
        values = [p["points"][5]["net_pct"] for batch in account["batches"] for p in batch["picks"]
                  if len(p["points"]) == 6 and date.fromisoformat(p["points"][5]["day"]) >= day - timedelta(days=day.weekday())]
        if values:
            lines.append(f"本周到期 {len(values)} 只 · 平均风控收益 {mean(values):+.2f}%")
        for cohort, label in COHORT_LABELS.items():
            board = self.outcome.get_leaderboard("5d", cohort=cohort, window=20, as_of_date=day)
            top = [f"{r.get('display_name') or r['strategy']} {r['net_excess_pct']:+.2f}%"
                   for r in board["items"] if r.get("rank")][:5]
            lines.append(f"【{label} · 近20批 T+5 净超额】\n" + ("\n".join(top) or "样本积累中"))
        self._send(day, "weekly", "\n".join(lines))

    def _retry_outcomes(self, day):
        review = latest_review(self.db)
        if not review or str(review.get("day")) != str(day) or review.get("status") != "completed":
            return {}
        if not review.get("counts", {}).get("overdue"):
            return {}
        horizons = sorted(set(self.config.strategy_evaluation_horizons) | {5})
        counts = self.outcome.run_due(day, horizons=horizons)
        updated = daily_health(self.db, day, review.get("close_saved"), {**counts, "overdue": self.outcome.overdue},
                               bool(review.get("week") and str(review["week"].get("end")) == str(day)))
        updated["underperforming"] = review.get("underperforming", [])
        finish_review(self.db, day, updated)
        return counts

    def _postclose(self, day, time):
        events = read_events(self.db, day)
        verify = time >= "16:30"
        if not events and not verify:
            return
        # A missed close can be repaired from daily bars, never by backdating a recommendation.
        for d in sessions_between(min(events), day) if events else []:
            if "verify" in events.get(d, {}):
                continue
            prev = resolve_historical_daily_bar_date("cn", d, "premarket")
            check = verify or d < day
            if not self._job(d, "verify" if check else "close", lambda: self._close(d, prev, check)):
                if not events.get(d, {}).get("close"):
                    break
        if verify:
            account = report(self.db, day, self.capital)
            message = evening(day, account) if account["batches"] else f"📊 {day} · 无已发布推荐，未模拟成交"
            if events and account["jobs"].get("verify") != "done":
                message += "\n日线复核待补，当前仅供参考"
            self._send(day, "evening", message)
            if account["jobs"].get("retry_outcomes") != "done":
                self._job(day, "retry_outcomes", lambda: self._retry_outcomes(day))
            if time >= "17:30" and account["jobs"].get("weekly") != "done":
                # Lookup to the next actual session. A short week can end before Friday.
                from src.core.trading_calendar import get_next_trading_date

                next_day = get_next_trading_date("cn", day)
                if (day.weekday() == 4 or
                        (next_day is not None and next_day.isocalendar()[:2] != day.isocalendar()[:2])):
                    self._weekly(day, account)

    def run(self, now):
        day, time = now.date(), now.strftime("%H:%M")
        previous = resolve_historical_daily_bar_date("cn", day, "premarket")
        if not previous:
            return
        if "08:45" <= time < "09:30":
            self._preopen(day, previous, time)
        elif "09:30" <= time < "09:45":
            opening = self._job(day, "open", lambda: self._opening(day, previous))
            if opening and time >= "09:35":
                current = read_events(self.db, day, kinds=["publish"], start=day).get(day, {})
                self._record_entries(day, opening["bars"], current.get("publish", {}))
        elif "15:15" <= time < "19:00":
            self._postclose(day, time)
        if "09:30" <= time <= "11:30" or "13:00" <= time < "15:00":
            self._check(day, previous, time)
