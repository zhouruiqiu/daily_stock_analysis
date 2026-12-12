# -*- coding: utf-8 -*-
from datetime import date
from types import SimpleNamespace

import pandas as pd

from src.services.strategy_evaluation_service import StrategyEvaluationService


class _Db:
    def __init__(self):
        self.run = None
        self.picks = {}

    def upsert_strategy_evaluation_run(self, payload):
        self.run = {"id": 1, **payload}
        return self.run

    def replace_strategy_evaluation_picks(self, run_id, strategy, picks):
        self.picks[strategy] = list(picks)
        return len(picks)


def test_daily_run_shares_snapshot_and_isolates_strategy_failure():
    snapshot = pd.DataFrame([{"code": "600036", "name": "招商银行", "price": 40.0}])
    calls = []

    def runner(strategy, *, snapshot_df, max_output, **kwargs):
        calls.append((strategy, id(snapshot_df), kwargs))
        if strategy == "broken":
            raise RuntimeError("bad strategy")
        return SimpleNamespace(
            picks=[SimpleNamespace(code="600036", name="招商银行", screen_score=80, final_score=81)],
            strategy_version="1.0", snapshot_source="tushare", degradation=[],
        )

    db = _Db()
    service = StrategyEvaluationService(
        db_manager=db,
        strategy_loader=lambda: ["alpha", "broken", "beta"],
        snapshot_provider=lambda selection_date: snapshot,
        screen_runner=runner,
        top_n=5,
    )

    result = service.run_daily(date(2026, 8, 19))

    assert result["status"] == "partial"
    assert result["completed_strategy_count"] == 2
    assert result["failed_strategy_count"] == 1
    assert len(result["engine_version"]) <= 32
    assert {snapshot_id for _, snapshot_id, _ in calls} == {id(snapshot)}
    assert all(call[2]["use_llm"] is False for call in calls)
    assert set(db.picks) == {"alpha", "beta"}


def test_run_cohort_only_evaluates_matching_strategies_and_records_entry_price():
    snapshot = pd.DataFrame([{"code": "600036", "name": "招商银行", "price": 40.0}])

    def runner(strategy, **kwargs):
        return SimpleNamespace(
            picks=[SimpleNamespace(code="600036", name="招商银行", price=40.5, screen_score=80, final_score=81)],
            strategy_version="1.0",
        )

    db = _Db()
    service = StrategyEvaluationService(
        db_manager=db,
        strategy_loader=lambda: {
            "alpha": "preopen_previous_close",
            "dragon": "opening_0945",
        },
        snapshot_provider=lambda selection_date: snapshot,
        screen_runner=runner,
    )

    result = service.run_cohort(date(2026, 8, 19), "opening_0945")

    assert result["cohort"] == "opening_0945"
    assert len(result["engine_version"]) <= 32
    assert result["strategy_count"] == 1
    assert set(db.picks) == {"dragon"}
    assert db.picks["dragon"][0]["auction_price"] == 40.5
    assert db.run["summary"]["cohort"] == "opening_0945"


def test_notification_status_is_persisted_in_run_summary():
    db = _Db()
    service = StrategyEvaluationService(
        db_manager=db,
        strategy_loader=lambda: {"alpha": "preopen_previous_close"},
        snapshot_provider=lambda selection_date: pd.DataFrame(),
        screen_runner=lambda strategy, **kwargs: SimpleNamespace(picks=[], strategy_version="1"),
    )
    result = service.run_daily(date(2026, 8, 19))

    service.record_notification_status(result, success=False, error="all channels failed")

    assert db.run["summary"]["notification"] == {
        "status": "failed",
        "error": "all channels failed",
    }


def test_intraday_cohort_requests_realtime_snapshot_mode():
    requested = []

    def snapshot_provider(selection_date, *, cohort):
        requested.append(cohort)
        frame = pd.DataFrame()
        frame.attrs["snapshot_mode"] = "realtime"
        return frame

    service = StrategyEvaluationService(
        db_manager=_Db(),
        strategy_loader=lambda: {"capital_heat": "intraday_1000"},
        snapshot_provider=snapshot_provider,
        screen_runner=lambda strategy, **kwargs: SimpleNamespace(picks=[], strategy_version="1"),
    )

    service.run_cohort(date(2026, 8, 19), "intraday_1000")

    assert requested == ["intraday_1000"]


def test_failed_snapshot_closes_the_run_without_publishing_provider_errors():
    from src.services.strategy_evaluation_scheduler import StrategyEvaluationScheduler
    from src.services.notification_digest_service import infer_event_type

    def unavailable(day):
        raise RuntimeError("502 Bad Gateway https://example.invalid/provider")

    db = _Db()
    service = StrategyEvaluationService(
        db_manager=db, strategy_loader=lambda: ["alpha", "beta"], snapshot_provider=unavailable,
    )
    result = service.run_daily(date(2026, 8, 19))
    assert db.run["status"] == "failed" and db.run["failed_strategy_count"] == 2
    message = StrategyEvaluationScheduler._daily_message(result)
    assert "行情不可用" in message and "https" not in message
    assert infer_event_type(message) == "strategy_evaluation"


def test_cohort_uses_required_volume_ratio_and_prior_exchange_session(monkeypatch):
    from src.services.screening import snapshot
    from src.services.screening.config import get_screening_env_value

    calls = []

    def fetch(source):
        calls.append((source, get_screening_env_value("TUSHARE_TRADE_DATE")))
        frame = pd.DataFrame([{"name": "A", "code": "600001", "change_pct": 1, "price": 12,
                               "amount": 1500000, "total_mv": 1e9, "turnover_rate": 2, "pe_ratio": 8,
                               "pb_ratio": 2}])
        if source != "sina":
            frame["volume_ratio"] = 2
        frame.attrs["snapshot_mode"] = "eod" if source == "tushare" else "realtime"
        return frame

    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    monkeypatch.setenv("SNAPSHOT_SOURCE_PRIORITY", "tushare,sina,efinance")
    monkeypatch.setattr(snapshot, "fetch_cn_snapshot", fetch)
    monkeypatch.setattr(snapshot, "_SOURCE_HEALTH", {})
    monkeypatch.setattr(StrategyEvaluationService, "_benchmark_entry", lambda self: 4200.0)
    service = StrategyEvaluationService(db_manager=_Db())
    for cohort in ("opening_0945", "intraday_1000"):
        frame = service._load_snapshot(date(2026, 8, 17), cohort=cohort)
        assert frame.attrs["snapshot_source"] == "efinance"
        assert frame.attrs["benchmark_entry"] == 4200.0
    service._load_snapshot(date(2026, 8, 17))
    assert calls[0][0] == "sina"
    assert calls[-1] == ("tushare", "20260814")


def test_etf_is_independent_and_preopen_retry_preserves_successful_picks():
    db = _Db()
    db.get_strategy_evaluation_run = lambda _: db.run
    calls = []

    def run(strategy, **kwargs):
        calls.append(strategy)
        return SimpleNamespace(picks=[SimpleNamespace(code="510300" if strategy == "etf_rotation" else "600036")])

    service = StrategyEvaluationService(
        db_manager=db, strategy_loader=lambda: ["alpha", "etf_rotation"],
        snapshot_provider=lambda day: (_ for _ in ()).throw(TimeoutError()), screen_runner=run,
    )
    day = date(2026, 8, 19)
    first = service.run_daily(day)
    assert first["status"] == "partial"
    assert first["summary"]["failures"] == {"alpha": "snapshot_unavailable"}
    service.snapshot_provider = lambda day: pd.DataFrame([{"code": "600036"}])
    assert service.run_daily(day)["status"] == "completed"
    assert service.run_daily(day)["completed_strategy_count"] == 2
    assert calls == ["etf_rotation", "alpha"]
    assert db.picks["etf_rotation"][0]["stock_code"] == "510300"


def test_intraday_retry_cannot_mix_entry_prices():
    db = _Db()
    db.get_strategy_evaluation_run = lambda _: db.run
    snap = pd.DataFrame()
    snap.attrs["benchmark_entry"] = 4200

    def run(strategy, **kwargs):
        if strategy == "missing":
            raise RuntimeError("no data")
        return SimpleNamespace(picks=[SimpleNamespace(code="600036", price=32)])

    service = StrategyEvaluationService(
        db_manager=db, strategy_loader=lambda: dict.fromkeys(["alpha", "missing"], "intraday_1000"),
        snapshot_provider=lambda day: snap, screen_runner=run,
    )
    day = date(2026, 8, 19)
    assert service.run_cohort(day, "intraday_1000")["status"] == "partial"
    snap.attrs["benchmark_entry"] = 4400
    assert service.run_cohort(day, "intraday_1000")["summary"]["benchmark_entry"] == 4200


def test_empty_tushare_calendar_uses_the_last_completed_session(monkeypatch):
    from src.services.screening.config import screening_runtime_env
    from src.services.screening.snapshot import _resolve_tushare_trade_date

    pro = SimpleNamespace(trade_cal=lambda **kwargs: pd.DataFrame())
    monkeypatch.setattr("src.core.trading_calendar.get_effective_trading_date", lambda market: date(2026, 8, 14))
    with screening_runtime_env({}):
        assert _resolve_tushare_trade_date(pro) == "20260814"
