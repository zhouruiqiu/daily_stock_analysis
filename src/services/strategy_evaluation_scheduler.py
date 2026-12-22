# -*- coding: utf-8 -*-
"""Wall-clock scheduler for strategy cohorts and outcome evaluation."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from src.core.trading_calendar import is_market_open
from src.services.strategy_evaluation_service import StrategyEvaluationService, strategy_display_names, late_preopen
from src.services.strategy_review_service import COHORT_LABELS, claim_review, daily_health, finish_review
from src.services.strategy_outcome_service import StrategyOutcomeService
from src.services.screening.selection import delayed_sector_entry

logger = logging.getLogger(__name__)

COHORT_SCHEDULE = {
    "09:25": "preopen_previous_close",
    "09:45": "opening_0945",
    "10:00": "intraday_1000",
}


def _launch_daemon(task: Callable[[], None]) -> None:
    threading.Thread(target=task, name="strategy-evaluation-worker", daemon=True).start()


class StrategyEvaluationScheduler:
    def __init__(
        self,
        *,
        config_provider: Callable[[], Any],
        daily_service: Optional[Any] = None,
        outcome_service: Optional[Any] = None,
        notifier: Optional[Any] = None,
        picks_service: Optional[Any] = None,
        trading_day_provider: Callable[[Any], bool] = lambda day: is_market_open("cn", day),
        task_launcher: Callable[[Callable[[], None]], None] = _launch_daemon,
    ) -> None:
        self.config_provider = config_provider
        self.daily_service = daily_service
        self.outcome_service = outcome_service
        self.notifier = notifier
        self.picks_service = picks_service
        self._picks_lock = threading.Lock()
        self._picks_config = None
        self.trading_day_provider = trading_day_provider
        self.task_launcher = task_launcher
        self._claims: set[str] = set()
        self._retry_after: Optional[datetime] = None

    def _notify(self, content: str, *, run_id: str = "") -> Any:
        notifier = self.notifier
        if notifier is None:
            from src.notification import NotificationService

            notifier = NotificationService()
        options = {"dedup_key": run_id} if run_id and self.notifier is None else {}
        return notifier.send_with_results(content, route_type="alert", **options)

    @staticmethod
    def _daily_message(result: dict[str, Any]) -> str:
        cohort = str(result.get("cohort") or result.get("summary", {}).get("cohort") or "")
        status = {"completed": "完成", "partial": "部分完成", "failed": "失败"}.get(result.get("status"), "未知")
        lines = [
            f"🧪 全策略{COHORT_LABELS.get(cohort, '')}选股",
            f"状态：{status}",
            f"完成：{result.get('completed_strategy_count', 0)}/{result.get('strategy_count', 0)}",
        ]
        summary = result.get("summary") or {}
        names = strategy_display_names()
        failures = summary.get("failures") or {}
        if "snapshot_unavailable" in failures.values():
            lines.append("行情不可用或缺少必需字段，相关股票策略未能选股。")
        elif failures:
            lines.append("执行失败：" + "、".join(names.get(name, name) for name in failures))
        for key, counts in (summary.get("coverage") or {}).items():
            if counts["valid"] < counts["total"]:
                lines.append(f"{names.get(key, key)} 日线覆盖 {counts['valid']}/{counts['total']}")
        if cohort in ("opening_0945", "intraday_1000") and summary.get("strategies") and not summary.get("benchmark_entry"):
            lines.append("同期指数缺失，本批不参与收益排名。")
        for strategy, picks in (summary.get("strategies") or {}).items():
            codes = "、".join(item.get("stock_code", "") for item in picks)
            pause = (summary.get("pauses") or {}).get(strategy)
            label = "（开盘后完成，不排名）" if late_preopen(result, strategy) else ""
            if any(delayed_sector_entry(strategy, p.get("strategy_version")) for p in picks):
                label += "（高开≥3%跳过，09:35 后模拟）"
            lines.append(f"{names.get(strategy, strategy)}{label}：{pause or codes or '无符合条件的标的'}")
        return "\n".join(lines)

    def _is_last_trading_day_of_week(self, current_date: Any) -> bool:
        days_until_sunday = 6 - current_date.weekday()
        return not any(
            self.trading_day_provider(current_date + timedelta(days=offset))
            for offset in range(1, days_until_sunday + 1)
        )

    def _run_cohort(self, day: Any, cohort: str, config: Any, errors: list[str]) -> None:
        try:
            service = self.daily_service or StrategyEvaluationService(
                top_n=5 if getattr(config, "daily_picks_enabled", False) else config.strategy_evaluation_top_n,
                benchmark_code="000300" if getattr(config, "daily_picks_enabled", False) else config.strategy_evaluation_benchmark,
            )
            result = service.run_cohort(day, cohort)
            notification = (result.get("summary") or {}).get("notification") or {}
            if (not getattr(config, "daily_picks_enabled", False)
                    and getattr(config, "strategy_evaluation_daily_notify", True)
                    and notification.get("status") not in {"queued", "sent"}):
                notification_error = ""
                queued = False
                try:
                    dispatch = self._notify(self._daily_message(result), run_id=result["run_id"])
                    queued = getattr(dispatch, "status", "") in {"digest_buffered", "digest_deduped"}
                    success = bool(getattr(dispatch, "success", dispatch is True))
                    if not success:
                        notification_error = str(
                            getattr(dispatch, "message", "send failed") or "send failed"
                        )
                except Exception as exc:  # noqa: BLE001 - persist the failed attempt.
                    success = False
                    notification_error = str(exc)
                recorder = getattr(service, "record_notification_status", None)
                if callable(recorder):
                    recorder(
                        result,
                        success=success,
                        error=notification_error,
                        **({"queued": True} if queued else {}),
                    )
        except Exception as exc:  # noqa: BLE001 - worker failure must not stop the wall clock.
            logger.exception("[StrategyEvaluation] cohort %s failed: %s", cohort, exc)
            errors.append(f"{cohort}: {exc}")

    def _run_outcomes(self, day: Any, config: Any, errors: list[str]) -> None:
        db = None
        try:
            service = self.outcome_service or StrategyOutcomeService(
                cost_bps=config.strategy_evaluation_cost_bps, capital=config.strategy_evaluation_capital,
            )
            db = getattr(service, "db", None)
            if db is not None:
                claim = claim_review(db, day)
                if claim is None:
                    self._retry_after = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(minutes=15)
                if not claim:
                    return
            saved = None
            save_close = getattr(self.daily_service or StrategyEvaluationService, "save_close", None)
            if save_close:
                try:
                    saved = save_close(day)
                except Exception as exc:
                    saved = False
                    logger.warning("Closing snapshot unavailable: %s", type(exc).__name__)
            horizons = list(getattr(config, "strategy_evaluation_horizons", None) or [1, 3, 5])
            picks_mode = getattr(config, "daily_picks_enabled", False)
            if picks_mode:
                horizons = sorted(set(horizons) | {5})
            counts = service.run_due(day, horizons=horizons)
            weekly = self._is_last_trading_day_of_week(day)
            weekly_push = not picks_mode and weekly and getattr(config, "strategy_evaluation_weekly_notify", True)
            daily_push = not picks_mode and getattr(config, "strategy_evaluation_daily_notify", True)
            report = {}
            lines = []
            if db is not None:
                report = daily_health(db, day, saved, {**counts, "overdue": service.overdue}, weekly)
                if daily_push:
                    lines.append(f"📊 策略检查 · {day}")
                    lines.append("、".join(report["issues"]) or "批次与收益检查正常")
            if weekly_push:
                lines.append(f"🏆 全策略周榜 · {max(horizons)} 个交易日")
                if "week" in report:
                    week = report["week"]
                    lines.append(f"本周 {week['batches']} 批 · 策略完成 {week['completed']} 次 · 失败 {week['failed']} 次")
                    if getattr(config, "portfolio_trading_plan_enabled", False):
                        lines.append("个人成交与风险复盘请在 Web 交易计划查看。")
            alerts = []
            if db is not None or weekly_push:
                for cohort, label in COHORT_LABELS.items():
                    board = service.get_leaderboard(f"{max(horizons)}d", window=20, cohort=cohort, as_of_date=day)
                    ranked = [item for item in board.get("items", []) if item.get("rank")]
                    alerts.extend(item.get("display_name") or item["strategy"] for item in board["items"]
                                  if item.get("underperforming"))
                    if weekly_push:
                        lines.append(f"【{label}策略榜】")
                        lines.extend(
                            f"{item['rank']}. {item.get('display_name') or item['strategy']} "
                            f"净超额{item['net_excess_pct']:+.2f}% · 波动{item['excess_volatility_pct']:.2f}%"
                            for item in ranked[:5]
                        )
                        if not ranked:
                            lines.append("样本积累中")
            report["underperforming"] = alerts
            if lines:
                if alerts:
                    lines.append("连续 3 个完整日跑输基准 · " + "、".join(alerts))
                try:
                    dispatch = self._notify("\n".join(lines), run_id=f"daily-review-{day}")
                    success = bool(getattr(dispatch, "success", dispatch is True))
                    report["notification"] = getattr(dispatch, "status", "sent" if success else "failed")
                except Exception as exc:
                    logger.warning("Review notification failed: %s", type(exc).__name__)
                    success = False
                    report["notification"] = "failed"
                if not success:
                    report.setdefault("issues", []).append("复盘通知发送失败")
            if db is not None:
                finish_review(db, day, report)
        except Exception as exc:
            logger.exception("[StrategyEvaluation] outcome run failed: %s", exc)
            errors.append(f"outcomes: {exc}")
            if db is not None:
                finish_review(db, day, {"issues": ["收盘评测或复盘失败"]}, status="failed")
                self._retry_after = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(minutes=15)

    def _run_picks(self, current, config, errors):
        if not self._picks_lock.acquire(blocking=False):
            return
        try:
            # The standalone worker rebuilds Config on every poll. Keep the warmed
            # pre-open snapshot when the effective settings have not changed.
            settings = (
                config.strategy_evaluation_capital, config.strategy_evaluation_cost_bps,
                config.strategy_evaluation_daily_notify, config.strategy_evaluation_weekly_notify,
                tuple(config.strategy_evaluation_horizons),
            ) if self.picks_service is None or self._picks_config is not None else None
            if self.picks_service is None or self._picks_config != settings:
                from src.services.daily_pick_service import DailyPickService

                self.picks_service = DailyPickService(config, daily=self.daily_service, outcome=self.outcome_service,
                                                     notifier=self.notifier)
                self._picks_config = settings
            self.picks_service.run(current)
        except Exception as exc:
            logger.warning("Daily picks failed: %s", type(exc).__name__)
            errors.append("daily_picks")
        finally:
            self._picks_lock.release()

    def tick(self, now: Optional[datetime] = None) -> dict[str, Any]:
        zone = ZoneInfo("Asia/Shanghai")
        current = now or datetime.now(zone)
        if current.tzinfo is not None:
            current = current.astimezone(zone)
        else:
            current = current.replace(tzinfo=zone)
        config = self.config_provider()
        executed: list[str] = []
        errors: list[str] = []
        picks_mode = getattr(config, "daily_picks_enabled", False)
        if not picks_mode and not getattr(config, "strategy_evaluation_enabled", False):
            return {"executed": executed, "errors": errors}
        if picks_mode:
            from src.core.trading_calendar import resolve_historical_daily_bar_date

            if resolve_historical_daily_bar_date("cn", current.date(), "premarket") is None:
                return {"executed": executed, "errors": errors}
        if not self.trading_day_provider(current.date()):
            return {"executed": executed, "errors": errors}

        time_text = current.strftime("%H:%M")
        self._claims = {key for key in self._claims if key.startswith(f"{current.date()}:")}
        configured_preopen = str(getattr(config, "strategy_evaluation_time", "09:25"))
        if picks_mode:
            key = f"{current.date()}:{time_text}:daily_picks"
            due = ("08:45" <= time_text <= "11:30" or "13:00" <= time_text < "15:00"
                   or ("15:15" <= time_text < "19:00" and current.minute % 5 == 0))
            if due and key not in self._claims:
                self._claims.add(key)
                self.task_launcher(lambda: self._run_picks(current, config, errors))
                executed.append("daily_picks_queued")
        for slot, cohort in COHORT_SCHEDULE.items():
            if picks_mode and cohort == "preopen_previous_close":
                continue
            scheduled = configured_preopen if cohort == "preopen_previous_close" else slot
            # Only previous-close inputs can be replayed. Never reconstruct a missed live signal.
            catch_up = cohort == "preopen_previous_close" and scheduled < time_text < "09:30"
            if time_text != scheduled and not catch_up:
                continue
            key = f"{current.date()}:{scheduled}:{cohort}"
            if key not in self._claims:
                self._claims.add(key)
                self.task_launcher(
                    lambda day=current.date(), selected=cohort: self._run_cohort(
                        day, selected, config, errors
                    )
                )
                executed.append(f"{cohort}_queued")

        if ("15:15" if picks_mode else "15:10") <= time_text < "18:00":
            key = f"{current.date()}:outcomes"
            if self._retry_after is not None and current >= self._retry_after:
                self._retry_after = None
                self._claims.discard(key)
            if key not in self._claims:
                self._claims.add(key)
                self.task_launcher(lambda day=current.date(): self._run_outcomes(day, config, errors))
                executed.append("outcomes")
        return {"executed": executed, "errors": errors}
