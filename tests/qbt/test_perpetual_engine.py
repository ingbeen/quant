from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from qbt.backtest.engines.perpetual_engine import (
    DailyFunding,
    PerpetualBars,
    PreparedPerpetual,
    blend_monthly,
    core_alone,
    daily_funding,
    load_daily_funding,
    long_short_trades,
    ma_sides,
    match_drawdown,
    measure_account,
    moving_average,
    prepare_perpetual_experiment,
    run_perpetual_account,
    run_perpetual_experiment,
    trade_stats,
)
from qbt.backtest.futures_types import AccountPath
from qbt.backtest.perpetual_configs import PerpetualExperimentConfig

MAINTENANCE = 0.005
FIRST = date(2026, 3, 1)


def _days(n: int, first: date = FIRST) -> list[date]:
    return [first + timedelta(days=i) for i in range(n)]


def _bars(
    opens: list[float],
    closes: list[float],
    *,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> PerpetualBars:
    pairs = list(zip(opens, closes, strict=True))
    return PerpetualBars(
        dates=_days(len(opens)),
        opens=np.array(opens, dtype=float),
        highs=np.array(highs if highs is not None else [max(p) for p in pairs], dtype=float),
        lows=np.array(lows if lows is not None else [min(p) for p in pairs], dtype=float),
        closes=np.array(closes, dtype=float),
    )


def _no_funding(n: int) -> DailyFunding:
    return DailyFunding(long_pays=np.zeros(n), short_receives=np.zeros(n))


def _run(
    bars: PerpetualBars, sides: list[int], *, funding: DailyFunding | None = None, cost: float = 0.0, start: int = 0
) -> AccountPath:
    return run_perpetual_account(
        bars,
        np.array(sides),
        funding if funding is not None else _no_funding(len(sides)),
        start,
        initial_capital=1000.0,
        cost_rate=cost,
        maintenance_rate=MAINTENANCE,
    )


def test_short_profit_is_measured_on_the_quantity_fixed_at_entry() -> None:
    bars = _bars([100, 100, 80, 120], [100, 80, 120, 50])

    path = _run(bars, [-1, -1, -1, -1])

    assert path.equity.tolist() == pytest.approx([1000, 1200, 800, 1500], rel=1e-12)


def test_long_profit_follows_the_price_from_the_next_open() -> None:
    bars = _bars([90, 100, 110], [95, 110, 121])

    path = _run(bars, [1, 1, 1])

    assert path.equity.tolist() == pytest.approx([1000, 1100, 1210], rel=1e-12)


def test_direction_change_pays_the_cost_twice_and_resizes_to_the_account() -> None:
    bars = _bars([100, 100, 120], [100, 110, 108])

    path = _run(bars, [1, -1, -1], cost=0.01)

    assert path.equity.tolist() == pytest.approx([1000, 1090, 1284.02], abs=1e-9)
    first, second = path.trades
    assert (first.side, first.entry_price, first.exit_date, first.exit_price) == (1, 100, bars.dates[2], 120)
    assert (first.contribution, first.entry_equity) == pytest.approx((178.0, 1000.0), abs=1e-9)
    assert (second.side, second.entry_date, second.exit_date, second.exit_price) == (-1, bars.dates[2], None, 108)
    assert (second.contribution, second.entry_equity) == pytest.approx((106.02, 1178.0), abs=1e-9)


def test_side_zero_closes_the_position_and_leaves_cash_untouched() -> None:
    bars = _bars([100, 100, 110, 200], [100, 105, 150, 300])
    funding = DailyFunding(long_pays=np.full(4, 0.001), short_receives=np.full(4, 0.001))

    path = _run(bars, [0, 1, 0, 0], funding=funding)

    held = 1000 * 150 / 110 - 1000 / 110 * 150 * 0.001
    assert path.equity.tolist() == pytest.approx([1000, 1000, held, held + 1000 / 110 * 50], rel=1e-12)
    assert [t.exit_date for t in path.trades] == [bars.dates[3]]


@pytest.mark.parametrize(
    ("side", "rate", "expected"),
    [(1, 0.001, 999.0), (-1, 0.001, 1001.0), (1, -0.001, 1001.0), (-1, -0.001, 999.0)],
    ids=["long_pays_positive", "short_receives_positive", "long_receives_negative", "short_pays_negative"],
)
def test_funding_moves_from_long_to_short_when_positive_and_back_when_negative(
    side: int, rate: float, expected: float
) -> None:
    bars = _bars([100, 100], [100, 100])
    funding = DailyFunding(long_pays=np.full(2, rate), short_receives=np.full(2, rate))

    path = _run(bars, [side, side], funding=funding)

    assert path.equity[-1] == pytest.approx(expected, abs=1e-9)
    assert path.trades[0].contribution == pytest.approx(expected - 1000, abs=1e-9)


def test_unlevered_short_survives_just_below_the_liquidation_price() -> None:
    bars = _bars([100, 100, 150], [100, 150, 120], highs=[100, 199.00, 150])

    path = _run(bars, [-1, -1, -1])

    assert path.wiped_date is None
    assert path.equity[-1] == pytest.approx(800, abs=1e-9)


def test_unlevered_short_is_liquidated_just_above_the_liquidation_price_and_stays_at_zero() -> None:
    bars = _bars([100, 100, 150, 100], [100, 150, 120, 50], highs=[100, 199.01, 150, 100])

    path = _run(bars, [-1, -1, 1, 1])

    assert path.wiped_date == bars.dates[1]
    assert path.equity.tolist() == [1000, 0, 0, 0]
    (trade,) = path.trades
    assert (trade.exit_date, trade.contribution) == (bars.dates[1], pytest.approx(-1000.0))


def test_unlevered_long_survives_a_crash_that_leaves_one_percent() -> None:
    bars = _bars([100, 100], [100, 2], lows=[100, 1])

    path = _run(bars, [1, 1])

    assert path.wiped_date is None
    assert path.equity[-1] == pytest.approx(20, abs=1e-9)


def test_long_that_paid_funding_is_liquidated_at_the_low_of_the_day() -> None:
    bars = _bars([100, 100, 100], [100, 100, 50], lows=[100, 100, 1])
    funding = DailyFunding(long_pays=np.full(3, 0.02), short_receives=np.full(3, 0.02))

    path = _run(bars, [1, 1, 1], funding=funding)

    assert path.equity.tolist() == pytest.approx([1000, 980, 0], abs=1e-9)
    assert path.wiped_date == bars.dates[2]


def test_account_starts_at_the_start_row_and_ignores_earlier_signals() -> None:
    bars = _bars([100, 50, 100, 110], [50, 100, 100, 121])

    path = _run(bars, [1, 1, 1, 1], start=2)

    assert path.dates == bars.dates[2:]
    assert path.equity.tolist() == pytest.approx([1000, 1100], rel=1e-12)


def _zigzag() -> tuple[list[float], list[float]]:
    closes = [100, 104, 99, 103, 108, 101, 96, 98, 105, 109, 103, 97, 95, 102, 107, 100]
    opens = [100, *(c + 0.5 for c in closes[:-1])]
    return [float(o) for o in opens], [float(c) for c in closes]


def _sides(closes: list[float]) -> np.ndarray:
    values = np.array(closes)
    return ma_sides(values, moving_average(values, 3))


def _fills(path: AccountPath) -> list[tuple[object, ...]]:
    return [
        (t.side, t.entry_date, t.entry_price, t.exit_date, t.exit_price if t.exit_date is not None else None)
        for t in path.trades
    ]


def test_last_close_does_not_change_any_fill_made_before_it() -> None:
    opens, closes = _zigzag()
    changed = [*closes[:-1], closes[-1] * 1.5]

    base = _run(_bars(opens, closes), _sides(closes).tolist(), start=2)
    moved = _run(_bars(opens, changed), _sides(changed).tolist(), start=2)

    assert len(base.trades) > 3
    assert _fills(moved) == _fills(base)
    assert moved.equity[:-1].tolist() == base.equity[:-1].tolist()


def test_fill_uses_the_next_open_not_the_open_of_the_signal_day() -> None:
    opens, closes = _zigzag()
    sides = _sides(closes)
    signal_row = next(i for i in range(3, len(closes)) if sides[i] != sides[i - 1])

    path = _run(_bars(opens, closes), sides.tolist(), start=2)

    entry = next(t for t in path.trades if t.entry_date == _days(len(closes))[signal_row + 1])
    assert entry.entry_price == opens[signal_row + 1]


def test_side_is_long_above_short_below_and_flat_exactly_on_the_average() -> None:
    sides = _sides([10.0, 20.0, 30.0, 10.0, 20.0, 20.0, 20.0])

    assert sides.tolist() == [0, 0, 1, -1, 0, 1, 0]


def test_blend_returns_to_the_weights_only_when_the_month_changes() -> None:
    dates = [date(2026, 1, 30), date(2026, 1, 31), date(2026, 2, 1), date(2026, 2, 2)]
    first, second = np.array([100, 110, 121, 121.0]), np.array([100, 90, 90, 108.0])

    blended = blend_monthly(dates, [first, second], [0.5, 0.5], 1000.0)

    assert blended.tolist() == pytest.approx([1000, 1000, 1050, 1150], rel=1e-12)


def test_blend_refuses_a_wiped_share_instead_of_reviving_it() -> None:
    dates = [date(2026, 1, 31), date(2026, 2, 1)]

    with pytest.raises(ValueError, match="소멸"):
        blend_monthly(dates, [np.array([100, 0.0]), np.array([100, 110.0])], [0.5, 0.5], 1000.0)


def test_blend_refuses_weights_that_do_not_add_up_to_one() -> None:
    dates = [date(2026, 1, 31), date(2026, 2, 1)]

    with pytest.raises(ValueError, match="합"):
        blend_monthly(dates, [np.array([100, 101.0]), np.array([100, 110.0])], [0.5, 0.4], 1000.0)


def test_equal_drawdowns_need_no_cash() -> None:
    dates = _days(3)
    path = np.array([100, 80, 100.0])

    match = match_drawdown(dates, path, path * 2, np.zeros(3))

    assert (match.cash_in_first, match.cash_in_second) == (0.0, 0.0)
    assert match.drawdown_pct == pytest.approx(-20, abs=1e-9)


@pytest.mark.parametrize("deep_first", [True, False])
def test_cash_earning_the_base_rate_goes_only_into_the_deeper_account(deep_first: bool) -> None:
    dates = _days(3)
    deep, shallow = np.array([100, 50, 100.0]), np.array([100, 80, 110.0])
    annual_rate_of_one_permille_a_day = np.full(3, 0.36525)
    accounts = (deep, shallow) if deep_first else (shallow, deep)

    match = match_drawdown(dates, *accounts, annual_rate_of_one_permille_a_day)

    cash = 0.3 / 0.501
    mixed_end = (1 - cash) + cash * 1.001**2
    deep_cash, shallow_cash = match.cash_in_first, match.cash_in_second
    deep_cagr, shallow_cagr = match.first_cagr, match.second_cagr
    if not deep_first:
        deep_cash, shallow_cash, deep_cagr, shallow_cagr = shallow_cash, deep_cash, shallow_cagr, deep_cagr
    assert deep_cash == pytest.approx(cash, abs=1e-9)
    assert shallow_cash == 0.0
    assert match.drawdown_pct == pytest.approx(-20, abs=1e-6)
    assert deep_cagr == pytest.approx((mixed_end ** (365.25 / 2) - 1) * 100, rel=1e-6)
    assert shallow_cagr == pytest.approx((1.1 ** (365.25 / 2) - 1) * 100, rel=1e-9)


def test_cash_follows_the_rate_of_each_day() -> None:
    deep, shallow = np.array([100, 50, 100.0]), np.array([100, 80, 100.0])

    match = match_drawdown(_days(3), deep, shallow, np.array([0.0, 0.36525, 0.73050]))

    cash = 0.3 / 0.501
    mixed_end = (1 - cash) + cash * 1.001 * 1.002
    assert match.first_cagr == pytest.approx((mixed_end ** (365.25 / 2) - 1) * 100, rel=1e-6)


def _core(dates: list[date]) -> pd.DataFrame:
    return pd.DataFrame({"Date": dates, "equity": np.linspace(100, 130, len(dates)) + np.arange(len(dates)) % 2})


def test_segments_are_measured_from_the_close_before_them() -> None:
    dates = [
        date(2024, 12, 31),
        date(2025, 6, 30),
        date(2025, 9, 30),
        date(2025, 12, 31),
        date(2026, 6, 30),
        date(2026, 12, 22),
    ]
    equity = np.array([100, 150, 75, 120, 90, 150.0])

    metrics = measure_account(dates, equity, _core(dates[:5]))

    assert metrics.full.mdd == pytest.approx(-50, abs=1e-9)
    assert metrics.full.cagr == pytest.approx((1.5 ** (365.25 / 721) - 1) * 100, rel=1e-9)
    assert metrics.through_split.cagr == pytest.approx((1.2 ** (365.25 / 365) - 1) * 100, rel=1e-9)
    assert metrics.through_split.mdd == pytest.approx(-50, abs=1e-9)
    assert metrics.after_split_return_pct == pytest.approx(25, abs=1e-9)
    assert metrics.after_split_mdd == pytest.approx(-25, abs=1e-9)
    assert metrics.yearly_returns == [{"year": 2025, "return_pct": 20.0}, {"year": 2026, "return_pct": 25.0}]
    assert metrics.mean_year_pct == pytest.approx(22.5, abs=1e-9)
    assert metrics.mean_year_without_best_pct == pytest.approx(10.0, abs=1e-9)


def test_yearly_mean_is_taken_before_rounding() -> None:
    dates = [date(2023, 12, 31), date(2024, 12, 31), date(2025, 12, 31), date(2026, 12, 22)]
    equity = 100 * np.cumprod([1.0, 1.10004, 1.20004, 1.30004])

    metrics = measure_account(dates, equity, _core(dates))

    assert [row["return_pct"] for row in metrics.yearly_returns] == [10.0, 20.0, 30.0]
    assert metrics.mean_year_pct == pytest.approx(20.004, abs=1e-9)
    assert metrics.mean_year_without_best_pct == pytest.approx(30.008 / 3, abs=1e-9)


def test_next_year_figures_use_the_peak_inside_that_year_and_leave_later_years_out() -> None:
    dates = [
        date(2025, 6, 30),
        date(2025, 12, 31),
        date(2026, 3, 31),
        date(2026, 6, 30),
        date(2026, 12, 31),
        date(2027, 1, 31),
        date(2027, 4, 30),
    ]
    equity = np.array([100, 120, 180, 90, 150, 30, 600.0])

    metrics = measure_account(dates, equity, _core(dates[:5]))

    assert metrics.after_split_return_pct == pytest.approx(25, abs=1e-9)
    assert metrics.after_split_mdd == pytest.approx(-50, abs=1e-9)
    assert metrics.full.mdd == pytest.approx((30 / 180 - 1) * 100, abs=1e-9)


def test_core_comparison_stops_at_the_last_core_day() -> None:
    dates = [
        date(2025, 10, 31),
        date(2025, 11, 30),
        date(2025, 12, 31),
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
    ]
    core_dates = dates[:5]

    metrics = measure_account(dates, np.array([100, 110, 105, 120, 118, 5000.0]), _core(core_dates))

    assert (metrics.core.start_date, metrics.core.end_date) == (core_dates[0], core_dates[-1])
    assert max(cagr for cagr, _ in metrics.core.blends_pre_tax.values()) < 1000


def test_core_alone_covers_only_the_days_shared_with_the_account() -> None:
    dates = [date(2025, 1, 1), date(2025, 7, 1), date(2025, 12, 31), date(2026, 1, 1)]
    core = pd.DataFrame({"Date": [date(2024, 1, 1), *dates[:3]], "equity": [1000.0, 100.0, 80.0, 120.0]})

    metrics = core_alone(dates, core)

    assert metrics.mdd == pytest.approx(-20, abs=1e-9)
    assert metrics.cagr == pytest.approx((1.2 ** (365.25 / 364) - 1) * 100, rel=1e-9)


def test_trade_stats_split_by_average_and_side() -> None:
    trades = pd.DataFrame(
        {
            "variant": ["long_short_20"] * 6 + ["long_short_50"],
            "side": [1, 1, 1, 1, 1, -1, -1],
            "price_change_pct": [30.0, -4.0, 20.0, -2.0, 10.0, -5.0, 8.0],
            "exit_date": [FIRST] * 7,
        }
    )

    stats = {(row["variant"], row["side"]): row for row in trade_stats(trades).to_dict("records")}

    longs = stats["long_short_20", 1]
    assert longs["count"] == 5
    assert longs["win_rate_pct"] == pytest.approx(60, abs=1e-9)
    assert longs["median_pct"] == pytest.approx(10, abs=1e-9)
    assert longs["mean_pct"] == pytest.approx(10.8, abs=1e-9)
    assert longs["sum_without_best3_pct"] == pytest.approx(-6, abs=1e-9)
    assert stats["long_short_20", -1]["win_rate_pct"] == 0
    assert stats["long_short_50", -1]["sum_without_best3_pct"] == 0
    assert len(stats) == 3


def test_long_row_comes_before_short_row_even_when_the_first_trade_is_short() -> None:
    trades = pd.DataFrame(
        {"variant": ["a", "a"], "side": [-1, 1], "price_change_pct": [1.0, 2.0], "exit_date": [FIRST, FIRST]}
    )

    assert trade_stats(trades)["side"].tolist() == [1, -1]


def test_trade_still_open_is_counted_apart_and_kept_out_of_the_stats() -> None:
    trades = pd.DataFrame(
        {
            "variant": ["long_short_20"] * 3 + ["long_short_50"],
            "side": [-1, -1, -1, -1],
            "price_change_pct": [-5.0, 3.0, 40.0, 40.0],
            "exit_date": [FIRST, FIRST, None, None],
        }
    )

    ended, only_open = trade_stats(trades).to_dict("records")

    assert (ended["count"], ended["open_count"]) == (2, 1)
    assert (ended["win_rate_pct"], ended["mean_pct"]) == pytest.approx((50.0, -1.0), abs=1e-9)
    assert (only_open["count"], only_open["open_count"]) == (0, 1)
    assert np.isnan(only_open["mean_pct"])


def _write_funding(path: Path, days: list[date], values: list[float]) -> Path:
    pd.DataFrame({"Date": days, "Value": values}).to_csv(path, index=False)
    return path


@pytest.mark.parametrize(
    ("frame", "pattern"),
    [
        (pd.DataFrame({"Date": ["2020-01-01"], "Rate": [0.0001]}), "열"),
        (pd.DataFrame({"Date": [], "Value": []}), "행이 없"),
        (pd.DataFrame({"Date": ["2020-01-01", "2020-01-02"], "Value": [0.0001, None]}), "빈"),
        (pd.DataFrame({"Date": ["2020-01-01", "2020-01-01"], "Value": [0.0001, 0.0001]}), "두 번"),
        (pd.DataFrame({"Date": ["2020-01-01", "2020-01-03"], "Value": [0.0001, 0.0001]}), "빠진"),
        (pd.DataFrame({"Date": ["2020-01-01", "2020-01-02"], "Value": [0.03, 0.47]}), "단위"),
    ],
    ids=["wrong_column", "empty", "blank", "duplicate", "gap", "percent_unit"],
)
def test_broken_funding_file_stops(tmp_path: Path, frame: pd.DataFrame, pattern: str) -> None:
    path = tmp_path / "funding.csv"
    frame.to_csv(path, index=False)

    with pytest.raises(ValueError, match=pattern):
        load_daily_funding(path)


def test_missing_funding_file_tells_where_to_get_it(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="quant-data"):
        load_daily_funding(tmp_path / "none.csv")


def test_assumed_funding_ends_on_september_tenth_and_actual_starts_the_next_day(tmp_path: Path) -> None:
    days = _days(4, date(2019, 9, 9))
    actual = load_daily_funding(_write_funding(tmp_path / "f.csv", days[1:], [0.0007, -0.0002, 0.0003]))

    funding = daily_funding(days, actual)

    assert funding.long_pays.tolist() == pytest.approx([0.11 / 365, 0.11 / 365, -0.0002, 0.0003], abs=1e-15)
    assert funding.short_receives.tolist() == [0, 0, -0.0002, 0.0003]


def test_funding_that_ends_before_the_prices_stops(tmp_path: Path) -> None:
    days = _days(5, date(2019, 9, 10))
    actual = load_daily_funding(_write_funding(tmp_path / "f.csv", days[:-1], [0.0001] * 4))

    with pytest.raises(ValueError, match="펀딩비"):
        daily_funding(days, actual)


def _config(
    tmp_path: Path, prices: pd.DataFrame, funding_days: list[date], start: date, windows: tuple[int, ...] = (2, 5)
) -> PerpetualExperimentConfig:
    prices.to_csv(tmp_path / "BTCUSD_raw.csv", index=False)
    _write_funding(tmp_path / "funding.csv", funding_days, [0.0001] * len(funding_days))
    return PerpetualExperimentConfig(
        experiment_name="t",
        display_name="t",
        price_path=tmp_path / "BTCUSD_raw.csv",
        funding_path=tmp_path / "funding.csv",
        ma_windows=windows,
        start_date=start,
        result_dir=tmp_path / "out",
    )


def _price_frame(days: list[date]) -> pd.DataFrame:
    closes = 100 + np.arange(len(days), dtype=float)
    return pd.DataFrame(
        {"Date": days, "Open": closes, "High": closes + 1, "Low": closes - 1, "Close": closes, "Volume": 1.0}
    )


MONTHLY_RATES = pd.Series([0.03, 0.03], index=pd.PeriodIndex(["2020-01", "2020-02"], freq="M"))


def test_prepared_experiment_starts_on_the_configured_close(tmp_path: Path) -> None:
    days = _days(12, date(2020, 1, 1))

    prepared = prepare_perpetual_experiment(_config(tmp_path, _price_frame(days), days, days[4]), MONTHLY_RATES)

    assert prepared.bars.dates[prepared.start_index] == days[4]
    assert set(prepared.sides) == {2, 5}
    assert prepared.sides[5][4:].tolist() == [1] * 8


@pytest.mark.parametrize(
    ("dropped_price_row", "funding_rows", "start_row", "pattern"),
    [(6, 12, 4, "빠진"), (None, 11, 4, "펀딩비"), (None, 12, 3, "이동평균"), (None, 12, 20, "시작일")],
    ids=["price_gap", "short_funding", "warmup_not_done", "start_outside"],
)
def test_bad_inputs_stop_before_anything_is_written(
    tmp_path: Path, dropped_price_row: int | None, funding_rows: int, start_row: int, pattern: str
) -> None:
    days = _days(12, date(2020, 1, 1))
    prices = _price_frame(days)
    if dropped_price_row is not None:
        prices = prices.drop(index=dropped_price_row)
    config = _config(tmp_path, prices, days[:funding_rows], days[0] + timedelta(days=start_row))

    with pytest.raises(ValueError, match=pattern):
        prepare_perpetual_experiment(config, MONTHLY_RATES)
    assert not config.result_dir.exists()


def _prepared(
    tmp_path: Path, closes: list[float], *, windows: tuple[int, ...] = (2, 5), start_row: int = 4
) -> PreparedPerpetual:
    days = _days(len(closes), date(2020, 1, 1))
    prices = _price_frame(days)
    prices["Close"] = closes
    prices["Open"] = [closes[0], *closes[:-1]]
    prices["High"] = prices[["Open", "Close"]].max(axis=1)
    prices["Low"] = prices[["Open", "Close"]].min(axis=1)
    return prepare_perpetual_experiment(_config(tmp_path, prices, days, days[start_row], windows), MONTHLY_RATES)


def test_falling_market_leaves_long_only_in_cash_and_makes_short_only_equal_to_long_short(tmp_path: Path) -> None:
    outcome = run_perpetual_experiment(_prepared(tmp_path, [100.0 - 2 * i for i in range(12)]))

    assert outcome.equities["long_only"].tolist() == pytest.approx([10_000_000.0] * 8, rel=1e-12)
    assert outcome.equities["short_only"].tolist() == outcome.equities["long_short"].tolist()
    assert outcome.equities["long_short"][-1] > 10_000_000


def test_spot_hold_pays_the_cost_once_and_no_funding(tmp_path: Path) -> None:
    closes = [100.0 + 2 * i for i in range(12)]
    outcome = run_perpetual_experiment(_prepared(tmp_path, closes))

    assert outcome.equities["spot_hold"][-1] == pytest.approx(10_000_000 * (closes[-1] / closes[4] - 0.001), rel=1e-12)
    assert outcome.equities["long_only"][-1] < outcome.equities["spot_hold"][-1]


def test_long_short_is_the_equal_split_of_its_single_average_accounts(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, [100, 104, 99, 103, 108, 101, 96, 98, 105, 109, 103, 97])
    outcome = run_perpetual_experiment(prepared)

    singles = [outcome.equities["long_short_2"], outcome.equities["long_short_5"]]
    assert singles[0].tolist() != singles[1].tolist()
    assert outcome.equities["long_short"].tolist() == pytest.approx(((singles[0] + singles[1]) / 2).tolist(), rel=1e-12)
    assert set(outcome.long_short_shares) == {"long_short_2", "long_short_5"}


def test_trades_are_listed_by_window_length_then_date_not_by_the_text_of_the_name(tmp_path: Path) -> None:
    closes = [100.0 + 10 * ((i // 3) % 2) + i % 3 for i in range(30)]
    outcome = run_perpetual_experiment(_prepared(tmp_path, closes, windows=(5, 10), start_row=9))

    trades = long_short_trades(outcome)

    assert trades["variant"].unique().tolist() == ["long_short_5", "long_short_10"]
    for _, group in trades.groupby("variant"):
        assert group["entry_date"].is_monotonic_increasing


def test_experiment_applies_the_maintenance_margin_to_every_share(tmp_path: Path) -> None:
    closes = [100.0 - 2 * i for i in range(12)]
    prepared = _prepared(tmp_path, closes)
    highs = prepared.bars.highs.copy()
    highs[5] = prepared.bars.opens[5] * 1.995
    spiked = replace(prepared, bars=replace(prepared.bars, highs=highs))

    with pytest.raises(ValueError, match="소멸"):
        run_perpetual_experiment(spiked)
