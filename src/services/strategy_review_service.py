"""Post-close diagnostics and weekly review from the existing evaluation and portfolio records."""

from datetime import date, timedelta
import json

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from src.services.strategy_evaluation_service import late_preopen
from src.storage import (
    NotificationDigestEvent, PortfolioAccount, PortfolioRiskBaseline, PortfolioRiskState,
    PortfolioTrade, StrategyDailyReview, StrategyEvaluationRun, utc_naive_now,
)

COHORT_LABELS = {
    "preopen_previous_close": "盘前",
    "opening_0945": "开盘",
    "intraday_1000": "盘中",
}


def claim_review(db, day: date) -> bool | None:
    """Return True for a claim, False for a completed day and None for a recent attempt."""
    now = utc_naive_now()
    try:
        with db.session_scope() as session:
            session.add(StrategyDailyReview(day=day, status="running", updated_at=now))
            session.flush()
        return True
    except IntegrityError:
        pass
    with db.session_scope() as session:
        claimed = session.execute(
            update(StrategyDailyReview).where(
                StrategyDailyReview.day == day,
                StrategyDailyReview.status != "completed",
                StrategyDailyReview.updated_at <= now - timedelta(minutes=15),
            ).values(status="running", updated_at=now)
        ).rowcount
        if claimed:
            return True
        return False if session.get(StrategyDailyReview, day).status == "completed" else None


def finish_review(db, day, report, status="completed"):
    with db.session_scope() as session:
        row = session.get(StrategyDailyReview, day)
        if not row:
            return
        row.status = status
        row.report = json.dumps(report, ensure_ascii=False)
        row.updated_at = utc_naive_now()


def latest_review(db):
    with db.get_session() as session:
        recent = session.scalars(select(StrategyDailyReview).order_by(StrategyDailyReview.day.desc()).limit(7)).all()
        if not recent:
            return None
        row = recent[0]
        report = json.loads(row.report)
        for candidate in recent:
            week = json.loads(candidate.report).get("week")
            if week and candidate.status == "completed":
                report["week"] = {**week, "end": candidate.day.isoformat()}
                break
        pending = session.scalar(select(func.count()).select_from(NotificationDigestEvent)
                                 .where(NotificationDigestEvent.sent_at.is_(None)))
        return {**report, "day": row.day, "status": row.status, "pending_messages": pending}


def daily_health(db, day, close_saved, counts, weekly):
    """Use observed batch/quote results. Do not infer successful channel delivery from queueing."""
    start = day - timedelta(days=day.weekday())
    issues = []
    if close_saved is False:
        issues.append("收盘快照未保存")
    if counts.get("unable"):
        issues.append(f"{counts['unable']} 项收益无法评测")
    if counts.get("overdue"):
        issues.append(f"{counts['overdue']} 项已到期仍缺数据")
    with db.get_session() as session:
        records = session.scalars(select(StrategyEvaluationRun).where(
            StrategyEvaluationRun.selection_date.between(start, day)
        )).all()
        runs = [db._strategy_eval_run_dict(r) for r in records]
        today = {r["summary"].get("cohort"): r for r in runs if r["selection_date"] == day}
        for cohort, name in COHORT_LABELS.items():
            run = today.get(cohort)
            if not run:
                issues.append(f"{name}未执行")
                continue
            summary = run["summary"]
            if run["status"] != "completed":
                issues.append(f"{name}未全部完成")
            if cohort != "preopen_previous_close" and not summary.get("benchmark_entry"):
                issues.append(f"{name}缺基准点位")
            if any(late_preopen(run, strategy) for strategy in summary.get("strategies", {})):
                issues.append("盘前有迟到策略")
            if (summary.get("notification") or {}).get("status") == "failed":
                issues.append(f"{name}推送失败")
        pending = session.scalar(select(func.count()).select_from(NotificationDigestEvent)
                                 .where(NotificationDigestEvent.sent_at.is_(None)))
        report = {"issues": issues, "close_saved": close_saved, "counts": counts,
                  "sources": sorted({r["summary"]["snapshot_source"] for r in today.values()
                                     if r["summary"].get("snapshot_source")}),
                  "pending_at_check": pending}
        if weekly:
            report["week"] = {
                "start": start.isoformat(), "batches": len(runs),
                "completed": sum(r["completed_strategy_count"] for r in runs),
                "failed": sum(r["failed_strategy_count"] for r in runs),
            }
    return report


def portfolio_week(db, day: date, account_id: int):
    """Read the account's executed ledger, never simulated selections."""
    start = day - timedelta(days=day.weekday())
    with db.get_session() as session:
        rows = session.execute(select(
            PortfolioTrade.symbol, PortfolioTrade.side, func.sum(PortfolioTrade.quantity)
        ).join(PortfolioAccount).where(
            PortfolioTrade.account_id == account_id, PortfolioAccount.is_active.is_(True),
            PortfolioTrade.trade_date.between(start, day),
        ).group_by(PortfolioTrade.symbol, PortfolioTrade.side).order_by(PortfolioTrade.symbol)).all()
        changes = {}
        for symbol, side, quantity in rows:
            changes[symbol] = changes.get(symbol, 0) + (quantity if side == "buy" else -quantity)
        baseline = session.get(PortfolioRiskBaseline, account_id)
        risk = session.scalar(select(PortfolioRiskState).filter_by(account_id=account_id))
        return {
            "start": start.isoformat(), "end": day.isoformat(),
            "net_trades": [{"symbol": symbol, "change": quantity} for symbol, quantity in changes.items()],
            "risk_state": risk.risk_state if risk and baseline and start <= baseline.day <= day else None,
        }
