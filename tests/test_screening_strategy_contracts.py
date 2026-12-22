# -*- coding: utf-8 -*-
"""Behavioral contracts for built-in and custom screening strategies."""

from pathlib import Path

import pytest
import pandas as pd
import yaml

from src.services.screening.filter import apply_hard_filters, requires_daily_features
from src.services.screening.models import HardFilterConfig
from src.services.screening.strategy import list_strategies, load_all_strategies, load_strategy


REPO_ROOT = Path(__file__).resolve().parents[1]
STRATEGY_DIR = REPO_ROOT / "src" / "services" / "screening" / "strategies"


def _write_strategy(
    tmp_path: Path,
    *,
    hard_filters: dict[str, object] | None = None,
    factor_weights: dict[str, float] | None = None,
    tech_weight: float | None = None,
) -> Path:
    screening: dict[str, object] = {
        "enabled": True,
        "market_scope": ["cn"],
        "hard_filters": hard_filters or {},
    }
    if factor_weights is not None:
        screening["factor_weights"] = factor_weights
    if tech_weight is not None:
        screening["tech_weight"] = tech_weight
    path = tmp_path / "custom.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "custom",
                "display_name": "Custom",
                "description": "custom strategy",
                "screening": screening,
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def test_load_strategy_rejects_duplicate_yaml_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text(
        """
name: duplicate
screening:
  enabled: true
  hard_filters:
    range_20d_pct_max: 40
    range_20d_pct_max: 45
""".strip(),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate YAML key.*range_20d_pct_max"):
        load_strategy(path)


@pytest.mark.parametrize(
    ("filters", "field"),
    [
        ({"price_min": 20, "price_max": 10}, "price"),
        ({"change_60d_min": 5, "change_60d_max": -5}, "change_60d"),
    ],
)
def test_load_strategy_rejects_inverted_filter_ranges(
    tmp_path: Path,
    filters: dict[str, float],
    field: str,
) -> None:
    path = _write_strategy(tmp_path, hard_filters=filters, factor_weights={"value": 1.0})

    with pytest.raises(ValueError, match=rf"{field}.*min.*max"):
        load_strategy(path)


def test_load_strategy_rejects_negative_factor_weights(tmp_path: Path) -> None:
    path = _write_strategy(tmp_path, factor_weights={"value": -0.1})

    with pytest.raises(ValueError, match="factor_weights.*non-negative"):
        load_strategy(path)


def test_load_strategy_keeps_legacy_tech_weight_only_config(tmp_path: Path) -> None:
    path = _write_strategy(tmp_path, tech_weight=0.6)

    strategy = load_strategy(path)

    assert strategy.screening.tech_weight == 0.6
    assert strategy.screening.factor_weights == {}


def test_load_strategy_exposes_evaluation_profile(tmp_path: Path) -> None:
    path = _write_strategy(tmp_path, factor_weights={"value": 1.0})
    content = path.read_text(encoding="utf-8")
    path.write_text(
        content.replace(
            "screening:\n",
            "evaluation_profile:\n"
            "  cohort: opening_0945\n"
            "  risk_tier: high\n"
            "  max_position_pct: 0.08\n\n"
            "screening:\n",
        ),
        encoding="utf-8",
    )

    strategy = load_strategy(path)

    assert strategy.evaluation_profile.cohort == "opening_0945"
    assert strategy.evaluation_profile.risk_tier == "high"
    assert strategy.evaluation_profile.max_position_pct == 0.08


def test_load_strategy_rejects_unknown_evaluation_cohort(tmp_path: Path) -> None:
    path = _write_strategy(tmp_path, factor_weights={"value": 1.0})
    content = path.read_text(encoding="utf-8")
    path.write_text(
        content.replace(
            "screening:\n",
            "evaluation_profile:\n  cohort: lunchtime\n  risk_tier: medium\n"
            "  max_position_pct: 0.10\n\nscreening:\n",
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="evaluation_profile.cohort"):
        load_strategy(path)


def test_builtin_strategies_use_explicit_factor_weights_only() -> None:
    for path in STRATEGY_DIR.glob("*.yaml"):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        screening = raw["screening"]

        assert "tech_weight" not in screening, path.name
        assert screening.get("factor_weights"), path.name


def test_daily_quality_filter_requires_daily_features_and_rejects_low_quality() -> None:
    filters = HardFilterConfig(daily_quality_score_min=80.0)
    frame = pd.DataFrame(
        [
            {"code": "good", "name": "Good", "daily_quality_score": 95.0},
            {"code": "bad", "name": "Bad", "daily_quality_score": 60.0},
        ]
    )

    assert requires_daily_features(filters) is True
    assert apply_hard_filters(frame, filters)["code"].tolist() == ["good"]


def test_theme_evidence_filter_rejects_price_only_candidate() -> None:
    filters = HardFilterConfig(require_theme_evidence=True)
    frame = pd.DataFrame(
        [
            {"code": "price-only", "name": "Price Only", "change_pct": 7.2},
            {
                "code": "theme-backed",
                "name": "Theme Backed",
                "change_pct": 6.8,
                "board_heat_score": 78.0,
                "board_heat_summary": "机器人 热度78",
            },
        ]
    )

    assert apply_hard_filters(frame, filters)["code"].tolist() == ["theme-backed"]


def test_strategy_metadata_reports_daily_quality_requirement(tmp_path: Path) -> None:
    _write_strategy(
        tmp_path,
        hard_filters={"daily_quality_score_min": 80.0},
        factor_weights={"stability": 1.0},
    )

    info = list_strategies(tmp_path)[0]

    assert info.requires_daily_features is True
    assert "daily_quality_score" in info.required_daily_fields


def test_oversold_reversal_requires_confirmed_daily_oversold_conditions() -> None:
    strategy = load_strategy(STRATEGY_DIR / "oversold_reversal.yaml")
    filters = strategy.screening.hard_filters

    assert filters.change_60d_min == -35.0
    assert filters.change_60d_max == -8.0
    assert filters.rsi_status_whitelist == ["oversold"]
    assert filters.volatility_20d_pct_max == 55.0
    assert filters.max_drawdown_20d_pct_min == -30.0
    assert filters.atr_20_pct_max == 8.0
    assert filters.daily_quality_score_min == 80.0
    assert requires_daily_features(filters) is True


def test_dragon_board_exposes_executable_theme_momentum_contract() -> None:
    strategy = load_strategy(STRATEGY_DIR / "dragon_board.yaml")
    filters = strategy.screening.hard_filters

    assert strategy.display_name == "强势题材（实验）"
    assert "experimental" in strategy.tags
    assert strategy.analysis_skills == ["hot_theme", "bull_trend"]
    assert filters.change_60d_max == 30.0
    assert filters.breakout_20d_pct_min == -1.0
    assert filters.volume_ratio_20d_min == 1.3
    assert filters.daily_quality_score_min == 80.0


def test_dragon_board_requires_realtime_theme_confirmation() -> None:
    strategy = load_strategy(STRATEGY_DIR / "dragon_board.yaml")
    screening = strategy.screening
    filters = screening.hard_filters

    assert strategy.version == "1.2"
    assert screening.snapshot_requirements == {"mode": "realtime"}
    assert filters.require_theme_evidence is True
    assert filters.require_ma_bullish is True
    assert filters.change_60d_min == 5.0
    assert filters.change_60d_max == 30.0
    assert filters.max_drawdown_20d_pct_min == -12.0
    assert filters.atr_20_pct_max == 7.0
    assert filters.body_pct_min is None
    assert screening.factor_weights == {
        "momentum": 0.25,
        "activity": 0.20,
        "theme_heat": 0.25,
        "topic_alignment": 0.20,
        "liquidity": 0.10,
    }
    assert screening.scoring_profile["theme_heat_unknown_score"] == 15.0
    assert screening.scoring_profile["topic_alignment_unknown_score"] == 10.0

    from src.services.screening.pipeline import screen

    unclassified = pd.DataFrame([{"code": "600000", "name": "样例", "price": 10.0}])
    unclassified.attrs["snapshot_mode"] = "realtime"
    with pytest.raises(RuntimeError, match="Theme heat data unavailable"):
        screen("dragon_board", snapshot_df=unclassified, industry_provider="none", industry_map_files=[])


def test_value_strategy_names_match_structured_factor_capabilities() -> None:
    strategies = load_all_strategies(STRATEGY_DIR)

    assert strategies["quality_value"].display_name == "低估值稳健"
    assert strategies["blue_chip_income"].display_name == "大盘低估值防守"


def test_dated_price_rules_share_a_complete_window_and_exclude_future_bars(monkeypatch):
    from datetime import date
    from src.core.trading_calendar import get_trading_dates
    from src.services.screening.config import Config
    from src.services.screening.pipeline import screen
    from src.services.screening import selection

    day = date(2026, 12, 11)
    dates = get_trading_dates("cn", date(2026, 8, 1), day)[-61:]
    codes = ["600001", "600002", "600003", "600004"]
    snapshot = pd.DataFrame([dict(code=code, name=code, price=12, change_pct=1, total_mv=1e10,
                                  industry="测试", amount=2e8) for code in codes])
    snapshot.attrs.update(bar_date=day.isoformat(), snapshot_mode="previous_close")
    config = Config.from_env(overrides={"INDUSTRY_PROVIDER": "none"})
    calls = []

    def history(code, **kwargs):
        calls.append(code)
        i = codes.index(code) if code in codes else -1
        close = [10 + (i + 1) * j * 0.01 for j in range(61)]
        if i == 3:
            close = [10] * 30 + [10, 12] * 10 + [12] * 10 + [13]
        bars = pd.DataFrame({"date": dates, "open": close, "close": close, "volume": [100] * 60 + [200 if i == 3 else 100]})
        bars["high"], bars["low"] = bars.close + 0.01, bars.close - 0.01
        bars.loc[61] = [pd.Timestamp("2026-12-14"), 1, 1, 1, 1, 1]
        return bars

    monkeypatch.setattr(selection, "_fetch_daily_sina", history)
    options = dict(config=config, snapshot_df=snapshot, signal_date=day, daily_history_fetcher=history, batch_cache={})
    assert [p.code for p in screen("low_vol_relative_strength", **options).picks] == ["600001"]
    assert [p.code for p in screen("vcp_breakout", **options).picks] == ["600004"]
    # The same VCP breakout closes at 13 versus MA20 of 11.55, too far above trend.
    rejected = screen("sector_rotation", **options)
    assert not rejected.picks and rejected.pause_reason
    assert sorted(calls) == ["000001", "000300", "399001", "399006", *codes]
    def qualified(code, **kwargs):
        bars = history(code, **kwargs)
        if code == "600004":
            bars = bars.astype({"open": float, "close": float})
            bars.loc[60, ["open", "close", "high", "low"]] = [12.6, 12.6, 12.61, 12.59]
        return bars

    result = screen("sector_rotation", **{**options, "batch_cache": {}, "daily_history_fetcher": qualified})
    assert result.strategy_version == "1.1"
    assert [p.code for p in result.picks] == ["600004"] and "测试" in result.picks[0].reason

    def fading(code, **kwargs):
        bars = qualified(code, **kwargs)
        if code != "600004":
            bars.loc[55, ["open", "close", "high", "low"]] = [14, 14, 14.01, 13.99]
        return bars

    assert not screen("sector_rotation", **{**options, "batch_cache": {}, "daily_history_fetcher": fading}).picks
    options.update(batch_cache={}, daily_history_fetcher=lambda *a, **kw: history(*a, **kw).drop(index=3))
    with pytest.raises(RuntimeError, match="Insufficient daily coverage"):
        screen("vcp_breakout", **options)
    snapshot.attrs["snapshot_mode"] = "realtime"
    with pytest.raises(RuntimeError, match="closing snapshot"):
        screen("vcp_breakout", **options)


def test_low_vol_pauses_only_on_completed_market_data(monkeypatch):
    from datetime import date
    from src.services.screening import selection
    from src.services.screening.pipeline import screen

    signal = date(2026, 12, 4)
    dates = selection.low_vol_sessions(signal)[-3:]
    frame = pd.DataFrame([dict(code="600001", name="A", price=20, amount=2e8, total_mv=1e10)])
    frame.attrs.update(snapshot_mode="previous_close", bar_date=signal.isoformat())
    closes = [100, 99.5, 99, 105]

    def history(code, **kwargs):
        values = closes if code != "000001" else [100, 101, 102, 103]
        return pd.DataFrame(dict(date=[*dates, pd.Timestamp("2026-12-07")], open=values, close=values,
                                 high=values, low=values, volume=100))

    monkeypatch.setattr(selection, "_fetch_daily_sina", history)
    result = screen(selection.LOW_VOL_RULE, signal_date=signal, snapshot_df=frame, industry_provider="none")
    assert not result.picks and "暂停新增" in result.pause_reason
    closes[:] = [100, 101, 99, 105]
    assert selection.low_vol_market_down(dates)
    closes[:] = [100, 101, 100.5, 90]
    assert not selection.low_vol_market_down(dates)
    closes[2] = float("nan")
    with pytest.raises(RuntimeError, match="Incomplete market index"):
        selection.low_vol_market_down(dates)


def test_fundamental_rules_require_published_reports_and_matching_prior_profit_guidance(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from src.services.screening import disclosures
    from src.services.screening.pipeline import screen

    day = date(2026, 11, 2)
    codes = ["600001", "600002", "600003", "600004"]
    snapshot = pd.DataFrame([dict(code=c, name=c, price=15, amount=2e8, pe_ratio=-1, pe_ttm=15) for c in codes])
    snapshot.attrs.update(bar_date=day.isoformat(), snapshot_mode="eod")
    reports = [dict(SECURITY_CODE=c, REPORTDATE="2026-09-30", PARENT_NETPROFIT=110,
                    SJLTZ=25 if i != 1 else 10, YSTZ=10, NOTICE_DATE="2026-10-26",
                    UPDATE_DATE="2026-11-04" if i == 2 else "2026-10-26", PUBLISHNAME="行业")
               for i, c in enumerate(codes)]
    reports[-1]["NOTICE_DATE"] = "2026-11-03"
    guides = [dict(SECURITY_CODE=c, REPORT_DATE="2026-09-30", PREDICT_FINANCE_CODE=k,
                   NOTICE_DATE=t, PREDICT_AMT_UPPER=v) for c, k, t, v in [
                       ("600001", "004", "2026-10-12", 100), ("600001", "001", "2026-10-14", 120),
                       ("600002", "004", "2026-10-26", 50), ("600002", "002", "2026-10-10", 1),
                       ("600003", "004", "2026-10-10", 10), ("600004", "004", "2026-10-10", 10),
                   ]]

    def response(url, *, params, timeout):
        if "2026-09-30" not in params["filter"]:
            return SimpleNamespace(json=lambda: {"code": 9201})
        rows = reports if params["reportName"] == "RPT_LICO_FN_CPD" else guides
        return SimpleNamespace(json=lambda: {"result": {"data": rows, "count": len(rows), "pages": 1}})

    monkeypatch.setattr(disclosures, "_eastmoney_get", response)
    disclosures._quarter.cache_clear()
    try:
        for strategy, detail in [("earnings_surprise", "10.0%"), ("peg_growth", "PEG 0.60")]:
            picks = screen(strategy, snapshot_df=snapshot, signal_date=day).picks
            assert [p.code for p in picks] == ["600001"]
            assert detail in picks[0].reason
    finally:
        disclosures._quarter.cache_clear()


def test_etf_rotation_excludes_negative_momentum_and_allows_cash(monkeypatch):
    from types import SimpleNamespace
    from src.config import Config
    from src.services import etf_rotation_service as rotation
    from src.services.screening.pipeline import screen

    dates = pd.bdate_range(end="2026-12-11", periods=180)
    prices = pd.DataFrame({"510300": range(100, 280), "510500": range(300, 120, -1)}, index=dates)
    config = Config(etf_rotation_pool=list(prices), etf_rotation_top_n=2, etf_rotation_scoring_mode="return")
    monkeypatch.setattr("src.config.get_config", lambda: config)
    monkeypatch.setattr("data_provider.DataFetcherManager", lambda: SimpleNamespace(get_stock_name=lambda c, **kw: c))
    monkeypatch.setattr(rotation, "load_closes", lambda *a, **kw: rotation.LoadedPrices(prices, dates[0].date()))
    assert [p.code for p in screen("etf_rotation", signal_date=dates[-1].date()).picks] == ["510300"]
    prices["510300"] = prices["510500"]
    assert not screen("etf_rotation", signal_date=dates[-1].date()).picks

    from src.services.screening.selection import InsufficientCoverage
    import pytest
    config.etf_rotation_pool = ["510300", "510500", "159915", "512100", "588000", "510050"]
    monkeypatch.setattr(rotation, "load_closes", lambda *a, **kw: rotation.LoadedPrices(prices[["510300"]], dates[0].date()))
    with pytest.raises(InsufficientCoverage, match="1/6"):
        screen("etf_rotation", signal_date=dates[-1].date())
