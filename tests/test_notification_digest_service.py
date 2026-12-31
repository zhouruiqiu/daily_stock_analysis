# -*- coding: utf-8 -*-
"""通知聚合（digest）服务测试：缓冲、去重、紧急旁路、重启不重发、调度时点。"""

import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.services.notification_digest_service import (
    DigestRecordOutcome,
    NotificationDigestService,
    classify_urgency,
)
from src.storage import Base, NotificationDigestEvent


def _fake_db():
    """独立于 DatabaseManager 单例的内存库，只建 digest 表。"""

    class _Db:
        def __init__(self):
            self._engine = create_engine("sqlite://")
            Base.metadata.create_all(self._engine, tables=[NotificationDigestEvent.__table__])
            self._Session = sessionmaker(bind=self._engine)

        @contextlib.contextmanager
        def session_scope(self):
            session = self._Session()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

    return _Db()


class _Sender:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send_with_results(self, content, **kwargs):
        if self.fail:
            raise RuntimeError("channel down")
        self.sent.append((content, kwargs))
        return SimpleNamespace(success=True)


class ClassifyUrgencyTest(TestCase):
    def test_critical_severity_bypasses(self) -> None:
        self.assertTrue(classify_urgency(severity="critical", content="普通内容"))

    def test_urgent_content_markers_bypass(self) -> None:
        self.assertTrue(classify_urgency(content="📉 A股出现明显持续下跌\n主要指数相对昨收大幅下跌"))
        self.assertTrue(classify_urgency(content="⚠️ 胜宏科技 实时价跌破支撑 250.00"))

    def test_normal_content_is_buffered(self) -> None:
        self.assertFalse(classify_urgency(content="📊 A股盯盘速报\n共 7 只"))


class DigestServiceTest(TestCase):
    def setUp(self) -> None:
        self.db = _fake_db()
        self.service = NotificationDigestService(self.db)

    def test_record_buffers_normal_event(self) -> None:
        outcome = self.service.record_event(content="📊 盯盘速报\n内容", route_type="alert")
        self.assertTrue(outcome.buffered)
        self.assertFalse(outcome.duplicate)
        self.assertEqual(self.service.pending_count(), 1)

    def test_duplicate_key_is_ignored_until_sent(self) -> None:
        self.service.record_event(content="同一条推送", route_type="alert", dedup_key="k1")
        outcome = self.service.record_event(content="同一条推送", route_type="alert", dedup_key="k1")
        self.assertFalse(outcome.buffered)
        self.assertTrue(outcome.duplicate)
        self.assertEqual(self.service.pending_count(), 1)

    def test_flush_sends_and_marks_sent(self) -> None:
        self.service.record_event(content="盯盘速报 A", route_type="alert")
        self.service.record_event(content="选股结果 B", route_type="alert")
        sender = _Sender()
        stats = self.service.flush(slot="10:05", sender=sender)

        self.assertTrue(stats["sent"])
        self.assertEqual(stats["event_count"], 2)
        self.assertEqual(len(sender.sent), 1)  # 合并为一条简报
        self.assertIn("盯盘速报 A", sender.sent[0][0])
        self.assertIn("选股结果 B", sender.sent[0][0])
        self.assertEqual(self.service.pending_count(), 0)

    def test_flush_marks_urgent_routing_on_digest_itself(self) -> None:
        """简报本体以 severity=critical 发送（绕过聚合拦截）。"""
        self.service.record_event(content="盯盘速报 A", route_type="alert")
        sender = _Sender()
        self.service.flush(slot="11:35", sender=sender)
        self.assertEqual(sender.sent[0][1].get("severity"), "critical")
        self.assertEqual(sender.sent[0][1].get("route_type"), "alert")

    def test_failed_flush_keeps_events_for_retry(self) -> None:
        self.service.record_event(content="盯盘速报 A", route_type="alert")
        stats = self.service.flush(slot="10:05", sender=_Sender(fail=True))
        self.assertFalse(stats["sent"])
        self.assertEqual(self.service.pending_count(), 1)

        # 下一个时点重试成功
        stats2 = self.service.flush(slot="11:35", sender=_Sender())
        self.assertTrue(stats2["sent"])
        self.assertEqual(self.service.pending_count(), 0)

    def test_restart_does_not_resent_confirmed_events(self) -> None:
        """服务重启（新实例，同库）：已发送事件不再进简报。"""
        self.service.record_event(content="盯盘速报 A", route_type="alert")
        self.service.flush(slot="10:05", sender=_Sender())

        restarted = NotificationDigestService(self.db)
        stats = restarted.flush(slot="11:35", sender=_Sender())
        self.assertEqual(stats["event_count"], 0)

    def test_unsent_events_survive_restart_into_next_digest(self) -> None:
        self.service.record_event(content="盯盘速报 A", route_type="alert")
        # 重启前未 flush
        restarted = NotificationDigestService(self.db)
        self.assertEqual(restarted.pending_count(), 1)
        sender = _Sender()
        stats = restarted.flush(slot="11:35", sender=sender)
        self.assertEqual(stats["event_count"], 1)
        self.assertTrue(stats["sent"])

    def test_flush_delivers_overflow_in_separate_messages(self) -> None:
        service = NotificationDigestService(self.db, max_events=2)
        for i in range(4):
            service.record_event(content=f"事件 {i}", route_type="alert")
        sender = _Sender()
        stats = service.flush(slot="15:15", sender=sender)
        self.assertEqual(stats["truncated"], 0)
        self.assertEqual(stats["sent_count"], 4)
        self.assertEqual(len(sender.sent), 2)
        self.assertIn("事件 3", sender.sent[1][0])
        self.assertIn("另有 2 条", sender.sent[0][0])

    def test_second_batch_failure_keeps_only_unsent_messages(self):
        service = NotificationDigestService(self.db, max_events=2)
        for text in ["普通消息 A", "普通消息 B", "📋 收盘交易计划"]:
            service.record_event(content=text)

        class FailAfterFirst(_Sender):
            def send_with_results(self, content, **kwargs):
                self.fail = bool(self.sent)
                return super().send_with_results(content, **kwargs)

        sender = FailAfterFirst()
        stats = service.flush(slot="15:15", sender=sender)
        self.assertIn("收盘交易计划", sender.sent[0][0])
        self.assertFalse(stats["sent"])
        self.assertEqual(service.pending_count(), 1)
        retry = _Sender()
        service.flush(slot="10:05", sender=retry)
        self.assertIn("普通消息 B", retry.sent[0][0])
        self.assertNotIn("收盘交易计划", retry.sent[0][0])

    def test_empty_flush_sends_nothing(self) -> None:
        sender = _Sender()
        stats = self.service.flush(slot="10:05", sender=sender)
        self.assertEqual(stats["event_count"], 0)
        self.assertEqual(len(sender.sent), 0)

    def test_privacy_safe_locked_plan_keeps_actions_and_disclaimer(self) -> None:
        content = "📋 收盘交易计划\n风险状态：回撤锁定\n示例股票 600000｜建议减仓\n这是规则化风险管理计划，不构成收益保证或自动交易指令。"
        self.service.record_event(content=content, route_type="alert")
        sender = _Sender()
        self.service.flush(slot="15:15", sender=sender)
        self.assertIn("600000｜建议减仓", sender.sent[0][0])
        self.assertIn("不构成收益保证", sender.sent[0][0])

    def test_legacy_pending_portfolio_content_cannot_leak_financial_details(self) -> None:
        self.service.record_event(
            content="📋 收盘交易计划\n净资产：¥123,456.78｜现金：5000\n测试股票｜最多减200股｜浮亏12.34%",
            route_type="alert",
        )
        sender = _Sender()
        self.service.flush(slot="15:15", sender=sender)
        content = sender.sent[0][0]
        for secret in ("123,456.78", "5000", "200股", "12.34%"):
            self.assertNotIn(secret, content)
        self.assertIn("已隐藏", content)


class NotificationInterceptionTest(TestCase):
    """NotificationService 拦截层：不初始化完整服务，只测 digest 分支。"""

    def _service(self, db):
        from src.notification import NotificationService

        fake = SimpleNamespace(
            _config=SimpleNamespace(
                notification_digest_enabled=True,
                notification_digest_max_events=30,
            ),
            _digest_db_manager=db,
        )
        fake._get_digest_db_manager = NotificationService._get_digest_db_manager.__get__(fake)
        return fake, NotificationService

    def test_normal_alert_is_buffered(self) -> None:
        db = _fake_db()
        fake, cls = self._service(db)
        status = cls._maybe_buffer_notification_digest(
            fake, "📊 盯盘速报\n普通内容", route_type="alert"
        )
        self.assertEqual(status, "digest_buffered")
        self.assertEqual(NotificationDigestService(db).pending_count(), 1)

    def test_explicit_immediate_delivery_never_buffers_or_marks_urgent(self) -> None:
        db = _fake_db()
        fake, cls = self._service(db)
        status = cls._maybe_buffer_notification_digest(
            fake, "普通盯盘内容", route_type="alert", bypass_digest=True,
        )
        self.assertIsNone(status)
        self.assertEqual(NotificationDigestService(db).pending_count(), 0)

    def test_urgent_content_passes_through(self) -> None:
        db = _fake_db()
        fake, cls = self._service(db)
        status = cls._maybe_buffer_notification_digest(
            fake, "⚠️ 跌破支撑 250.00", route_type="alert"
        )
        self.assertIsNone(status)
        self.assertEqual(NotificationDigestService(db).pending_count(), 0)

    def test_disabled_config_passes_through(self) -> None:
        from src.notification import NotificationService

        fake = SimpleNamespace(
            _config=SimpleNamespace(notification_digest_enabled=False),
            _digest_db_manager=None,
        )
        status = NotificationService._maybe_buffer_notification_digest(
            fake, "普通内容", route_type="alert"
        )
        self.assertIsNone(status)

    def test_non_alert_route_passes_through(self) -> None:
        db = _fake_db()
        fake, cls = self._service(db)
        status = cls._maybe_buffer_notification_digest(
            fake, "普通内容", route_type="report"
        )
        self.assertIsNone(status)

    def test_digest_error_fails_open(self) -> None:
        class _BrokenDb:
            @contextlib.contextmanager
            def session_scope(self):
                raise RuntimeError("db broken")
                yield  # pragma: no cover

        fake, cls = self._service(_BrokenDb())
        status = cls._maybe_buffer_notification_digest(
            fake, "普通内容", route_type="alert"
        )
        self.assertIsNone(status)  # 出错放行立即发送


class SchedulerDigestSlotTest(TestCase):
    def test_digest_flush_runs_once_at_slot(self) -> None:
        from src.core.trading_calendar import MarketPhase
        from src.services.intraday_session_scheduler import IntradaySessionCoordinator

        events = []

        class _Noop:
            def __init__(self, name):
                self.name = name
                self.current_state = None

            def run_once(self, now=None):
                events.append(self.name)

        flushes = []

        def _fake_flush(self, *, slot, now=None, sender=None):
            flushes.append(slot)
            return {"slot": slot, "event_count": 1, "sent": True}

        config = SimpleNamespace(
            intraday_watch_enabled=False,
            intraday_market_monitor_enabled=False,
            intraday_screening_enabled=False,
            strategy_evaluation_enabled=False,
            notification_digest_enabled=True,
            notification_digest_times=["10:05"],
            notification_digest_max_events=30,
        )
        coordinator = IntradaySessionCoordinator(
            config_provider=lambda: config,
            market_monitor=_Noop("market"),
            screening_worker=_Noop("screening"),
            watch_worker=_Noop("watch"),
            phase_provider=lambda _now: MarketPhase.INTRADAY,
            task_launcher=lambda task: task(),
        )
        clock = [datetime(2026, 8, 31, 10, 5)]
        with patch(
            "src.services.notification_digest_service.NotificationDigestService.flush",
            _fake_flush,
        ), patch("src.storage.DatabaseManager", return_value=None):
            for _ in range(3):
                coordinator.tick(clock[0])
        self.assertEqual(flushes, ["10:05"])  # 同一时点只执行一次

    def test_digest_not_in_capabilities_when_disabled(self) -> None:
        from src.services.intraday_session_scheduler import intraday_capabilities_enabled

        config = SimpleNamespace(
            intraday_watch_enabled=False,
            intraday_market_monitor_enabled=False,
            intraday_screening_enabled=False,
            strategy_evaluation_enabled=False,
            notification_digest_enabled=True,
        )
        self.assertTrue(intraday_capabilities_enabled(config))
        config.notification_digest_enabled = False
        self.assertFalse(intraday_capabilities_enabled(config))

    def test_1515_buffers_trading_plan_before_digest_flush(self) -> None:
        from src.core.trading_calendar import MarketPhase
        from src.services.intraday_session_scheduler import IntradaySessionCoordinator

        operations = []
        plan = SimpleNamespace(
            total_equity=100000, exposure_pct=70, target_exposure_pct=60,
            cash_pct=30, drawdown_pct=2, risk_state="normal", items=[],
        )
        config = SimpleNamespace(
            intraday_watch_enabled=False,
            intraday_market_monitor_enabled=False,
            intraday_screening_enabled=False,
            strategy_evaluation_enabled=False,
            notification_digest_enabled=True,
            notification_digest_times=["15:15"],
            notification_digest_max_events=30,
            portfolio_trading_plan_enabled=True,
        )
        coordinator = IntradaySessionCoordinator(
            config_provider=lambda: config,
            phase_provider=lambda _now: MarketPhase.POSTMARKET,
            market_monitor=SimpleNamespace(current_state="sustained_down"),
        )

        def _record(self, **kwargs):
            operations.append(("record", kwargs["content"]))
            return DigestRecordOutcome(buffered=True, duplicate=False)

        def _flush(self, **kwargs):
            operations.append(("flush", kwargs["slot"]))
            return {"slot": kwargs["slot"], "event_count": 1, "sent": True}

        with patch.object(NotificationDigestService, "record_event", _record), patch.object(
            NotificationDigestService, "flush", _flush
        ), patch("src.storage.DatabaseManager", return_value=None), patch(
            "src.services.portfolio_trading_plan_service.PortfolioTradingPlanService.build_plan", return_value=plan,
        ) as build:
            coordinator.tick(datetime(2026, 8, 31, 15, 15))
            config.notification_digest_times = ["10:05", "11:35"]
            coordinator.tick(datetime(2026, 9, 1, 15, 15))

        build.assert_called_once()
        self.assertEqual(build.call_args.kwargs["market_state"], "sustained_down")
        self.assertEqual([item[0] for item in operations], ["record", "flush"])
        self.assertIn("不构成收益保证或自动交易指令", operations[0][1])

    def test_trading_plan_failure_does_not_block_existing_digest(self) -> None:
        from src.core.trading_calendar import MarketPhase
        from src.services.intraday_session_scheduler import IntradaySessionCoordinator

        flushes = []
        config = SimpleNamespace(
            intraday_watch_enabled=False, intraday_market_monitor_enabled=False,
            intraday_screening_enabled=False, strategy_evaluation_enabled=False,
            notification_digest_enabled=True, notification_digest_times=["15:15"],
            notification_digest_max_events=30, portfolio_trading_plan_enabled=True,
        )
        coordinator = IntradaySessionCoordinator(
            config_provider=lambda: config,
            phase_provider=lambda _now: MarketPhase.POSTMARKET,
            trading_plan_provider=lambda: (_ for _ in ()).throw(RuntimeError("plan failed")),
        )

        def _flush(self, **kwargs):
            flushes.append(kwargs["slot"])
            return {"slot": kwargs["slot"], "event_count": 1, "sent": True}

        with patch.object(NotificationDigestService, "flush", _flush), patch(
            "src.storage.DatabaseManager", return_value=None
        ):
            coordinator.tick(datetime(2026, 8, 31, 15, 15))

        self.assertEqual(flushes, ["15:15"])
