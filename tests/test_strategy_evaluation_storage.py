# -*- coding: utf-8 -*-
from datetime import date
import os

import pytest

from src.config import Config
from src.storage import DatabaseManager


@pytest.fixture()
def isolated_db(tmp_path):
    previous = os.environ.get("DATABASE_PATH")
    os.environ["DATABASE_PATH"] = str(tmp_path / "strategy-evaluation.db")
    Config.reset_instance()
    DatabaseManager.reset_instance()
    db = DatabaseManager.get_instance()
    try:
        yield db
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        if previous is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = previous


def test_run_and_picks_are_idempotent(isolated_db):
    run = isolated_db.upsert_strategy_evaluation_run({
        "run_id": "eval-20260819",
        "market": "cn",
        "selection_date": date(2026, 8, 19),
        "status": "running",
        "engine_version": "v1",
        "top_n": 5,
        "benchmark_code": "000300",
    })
    repeated = isolated_db.upsert_strategy_evaluation_run({
        **run,
        "status": "completed",
        "strategy_count": 11,
        "completed_strategy_count": 11,
    })
    assert repeated["id"] == run["id"]
    assert repeated["status"] == "completed"

    picks = [{"stock_code": "600036", "stock_name": "招商银行", "rank": 1, "final_score": 80.0}]
    assert isolated_db.replace_strategy_evaluation_picks("eval-20260819", "balanced_alpha", picks) == 1
    assert isolated_db.replace_strategy_evaluation_picks("eval-20260819", "balanced_alpha", picks) == 1
    stored = isolated_db.list_strategy_evaluation_picks(run_id="eval-20260819")
    assert [(row["strategy"], row["stock_code"], row["rank"]) for row in stored] == [
        ("balanced_alpha", "600036", 1),
    ]


def test_terminal_outcome_is_not_overwritten(isolated_db):
    isolated_db.upsert_strategy_evaluation_run({
        "run_id": "eval-20260819", "market": "cn", "selection_date": date(2026, 8, 19),
        "status": "completed", "engine_version": "v1", "top_n": 5, "benchmark_code": "000300",
    })
    isolated_db.replace_strategy_evaluation_picks(
        "eval-20260819", "balanced_alpha", [{"stock_code": "600036", "rank": 1}]
    )
    pick_id = isolated_db.list_strategy_evaluation_picks(run_id="eval-20260819")[0]["id"]
    pending = isolated_db.upsert_strategy_evaluation_outcome({
        "pick_id": pick_id, "horizon": "1d", "engine_version": "v1", "status": "pending",
    })
    evaluated = isolated_db.upsert_strategy_evaluation_outcome({
        **pending, "status": "evaluated", "stock_return_pct": 2.0, "excess_return_pct": 1.2,
    })
    repeated = isolated_db.upsert_strategy_evaluation_outcome({
        **evaluated, "status": "evaluated", "stock_return_pct": 99.0,
    })
    assert repeated["stock_return_pct"] == 2.0


def test_late_signals_and_delivery_receipts_use_real_stored_batches(isolated_db):
    from datetime import datetime
    from types import SimpleNamespace
    from src.services.strategy_outcome_service import StrategyOutcomeService
    from src.services.notification_digest_service import NotificationDigestService

    day = date(2026, 12, 10)
    run_id = "strategy-eval-dec10"
    isolated_db.upsert_strategy_evaluation_run({
        "run_id": run_id, "selection_date": day, "status": "completed",
        "completed_at": datetime(2026, 12, 10, 1, 30),
        "summary": {"cohort": "preopen_previous_close", "notification": {"status": "queued"}},
    })
    isolated_db.replace_strategy_evaluation_picks(run_id, "alpha", [{"stock_code": "600001"}])
    svc = StrategyOutcomeService(db_manager=isolated_db)
    assert svc.run_due(day, horizons=[1])["unable"] == 1
    assert svc.get_leaderboard("1d")["items"][0]["late_days"] == 1
    digest = NotificationDigestService(isolated_db)
    digest.record_event(content="全策略盘前选股", dedup_key=run_id)
    for ok in (False, True):
        sender = SimpleNamespace(send_with_results=lambda *a, **kw: SimpleNamespace(success=ok))
        digest.flush(slot="10:05", sender=sender)
        record = isolated_db.get_strategy_evaluation_run(run_id)["summary"]["notification"]
        assert record["status"] == ("sent" if ok else "failed")


def test_low_vol_reserves_until_exit_close_and_replaces_blocked_picks(isolated_db, monkeypatch):
    from datetime import datetime
    import pandas as pd
    from src.services.screening import selection
    from src.services.screening.config import Config as ScreeningConfig
    from src.services.screening.pipeline import screen
    from src.services.strategy_evaluation_scheduler import StrategyEvaluationScheduler
    from src.services.strategy_evaluation_service import StrategyEvaluationService

    strategy = selection.LOW_VOL_RULE
    # A 12/04 entry exits at the 12/11 close. It is still occupied at the 12/11 open.
    for day, code, hour in [(3, "600004", 1), (4, "600002", 1), (7, "600004", 2), (8, "600002", 1)]:
        isolated_db.upsert_strategy_evaluation_run({
            "run_id": f"prior-{day}", "selection_date": date(2026, 12, day),
            "status": "partial", "completed_at": datetime(2026, 12, day, hour, 27),
            "summary": {"cohort": "preopen_previous_close", "strategies": {
                strategy: [{"stock_code": code, "industry": "银行"}],
            }},
        })
    snapshot = pd.DataFrame([
        dict(code=f"6000{i:02d}", name=f"stock{i}", price=20, amount=2e8, total_mv=1e10,
             industry=sector)
        for i, sector in enumerate(["银行Ⅱ", "银行", "银行", "电力", "非白酒", "白酒Ⅱ", "白酒"], 1)
    ])
    snapshot.attrs.update(snapshot_mode="previous_close", bar_date="2026-12-10")
    cfg = ScreeningConfig.from_env(overrides={"INDUSTRY_PROVIDER": "none"})
    cfg.llm_max_candidates = 2
    cfg.portfolio_diversity_enabled = False
    ranked = snapshot.assign(screen_score=[99, 98, 97, 96, 95, 94, 93], reason="trend")
    monkeypatch.setattr(selection, "rank_candidates", lambda *args: ranked.copy())
    monkeypatch.setattr(selection, "low_vol_market_down", lambda sessions: False)
    options = dict(signal_date=date(2026, 12, 10), snapshot_df=snapshot, evaluation_db=isolated_db, config=cfg)
    first = screen(strategy, **options)
    assert [pick.code for pick in first.picks] == ["600001", "600004", "600005", "600006", "600007"]
    # Old duplicate entries count as one stock. The more recent one still blocks reentry.
    snapshot.attrs["bar_date"] = "2026-12-11"
    options["signal_date"] = date(2026, 12, 11)
    assert [p.code for p in screen(strategy, **options).picks][:2] == ["600001", "600004"]
    snapshot.attrs["bar_date"] = "2026-12-15"
    options["signal_date"] = date(2026, 12, 15)
    assert [p.code for p in screen(strategy, **options).picks][:2] == ["600001", "600002"]
    snapshot.attrs["bar_date"] = "2026-12-11"
    monkeypatch.setattr(selection, "low_vol_market_down", lambda sessions: True)
    service = StrategyEvaluationService(db_manager=isolated_db, strategy_loader=lambda: [strategy],
                                        snapshot_provider=lambda day: snapshot)
    batch = service.run_daily(date(2026, 12, 14))
    stored = isolated_db.get_strategy_evaluation_run(batch["run_id"])
    assert stored["status"] == "completed" and stored["summary"]["strategies"][strategy] == []
    assert "暂停新增" in StrategyEvaluationScheduler._daily_message(stored)


def test_close_recovery_records_missing_cohorts_and_survives_restart(isolated_db):
    from datetime import datetime
    from types import SimpleNamespace
    from src.services.strategy_evaluation_scheduler import StrategyEvaluationScheduler
    from src.services.strategy_outcome_service import StrategyOutcomeService
    from src.services.strategy_review_service import latest_review

    calls = []
    for minute in (11, 12):
        scheduler = StrategyEvaluationScheduler(
            config_provider=lambda: SimpleNamespace(strategy_evaluation_enabled=True,
                strategy_evaluation_daily_notify=False, strategy_evaluation_weekly_notify=False),
            daily_service=SimpleNamespace(save_close=lambda day: calls.append(day) or True),
            outcome_service=StrategyOutcomeService(db_manager=isolated_db),
            trading_day_provider=lambda d: d.weekday() < 5, task_launcher=lambda task: task(),
        )
        assert not scheduler.tick(datetime(2026, 12, 11, 15, minute))["errors"]
    assert calls == [date(2026, 12, 11)]
    report = latest_review(isolated_db)
    assert report["status"] == "completed" and "开盘未执行" in report["issues"]
    assert report["week"]["batches"] == 0
    scheduler.tick(datetime(2026, 12, 14, 15, 10))
    monday = latest_review(isolated_db)
    assert monday["day"] == date(2026, 12, 14) and monday["week"]["end"] == "2026-12-11"

    def offline(*args, **kwargs):
        raise RuntimeError("test channel offline")

    scheduler.notifier = SimpleNamespace(send_with_results=offline)
    scheduler.config_provider = lambda: SimpleNamespace(strategy_evaluation_enabled=True)
    scheduler.tick(datetime(2026, 12, 15, 15, 10))
    tuesday = latest_review(isolated_db)
    assert tuesday["notification"] == "failed" and tuesday["status"] == "completed"
    assert "开盘未执行" in tuesday["issues"] and "复盘通知发送失败" in tuesday["issues"]
