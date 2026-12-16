import math
from datetime import date

import numpy as np
import pytest

from qbt.backtest.constants import FUTURES_MAX_ASSET_WEIGHT, FUTURES_VOL_WINDOW
from qbt.backtest.futures_rules import (
    plan_weights,
    prior_high,
    prior_low,
    realized_vol,
    trend_positions,
    week_end_flags,
)
from qbt.backtest.futures_types import FuturesRule, FuturesVariant

from helpers import weekdays


def test_week_end_is_the_last_trading_day_before_the_next_iso_week_even_across_new_year() -> None:
    days = [date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31), date(2026, 1, 2), date(2026, 1, 5)]

    flags = week_end_flags(days)

    assert flags.tolist() == [False, False, False, True, False]


def test_week_end_falls_on_thursday_when_friday_is_a_holiday() -> None:
    days = [date(2026, 4, 1), date(2026, 4, 2), date(2026, 4, 6)]

    flags = week_end_flags(days)

    assert flags.tolist() == [False, True, False]


def test_realized_vol_is_sample_std_of_log_returns_annualized_and_nan_before_window() -> None:
    closes = np.array([100.0, 110.0, 99.0, 108.9])

    vol = realized_vol(closes, 2)

    expected = abs(math.log(1.1) - math.log(0.9)) / math.sqrt(2) * math.sqrt(252)
    assert np.isnan(vol[:2]).all()
    assert vol[2] == pytest.approx(expected, rel=1e-12)


def test_realized_vol_rejects_window_below_two() -> None:
    with pytest.raises(ValueError, match="2 이상"):
        realized_vol(np.array([1.0, 2.0, 3.0]), 1)


def test_prior_extremes_exclude_the_same_day_close() -> None:
    closes = np.array([1.0, 3.0, 2.0, 5.0])

    high = prior_high(closes, 2)
    low = prior_low(closes, 2)

    assert np.isnan(high[:2]).all()
    assert high[2:].tolist() == [3.0, 3.0]
    assert low[2:].tolist() == [1.0, 2.0]


def test_trend_enters_on_prior_entry_high_and_exits_on_prior_exit_extreme() -> None:
    closes = np.array([10.0, 10.0, 11.0, 12.0, 11.5, 9.0, 8.0, 8.5])

    with_shorts = trend_positions(closes, entry_window=2, exit_window=1, allow_short=True, start_index=2)
    long_only = trend_positions(closes, entry_window=2, exit_window=1, allow_short=False, start_index=2)

    assert with_shorts.tolist() == [0, 0, 1, 1, 0, -1, -1, 0]
    assert long_only.tolist() == [0, 0, 1, 1, 0, 0, 0, 0]


def test_trend_flips_from_long_to_short_on_the_same_day() -> None:
    closes = np.array([10.0, 10.0, 11.0, 12.0, 9.0])

    positions = trend_positions(closes, entry_window=2, exit_window=1, allow_short=True, start_index=2)

    assert positions.tolist() == [0, 0, 1, 1, -1]


def test_trend_rejects_a_start_before_the_breakout_windows_fill() -> None:
    with pytest.raises(ValueError, match="채워지지"):
        trend_positions(np.ones(10), entry_window=5, exit_window=2, allow_short=False, start_index=4)


def _alternating_closes(n: int, step: float) -> np.ndarray:
    closes = [100.0]
    for i in range(1, n):
        closes.append(closes[-1] * (step if i % 2 else 1 / step))
    return np.array(closes)


def test_hold_weights_are_target_share_over_vol_on_start_and_week_ends_only() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 5, 1))
    closes = {"a": _alternating_closes(len(days), 1.01), "b": _alternating_closes(len(days), 1.02)}
    start = FUTURES_VOL_WINDOW + 3
    variant = FuturesVariant("v", target_vol=0.2)

    plan = plan_weights(closes, days, FuturesRule.VOL_PARITY_HOLD, variant, start)

    decided = [i for i in range(len(days)) if not np.isnan(plan.weights[i]).all()]
    fridays = [i for i in range(start, len(days) - 1) if days[i].weekday() == 4]
    assert decided == sorted({start, *fridays})
    vol_a = math.log(1.01) * math.sqrt(FUTURES_VOL_WINDOW / (FUTURES_VOL_WINDOW - 1)) * math.sqrt(252)
    assert plan.weights[start, 0] == pytest.approx(0.2 / math.sqrt(2) / vol_a, rel=1e-9)


def test_weights_are_capped_and_cap_hits_are_counted() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 4, 3))
    closes = {"a": _alternating_closes(len(days), 1.0001)}
    start = FUTURES_VOL_WINDOW
    variant = FuturesVariant("v", target_vol=0.3)

    plan = plan_weights(closes, days, FuturesRule.VOL_PARITY_HOLD, variant, start)

    decided = plan.weights[~np.isnan(plan.weights[:, 0]), 0]
    assert (decided == FUTURES_MAX_ASSET_WEIGHT).all()
    assert plan.cap_hits == plan.held_pairs == len(decided)


def test_trend_weights_are_decided_on_a_midweek_position_change() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 4, 30))
    closes = _alternating_closes(len(days), 1.01)
    breakout = FUTURES_VOL_WINDOW + 7
    closes[breakout:] = closes[breakout - 1] * 1.5
    variant = FuturesVariant("v", target_vol=0.2, entry_window=5, exit_window=3)

    plan = plan_weights({"a": closes}, days, FuturesRule.TREND, variant, FUTURES_VOL_WINDOW)

    assert days[breakout].weekday() != 4
    assert plan.weights[breakout, 0] > 0
    assert plan.weights[breakout - 1, 0] == 0 or np.isnan(plan.weights[breakout - 1, 0])


def test_plan_rejects_a_start_before_the_warmup() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 4, 3))
    variant = FuturesVariant("v", target_vol=0.2)

    with pytest.raises(ValueError, match="워밍업"):
        plan_weights({"a": _alternating_closes(len(days), 1.01)}, days, FuturesRule.VOL_PARITY_HOLD, variant, 10)


def test_asset_without_position_gets_zero_weight_even_when_its_vol_is_zero() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 4, 30))
    closes = {"flat": np.full(len(days), 50.0), "moving": _alternating_closes(len(days), 1.01)}
    variant = FuturesVariant("v", target_vol=0.2, entry_window=5, exit_window=3)

    plan = plan_weights(closes, days, FuturesRule.TREND, variant, FUTURES_VOL_WINDOW)

    assert plan.weights[FUTURES_VOL_WINDOW].tolist() == [0.0, 0.0]


def test_holding_an_asset_whose_vol_is_zero_is_rejected() -> None:
    days = weekdays(date(2026, 1, 5), date(2026, 4, 30))
    variant = FuturesVariant("v", target_vol=0.2)

    with pytest.raises(ValueError, match="흔들림이 0"):
        plan_weights({"flat": np.full(len(days), 50.0)}, days, FuturesRule.VOL_PARITY_HOLD, variant, FUTURES_VOL_WINDOW)
