"""Exercise the Shanghai clock, durable jobs and portfolio without network or a running server."""
from datetime import date, datetime
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.config import Config
from src.notification import NotificationChannel, NotificationService
from src.services.daily_pick_portfolio import INDEX, replay, select, sessions_between
from src.services.daily_pick_service import DailyPickService, morning, read_events, report
from src.services.strategy_evaluation_scheduler import StrategyEvaluationScheduler
from src.services.strategy_evaluation_service import StrategyEvaluationService
from src.storage import DatabaseManager

DAY = date(2026, 12, 8)
DAYS = sessions_between(DAY, date(2026, 12, 16))


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "picks.db"))
    Config.reset_instance()
    DatabaseManager.reset_instance()
    try:
        yield DatabaseManager.get_instance()
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()


def bar(price, **values):
    return {**dict.fromkeys(["open", "high", "low", "close", "previous"], price), **values}


def batch(*codes):
    return dict(picks=[dict(code=c, industry="银行", name=c) for c in codes],
                capital=100000, fee_bps=15, regime="neutral", reason="")


def tape():
    events = {d: {"close": {"bars": {INDEX: bar(4000, close=4040), "600036": bar(20)}}} for d in DAYS}
    events[DAY]["publish"] = batch("600036")
    return events


def test_stop_is_t_plus_one_with_gap_and_raw_path_continues_after_exit():
    events = tape()
    events[DAY]["close"]["bars"]["600036"] = bar(20, low=18, high=23)
    events[DAYS[1]]["close"]["bars"]["600036"] = bar(18, high=23)
    events[DAYS[5]]["close"]["bars"]["600036"] = bar(23)
    account = replay(events, DAYS[5], 100000)
    p = account["batches"][0]["picks"][0]
    assert p["quantity"] == 400
    assert p["exit"] == {"day": str(DAYS[1]), "price": 18, "reason": "止损"}
    assert [pt["age"] for pt in p["points"]] == list(range(6))
    assert p["points"][5]["raw_pct"] == 15 and p["points"][5]["excess_pct"] == 14
    assert p["points"][5]["net_pct"] < -10 and account["curve"][-1]["nav"] == 99188.6
    assert "600036" in replay(events, DAYS[4], 100000)["reservations"]
    assert not account["reservations"]


def test_split_dividend_and_blocked_exit_do_not_create_fictitious_losses():
    events = tape()
    for d in DAYS[1:]:
        events[d]["close"]["bars"]["600036"] = bar(9.5)
    events[DAYS[1]]["close"]["bars"]["600036"].update(split=1, dividend=1)
    events[DAYS[5]]["close"]["bars"]["600036"].update(locked_down=True)
    a = replay(events, DAYS[5], 100000)
    p = a["batches"][0]["picks"][0]
    assert p["points"][1]["raw_pct"] == 0 and p["exit"] is None
    assert a["reservations"] == {"600036": "银行"}
    b = replay(events, DAYS[6], 100000)
    assert b["batches"][0]["picks"][0]["exit"]["day"] == str(DAYS[6])
    assert b["curve"][-1]["cash"] == pytest.approx(99988.30)


def test_limits_gaps_and_deduplication():
    events = tape()
    events[DAY]["close"]["bars"]["600036"]["up_open"] = True
    a = replay(events, DAY, 100000)
    assert a["batches"][0]["picks"][0]["skip"] == "涨停开盘" and a["curve"][0]["cash"] == 100000
    pool = [dict(code=c, industry="银行", score=90) for c in ["600036", "600001", "600002"]]
    assert [p["code"] for p in select(pool, a)] == ["600001"]
    del events[DAYS[1]]
    assert replay(events, DAYS[4], 100000)["pending"] == str(DAYS[1])
    assert sessions_between(date(2026, 9, 30), date(2026, 10, 8)) == [date(2026, 9, 30), date(2026, 10, 8)]


class Quotes:
    def actions(self, day, codes):
        return {}

    def prepare(self, day, previous):
        return dict(news=["银行板块"], flows={"600036": 123}, down=False, suspended=[])

    def context(self, codes, previous):
        return {c: dict(industry="银行", news="业绩增长", announcement="回购") for c in codes}

    def live(self, day, codes):
        return {c: bar(4000 if c == INDEX else 20) for c in codes}

    def closing(self, day, codes, prior, **kwargs):
        return dict(bars=self.live(day, codes))


def test_scheduler_and_durable_publication_across_restart(db, monkeypatch):
    from src.services import strategy_evaluation_service as evaluation

    class SimTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

        @classmethod
        def utcnow(cls):
            return current.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    monkeypatch.setattr(evaluation, "datetime", SimTime)
    config = Config(daily_picks_enabled=True)
    pick = SimpleNamespace(code="600036", name="招商银行", industry="银行", screen_score=95, price=20,
                           final_score=96, board_heat_score=80, pe_ratio=8)
    daily = StrategyEvaluationService(db_manager=db, strategy_loader=lambda: ["trend"],
                                      snapshot_provider=lambda _: pd.DataFrame({"change_pct": [1.2]}),
                                      screen_runner=lambda *a, **kw: SimpleNamespace(picks=[pick]))
    channels = [NotificationChannel.WECHAT, NotificationChannel.WECHAT_WORK_APP]
    sent = {ch: [] for ch in channels}

    def send(content, **kw):
        assert kw["bypass_digest"]
        sent[kw["only_channel"]].append(content)
        return True

    def build():
        service = DailyPickService(config, daily=daily, market=Quotes(), clock=lambda: current,
                                   notifier=SimpleNamespace(send_with_results=send,
                                                            get_channels_for_route=lambda _: channels))
        return StrategyEvaluationScheduler(config_provider=lambda: config, daily_service=daily,
                                           task_launcher=lambda task: task(), picks_service=service)

    scheduler = build()
    monkeypatch.setattr(daily, "save_close", lambda _: True)
    monkeypatch.setattr("src.services.strategy_outcome_service.StrategyOutcomeService._market_bars",
                        lambda *a, **kw: pd.DataFrame())
    for day in DAYS[:6]:
        for hour, minute in [(8, 45), (9, 0), (9, 15), (9, 30), (15, 15), (16, 30), (17, 30)]:
            current = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))
            result = scheduler.tick(current)
            assert not result["errors"]
            if (hour, minute) == (9, 0):
                assert not read_events(db, day).get(day, {}).get("publish")
            if (hour, minute) == (9, 15):
                scheduler = build()
                scheduler.tick(current)
    data = report(db, DAYS[5], 100000)
    assert len(data["curve"]) == 6 and all(p["verified"] for p in data["curve"])
    assert data["batches"][-1]["picks"][0]["exit"]["reason"] == "到期"
    assert all(not b["picks"] for b in data["batches"][:-1])
    messages = sent[NotificationChannel.WECHAT]
    assert sent[NotificationChannel.WECHAT_WORK_APP] == messages
    assert len(messages) == 13 and "招商银行" in messages[0] and "T+5" in messages[-1]
    assert "模拟止损 ≤ 19.00 · 止盈 ≥ 22.00" in messages[1]
    assert not any("100000" in text or "股数" in text or "成本" in text for text in messages)
    assert not data["pending"] and json.dumps(data, allow_nan=False)


def test_morning_separates_quotes_and_keeps_each_risk_when_they_differ():
    from src.formatters import format_wechat_markdown

    first = dict(name="交通银行", code="601328", score=61.8, industry="银行", risk="偏高",
                 strategies=["大盘低估值防守"], watch_low=8.44, watch_high=8.78, breakout=8.87)
    second = dict(first, name="安井食品", code="603345", industry="食品加工", score=61.37,
                  strategies=["缩量回踩"], watch_low=90.87, watch_high=94.57, breakout=95.5)
    signal = dict(picks=[first, second], reason="", warnings=["部分策略缺失"])
    text = morning(DAY, signal)
    assert text.count("风险偏高") == 1
    year_end = morning(date(2026, 12, 31), signal)
    assert "01-04 起监测 · 01-08 收盘到期" in year_end
    assert "止损 −5%" in year_end and "止盈 +10%" in year_end
    assert "8.87\n\n02  安井食品 603345" in text
    assert "90.87 – 94.57\n突破参考　95.50" in text
    assert text.endswith("• 部分策略缺失")
    assert format_wechat_markdown(text) == text

    second["risk"] = "一般"
    text = morning(DAY, signal)
    assert "银行 · 风险偏高" in text and "食品加工 · 风险一般" in text
    empty = morning(DAY, dict(picks=[], reason="大盘持续下跌", warnings=[]))
    assert "大盘持续下跌" in empty and "按开盘价模拟" not in empty


def test_no_late_publication_or_retry_and_failed_verification_recovers(db):
    current = datetime(2026, 12, 8, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    cfg = Config(daily_picks_enabled=True, strategy_evaluation_daily_notify=False)
    svc = DailyPickService(cfg, market=Quotes(), clock=lambda: current)
    svc.run(current.replace(hour=9, minute=15))
    assert not read_events(db, DAY).get(DAY, {}).get("publish")
    assert svc._job(DAY, "verify", lambda: {"retry": True}) is None
    assert report(db, DAY, 100000)["jobs"]["verify"] == "failed"
    assert svc._job(DAY, "verify", lambda: tape()[DAY]["close"])["bars"][INDEX]["open"] == 4000
    assert svc._job(DAY, "verify", lambda: {})["bars"][INDEX]["open"] == 4000


def test_multi_day_limits_and_risk_lock():
    events = {}
    for i, day in enumerate(DAYS):
        codes = [str(600001 + j) for j in range(2 * (i + 1))]
        signals = batch(*codes[-2:])
        for p in signals["picks"]:
            p["industry"] = str(i)
        bars = {c: bar(10) for c in codes}
        bars[INDEX] = bar(4000)
        events[day] = {"publish": signals, "close": {"bars": bars}}
    a = replay(events, DAYS[5], 100000)
    assert a["curve"][4]["cash"] >= 20000
    assert sum(p["quantity"] * 10 for p in a["batches"][-1]["picks"]) <= 100000 / 6
    for d in DAYS[2:]:
        for c, b in events[d]["close"]["bars"].items():
            if c != INDEX:
                b.update(low=7, close=7, locked_down=True)
    b = replay(events, DAYS[2], 100000)
    assert b["pause"] == "组合回撤锁定" and b["reduced"]
    c = replay(events, DAYS[3], 100000)
    assert not any(p["quantity"] for p in c["batches"][0]["picks"])


def test_decline_or_missing_suspension_data_yields_observation_only():
    from src.services.daily_pick_selection import shortlist

    for down, suspended in ((True, []), (None, []), (False, None)):
        result = shortlist({"summary": {"market_regime": "up"}, "status": "completed"},
                           {"down": down, "suspended": suspended}, {}, {"pause": ""}, Quotes(), DAY)
        assert not result["picks"] and result["reason"]


def test_api_reads_only_published_batches_and_hides_disabled_portfolio(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.deps import get_config_dep, get_database_manager
    from api.v1.endpoints import screening

    monkeypatch.setattr("src.core.trading_calendar.get_market_now", lambda _: datetime(2026, 12, 8, 9, 15))
    config = Config(daily_picks_enabled=True)
    svc = DailyPickService(config)
    app = FastAPI()
    app.include_router(screening.router)
    app.dependency_overrides[get_database_manager] = lambda: db
    app.dependency_overrides[get_config_dep] = lambda: config
    client = TestClient(app)
    svc._job(DAY, "draft", lambda: {"sensitive": "unpublished"})
    result = client.get("/evaluation/daily-picks").json()
    assert result["batches"] == [] and "unpublished" not in json.dumps(result)
    svc._job(DAY, "publish", lambda: batch("600036"))
    assert client.get("/evaluation/daily-picks").json()["batches"][0]["picks"][0]["points"] == []
    config.daily_picks_enabled = False
    assert client.get("/evaluation/daily-picks").json() == {"enabled": False}


def test_open_review_deduplicates_each_direction_without_changing_morning(db):
    cfg = Config(daily_picks_enabled=True)
    messages = []

    class Moving(Quotes):
        def live(self, day, codes):
            result = super().live(day, codes)
            result["600036"]["close"] = 21.2 if not messages else 19
            return result

    svc = DailyPickService(cfg, market=Moving(), notifier=SimpleNamespace(
        get_channels_for_route=lambda _: [NotificationChannel.WECHAT_WORK_APP],
        send_with_results=lambda text, **kw: messages.append(text) or True))
    svc._job(DAY, "publish", lambda: batch("600036"))
    for minute in [45, 46, 47]:
        svc.run(datetime(2026, 12, 8, 9, minute, tzinfo=ZoneInfo("Asia/Shanghai")))
    assert len(messages) == 2 and "开盘异动" in messages[0] and "-5.00%" in messages[1]
    assert report(db, DAY, 100000)["opening_review"]["changes"]["600036"] == 6
    assert read_events(db, DAY)[DAY]["publish"] == batch("600036")


def test_worker_config_reload_keeps_previous_close_until_screening(db, monkeypatch):
    from src.services.daily_pick_market import DailyPickMarket

    current = datetime(2026, 12, 8, 8, 45, tzinfo=ZoneInfo("Asia/Shanghai"))
    calls = []

    def previous_close(self, day, **kwargs):
        calls.append(day)
        return pd.DataFrame({"change_pct": [0.3]})

    monkeypatch.setattr(StrategyEvaluationService, "_load_snapshot", previous_close)
    monkeypatch.setattr(StrategyEvaluationService, "_load_strategies", staticmethod(lambda: {"trend": "preopen_previous_close"}))
    monkeypatch.setattr(StrategyEvaluationService, "_screen", lambda *a, **kw: SimpleNamespace(picks=[]))
    monkeypatch.setattr(DailyPickMarket, "prepare", Quotes.prepare)
    monkeypatch.setattr("src.services.daily_pick_service.get_market_now", lambda _: current)
    scheduler = StrategyEvaluationScheduler(config_provider=lambda: Config(daily_picks_enabled=True),
                                           task_launcher=lambda task: task())
    scheduler.tick(current)
    current = current.replace(hour=9, minute=0)
    assert not scheduler.tick(current)["errors"]
    assert read_events(db, DAY, kinds=["draft"])[DAY]["draft"]["regime"] == "neutral"
    assert calls == [DAY]


def test_disclosures_match_issuer_page_and_time_and_fallback_only_for_missing(monkeypatch):
    from src.services.screening import candidate_context as ctx, snapshot

    now = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(ctx, "get_market_now", lambda _: now)
    pages, fallback = [], []

    def fetch(url, params, timeout):
        pages.append(params["page_index"])
        notice = dict(codes=[{"stock_code": "600036"}], notice_date="2026-12-15", title="分红")
        rows = [notice, notice, dict(notice, title="未来消息", display_time="2026-12-16 10:00:00:000"),
                dict(notice, title="旧消息", notice_date="2025-10-01"),
                dict(notice, title="其他股票", codes=[{"stock_code": "600519"}])]
        if pages[-1] == 2:
            rows = [dict(notice, title="减持", notice_date="2026-12-14")]
        return SimpleNamespace(json=lambda: {"success": 1, "data": {"list": rows, "total_hits": 101}})

    def sina(code, kind, stamp):
        fallback.append(code)
        return [(stamp, "股东会")]

    monkeypatch.setattr(snapshot, "_eastmoney_get", fetch)
    monkeypatch.setattr(ctx, "_sina_titles", sina)
    summaries = ctx.candidate_announcements({"600036", "000975"})
    assert summaries == {"600036": "2026-12-15 分红 | 2026-12-14 减持", "000975": "股东会"}
    assert pages == [1, 2] and fallback == ["000975"]
    assert "减持" in ctx.classify_negative_events({"announcement": summaries["600036"]})


def test_sina_recovers_403_and_stale_news_without_accepting_wrong_issuer(monkeypatch):
    import akshare as ak
    from src.services.screening import candidate_context as ctx, snapshot

    now = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(ctx, "get_market_now", lambda _: now)
    monkeypatch.setattr(ak, "stock_news_em", lambda symbol: pd.DataFrame([
        {"发布时间": "2026-12-08 12:00:00", "新闻标题": "行业增长"},
        {"发布时间": "2026-12-16 15:00:00", "新闻标题": "盘后新闻"},
    ]))

    def denied(*a, **kw):
        raise ctx.requests.HTTPError("403")

    def page(url, timeout):
        news = "AllNewsStock" in url
        stamp = "2026-12-16 08:30" if news else "2026-12-15"
        title = "中标" if news else "立案"
        html = f"""<title>测试(600036)</title><div id="con02-7"><div class="datelist"><ul>
        {stamp}&nbsp;<a href="/detail?stockid=600036&amp;id=1">{title}</a></ul></div></div>"""
        return SimpleNamespace(content=html.encode("gb18030"), raise_for_status=lambda: None)

    monkeypatch.setattr(snapshot, "_eastmoney_get", denied)
    monkeypatch.setattr(ctx.requests, "get", page)
    assert ctx.candidate_announcements({"600036", "000975"}) == {"600036": "2026-12-15 新浪 立案"}
    news = ctx.fetch_stock_news_summary("600036")
    assert news.startswith("2026-12-16 08:30 新浪 中标") and "行业增长" in news and "盘后新闻" not in news


def test_daily_market_does_not_treat_news_as_authoritative_disclosures(monkeypatch):
    from src.services import daily_pick_market as market

    monkeypatch.setattr(market, "published_reports", lambda *_: pd.DataFrame())
    monkeypatch.setattr(market, "candidate_announcements", lambda codes: {"000975": "股东会"})
    monkeypatch.setattr(market, "collect_candidate_context",
                        lambda *a, **kw: ([{"code": "600036", "news": "中标"}], []))
    result = market.DailyPickMarket().context({"600036", "000975"}, DAY)
    assert set(result) == {"000975"} and result["000975"]["announcement"] == "股东会"


@pytest.mark.parametrize("failing", [NotificationChannel.WECHAT, NotificationChannel.WECHAT_WORK_APP])
def test_partial_delivery_retries_only_failed_wecom_channel_across_restart(db, monkeypatch, failing):
    from src import notification
    from src.notification_noise import reset_notification_noise_state

    config = Config(daily_picks_enabled=True, notification_cooldown_seconds=60,
                    notification_dedup_ttl_seconds=60, notification_digest_enabled=True)
    monkeypatch.setattr(notification, "get_config", lambda: config)
    channels = [NotificationChannel.WECHAT, NotificationChannel.WECHAT_WORK_APP, NotificationChannel.EMAIL]
    calls = []
    reset_notification_noise_state()

    def service():
        notifier = NotificationService()
        monkeypatch.setattr(notifier, "_available_channels", channels)

        def attempt(channel):
            calls.append(channel)
            return channel != failing or calls.count(channel) > 1

        monkeypatch.setattr(notifier, "send_to_wechat", lambda *a, **kw: attempt(NotificationChannel.WECHAT))
        monkeypatch.setattr(notifier, "send_to_wechat_work_app",
                            lambda *a, **kw: attempt(NotificationChannel.WECHAT_WORK_APP))
        monkeypatch.setattr(notifier, "send_to_email", lambda *a, **kw: attempt(NotificationChannel.EMAIL))
        return DailyPickService(config, notifier=notifier)

    try:
        assert service()._send(DAY, "morning", "盘前模拟推荐") is None
        assert report(db, DAY, 100000)["jobs"]["morning"] == "failed"
        assert calls == channels[:2]
        service()._send(DAY, "morning", "盘前模拟推荐")
        service()._send(DAY, "morning", "盘前模拟推荐")
        assert calls == [*channels[:2], failing]
        assert report(db, DAY, 100000)["jobs"]["morning"] == "done"
    finally:
        reset_notification_noise_state()


def test_picks_respect_route_and_legacy_receipts(db):
    cfg = Config(daily_picks_enabled=True)
    sent = []
    notifier = SimpleNamespace(
        get_channels_for_route=lambda _: [NotificationChannel.EMAIL, NotificationChannel.WECHAT_WORK_APP],
        send_with_results=lambda text, **kw: sent.append(kw["only_channel"]) or True,
    )
    service = DailyPickService(cfg, notifier=notifier)
    service._job(DAY, "morning", lambda: {"sent": True})
    service._send(DAY, "morning", "已发送的早报")
    service._send(DAY, "evening", "模拟推荐复盘")
    assert sent == [NotificationChannel.WECHAT_WORK_APP]
    cfg.strategy_evaluation_weekly_notify = False
    service._send(DAY, "weekly", "周榜")
    assert sent == [NotificationChannel.WECHAT_WORK_APP]


def test_sector_gap_and_delayed_entry_dont_change_other_open_fills(db, monkeypatch):
    from src.services import daily_pick_market
    from src.services.daily_pick_market import DailyPickMarket

    cfg = Config(daily_picks_enabled=True)
    quotes = Quotes()
    quotes.sector_entry = DailyPickMarket().sector_entry
    opening = {INDEX: bar(4000), "600036": bar(20), "000066": bar(10.3, previous=10), "002384": bar(21, up_limit=23.1)}
    quotes.live = lambda *_: opening
    quotes.closing = lambda *a, **kw: {"bars": {**opening, "002384": bar(21, high=30, close=22)}}
    calls = []

    def minutes(code, day, opening_price):
        calls.append(code)
        if len(calls) == 1:
            raise ValueError("Not available yet")
        return 21.5

    monkeypatch.setattr(daily_pick_market, "sector_entry_price", minutes)
    svc = DailyPickService(cfg, market=quotes)
    published = batch("002384", "000066", "600036")
    for p in published["picks"][:2]:
        p["delayed_entry"] = True
    svc._job(DAY, "publish", lambda: published)
    start = datetime(2026, 12, 8, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    svc.run(start)

    def picks():
        return report(db, DAY, 100000)["batches"][0]["picks"]

    before = picks()
    assert before[0]["entry"] is None and before[2]["entry"] == 20 and not calls
    svc.run(start.replace(minute=35))
    assert picks()[0]["entry"] is None
    svc.run(start.replace(minute=36))
    svc.run(start.replace(hour=15, minute=15))
    after = picks()
    assert calls == ["002384", "002384"]
    assert after[0]["entry"] == 21.5 and after[0]["points"][0]["raw_pct"] == 2.3256
    assert after[0]["max_gain_pct"] == 2.3256
    assert after[1]["quantity"] == 0 and "高开" in after[1]["skip"]
    assert after[2]["entry"] == 20 and after[2]["quantity"] == before[2]["quantity"]


def test_entry_uses_same_day_second_sina_bar_only(monkeypatch):
    from src.services.screening import daily
    frame = pd.DataFrame({
        "date": ["2026-12-07 09:40:00", "2026-12-08 09:35:00", "2026-12-08 09:40:00"],
        "open": [15, 11, 12], "volume": [100, 100, 200],
    })
    monkeypatch.setattr(daily, "_sina_bars", lambda *a, **kw: frame)
    assert daily.sector_entry_price("600036", DAY, 11) == 12
    with pytest.raises(ValueError, match="disagree"):
        daily.sector_entry_price("600036", DAY, 10)
    frame = frame.drop(index=2)
    with pytest.raises(ValueError, match="Missing"):
        daily.sector_entry_price("600036", DAY, 11)


def test_combined_signal_marks_only_new_rotation_picks_for_delayed_entry():
    from src.services.daily_pick_selection import shortlist

    prior = Quotes().prepare(DAY, DAY)
    item = dict(stock_name="招商银行", stock_code="600036", industry="银行", auction_price=20,
                screen_score=95, board_heat_score=80, pe_ratio=8, strategy_version="1.1")
    other = dict(item, stock_code="600001", stock_name="示例")
    run = dict(status="completed", selection_date=DAY, summary=dict(
        market_regime="up", strategies={"trend": [item, other], "sector_rotation": [item]}))
    result = shortlist(run, prior, {"items": []}, {"pause": "", "reservations": {}, "capital": 100000},
                       Quotes(), DAY)
    assert {p["code"]: p["delayed_entry"] for p in result["picks"]} == {"600036": True, "600001": False}
    assert morning(DAY, result).count("高开≥3%") == 1
    item["strategy_version"] = "1.0"
    old = shortlist(run, prior, {"items": []}, {"pause": "", "reservations": {}, "capital": 100000},
                    Quotes(), DAY)
    assert not any(p["delayed_entry"] for p in old["picks"])


def test_intraday_exit_signals_survive_restart_allow_expiry_and_ignore_same_day(db):
    cfg = Config(daily_picks_enabled=True)
    sent = []
    notifier = SimpleNamespace(get_channels_for_route=lambda _: [NotificationChannel.WECHAT],
                               send_with_results=lambda text, **kw: sent.append(text) or True)

    class Live(Quotes):
        def live(self, day, codes):
            prices = super().live(day, codes)
            prices['600036'] = bar(20, low=18, high=21)
            prices['000066'] = bar(20, high=23)
            prices['002384'] = bar(20, high=24, low=18)
            return prices

    def worker():
        return DailyPickService(cfg, market=Live(), notifier=notifier)

    def tick(d, h, m):
        worker().run(datetime(d.year, d.month, d.day, h, m, tzinfo=ZoneInfo("Asia/Shanghai")))

    positions = batch("600036", "000066", "600001")
    svc = worker()
    svc._job(DAY, "publish", lambda: positions)
    for d in DAYS[:5]:
        svc._job(d, "verify", lambda: {"bars": Quotes().live(d, {INDEX, '600036', '000066', '600001'})})
    svc._job(DAYS[5], "publish", lambda: batch("002384"))
    tick(DAYS[5], 9, 30)
    tick(DAYS[5], 14, 29)
    assert len(sent) == 2
    assert "止损" in sent[0] and "19.00" in sent[0]
    assert "止盈" in sent[1] and "22.00" in sent[1]
    tick(DAYS[5], 14, 30)
    tick(DAYS[5], 14, 31)
    assert len(sent) == 3 and "到期" in sent[2] and "600001" in sent[2]
    assert not any("002384" in text or "股数" in text or "本金" in text for text in sent)
    assert not any(p.get("exit") for b in report(db, DAYS[5], 100000)["batches"] for p in b["picks"])


def test_intraday_exit_adjusts_for_dividends_and_does_not_claim_locked_fills(db):
    cfg = Config(daily_picks_enabled=True)
    sent = []
    notifier = SimpleNamespace(get_channels_for_route=lambda _: [NotificationChannel.WECHAT],
                               send_with_results=lambda text, **kw: sent.append(text) or True)
    market = Quotes()
    market.actions = lambda *_: {"600036": {"split": 1, "dividend": 1}}
    svc = DailyPickService(cfg, market=market, notifier=notifier)
    a = replay(tape(), DAYS[1], 100000)
    svc._exit_alerts(DAYS[2], "10:00", a, {"600036": bar(9.5)})
    svc._exit_alerts(DAYS[2], "10:01", a, {"600036": bar(8, locked_down=True)})
    assert not sent
    svc._exit_alerts(DAYS[2], "10:02", a, {"600036": bar(9.5, high=10.6)})
    assert len(sent) == 1 and "止盈" in sent[0] and "10.50" in sent[0]


def test_exit_lines_use_tradable_cents_and_maturity_is_not_a_sale():
    from src.services.daily_pick_service import evening
    from src.services.daily_pick_portfolio import exit_signal

    events = tape()
    events[DAY]["close"]["bars"]["600036"] = bar(12.03)
    account = replay(events, DAY, 100000)
    text = evening(DAY, account)
    assert "止损 ≤ 11.42" in text and "止盈 ≥ 13.24" in text
    p = account["batches"][0]["picks"][0]
    assert not exit_signal(p, bar(12, low=11.43, high=13.23), 5)[0]
    assert exit_signal(p, bar(12, low=11.42), 1)[0] == "止损"
    assert exit_signal(p, bar(12, high=13.24), 1)[0] == "止盈"
