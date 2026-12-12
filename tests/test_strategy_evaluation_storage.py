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
