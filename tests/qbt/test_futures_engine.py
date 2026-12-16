import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from qbt.backtest.engines.futures_engine import (
    AlignedPrices,
    DailyRates,
    check_saved_periods,
    compare_with_core,
    daily_rates,
    find_start_index,
    load_monthly_rates,
    require_current_core,
    run_account,
    truncate_prices,
    worst_window_loss_pct,
)
from qbt.backtest.futures_types import FuturesExperimentConfig, FuturesRule

DAILY_RATE_0_1PCT = 0.36525
DAYS = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)]


def _prices(opens: list[float], closes: list[float], days: list[date] = DAYS) -> AlignedPrices:
    return AlignedPrices(dates=days, opens={"a": np.array(opens)}, closes={"a": np.array(closes)})


def _rates(rate: float, n: int = len(DAYS)) -> DailyRates:
    return DailyRates(annual=np.full(n, rate), carried_months=[])


def _weights(n: int, decisions: dict[int, float]) -> np.ndarray:
    weights = np.full((n, 1), np.nan)
    for i, w in decisions.items():
        weights[i, 0] = w
    return weights


def _run(prices: AlignedPrices, rate: float, decisions: dict[int, float], *, cost: float = 0.0, taxed: bool = False):
    n = len(prices.dates)
    return run_account(
        prices, _rates(rate, n), _weights(n, decisions), 0, 1000.0, cost, taxed=taxed, record_trades=True
    )


def test_unit_weight_without_financing_or_cost_follows_the_asset_from_the_next_open() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])

    path = _run(prices, 0.0, {0: 1.0})

    assert path.equity.tolist() == pytest.approx([1000, 1100, 990, 1089], rel=1e-12)


def test_zero_weight_earns_only_collateral_interest() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])

    path = _run(prices, DAILY_RATE_0_1PCT, {0: 0.0})

    assert path.equity.tolist() == pytest.approx([1000, 1001, 1002.001, 1003.003001], rel=1e-12)


def test_double_weight_pays_financing_on_the_borrowed_part_and_units_stay_fixed_between_decisions() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])

    path = _run(prices, DAILY_RATE_0_1PCT, {0: 2.0})

    assert path.equity[1] == pytest.approx(1000 * (1 + 2 * 0.10 - 2 * 0.001 + 0.001), rel=1e-12)
    assert path.equity[2] == pytest.approx(1199 + 20 * (109.9 * (0.9 - 0.001) - 109.9) + 1.199, rel=1e-12)


def test_overnight_gap_is_earned_with_the_previous_position_before_the_open_rebalance() -> None:
    prices = _prices([100, 100, 120, 120], [100, 100, 100, 100])

    path = _run(prices, 0.0, {0: 1.0, 1: 0.0})

    assert path.equity.tolist() == pytest.approx([1000, 1000, 1200, 1200], rel=1e-12)


def test_cost_is_the_rate_times_the_traded_notional() -> None:
    prices = _prices([100, 100, 100, 100], [100, 100, 100, 100])

    path = _run(prices, 0.0, {0: 1.0}, cost=0.001)

    assert path.equity[1] == pytest.approx(999, rel=1e-12)


def test_short_position_gains_when_the_price_falls_and_earns_financing() -> None:
    prices = _prices([100, 100], [100, 90], DAYS[:2])

    path = _run(prices, DAILY_RATE_0_1PCT, {0: -1.0})

    assert path.equity[1] == pytest.approx(1000 * (1 + 0.10 + 0.001 + 0.001), rel=1e-12)


def test_after_tax_takes_futures_tax_on_realized_gains_at_year_end_only() -> None:
    days = [date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31)]
    prices = _prices([100, 100, 110], [100, 110, 110], days)

    pre = _run(prices, 0.0, {0: 1.0, 1: 0.0})
    post = _run(prices, 0.0, {0: 1.0, 1: 0.0}, taxed=True)

    assert pre.equity[-1] == pytest.approx(1100, rel=1e-12)
    assert post.equity[-1] == pytest.approx(1100 - 0.11 * 100, rel=1e-12)


def test_unrealized_gains_are_not_taxed() -> None:
    days = [date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31)]
    prices = _prices([100, 100, 110], [100, 110, 121], days)

    post = _run(prices, 0.0, {0: 1.0}, taxed=True)

    assert post.equity[-1] == pytest.approx(1210, rel=1e-12)


def test_loss_year_pays_no_tax_and_the_loss_does_not_carry_forward() -> None:
    days = [
        date(2025, 12, 29),
        date(2025, 12, 30),
        date(2025, 12, 31),
        date(2026, 1, 2),
        date(2026, 1, 5),
        date(2026, 1, 6),
    ]
    prices = _prices([100, 100, 90, 90, 90, 99], [100, 90, 90, 90, 99, 99], days)

    post = _run(prices, 0.0, {0: 1.0, 1: 0.0, 3: 1.0, 4: 0.0}, taxed=True)

    assert post.equity[2] == pytest.approx(900, rel=1e-12)
    assert post.equity[-1] == pytest.approx(990 - 0.11 * 90, rel=1e-12)


def test_collateral_interest_is_taxed_at_the_interest_rate_at_year_end() -> None:
    days = [date(2025, 12, 26), date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31)]
    prices = _prices([100, 100, 100, 100], [100, 100, 100, 100], days)
    rate = 0.36525 / 3

    pre = _run(prices, rate, {0: 0.0})
    post = _run(prices, rate, {0: 0.0}, taxed=True)

    interest = pre.equity[-1] - 1000
    assert post.equity[-1] == pytest.approx(pre.equity[-1] - 0.154 * interest, rel=1e-12)


def test_account_below_zero_is_wiped_and_stays_empty() -> None:
    prices = _prices([100, 100, 70, 70], [100, 70, 70, 140])

    path = _run(prices, 0.0, {0: 4.0})

    assert path.wiped_date == DAYS[1]
    assert path.equity.tolist()[1:] == [0.0, 0.0, 0.0]
    assert path.final_weights == {"a": 0.0}


def test_trades_record_side_one_times_open_prices_and_contribution() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])

    path = _run(prices, 0.0, {0: 1.0, 1: -1.0})

    long_trade, short_trade = path.trades
    assert (long_trade.side, long_trade.entry_price, long_trade.exit_date, long_trade.exit_price) == (
        1,
        100,
        DAYS[2],
        110,
    )
    assert long_trade.contribution == pytest.approx(100, rel=1e-12)
    assert (short_trade.side, short_trade.entry_date, short_trade.exit_date) == (-1, DAYS[2], None)
    assert short_trade.exit_price == 108.9


def test_monthly_rates_reject_gaps_duplicates_and_percent_units(tmp_path: Path) -> None:
    cases = {
        "gap.csv": "DATE,VALUE\n2026-01,0.03\n2026-03,0.03\n",
        "dup.csv": "DATE,VALUE\n2026-01,0.03\n2026-01,0.03\n",
        "pct.csv": "DATE,VALUE\n2026-01,3.88\n",
    }
    for name, text in cases.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    for name, match in (("gap.csv", "빠진 달"), ("dup.csv", "두 번"), ("pct.csv", "퍼센트")):
        with pytest.raises(ValueError, match=match):
            load_monthly_rates(tmp_path / name)


def test_daily_rates_carry_the_last_month_for_at_most_two_months(tmp_path: Path) -> None:
    path = tmp_path / "rates.csv"
    path.write_text("DATE,VALUE\n2026-01,0.01\n2026-02,0.02\n", encoding="utf-8")
    monthly = load_monthly_rates(path)

    rates = daily_rates([date(2026, 1, 5), date(2026, 2, 2), date(2026, 4, 1)], monthly)

    assert rates.annual.tolist() == [0.01, 0.02, 0.02]
    assert rates.carried_months == ["2026-04"]
    with pytest.raises(ValueError, match="달 뒤"):
        daily_rates([date(2026, 5, 1)], monthly)
    with pytest.raises(ValueError, match="첫 달"):
        daily_rates([date(2025, 12, 31)], monthly)


def test_start_and_end_must_be_calendar_trading_days() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])

    with pytest.raises(ValueError, match="거래일이 아닙니다"):
        find_start_index(DAYS, date(2026, 1, 10))
    with pytest.raises(ValueError, match="거래일이 아닙니다"):
        truncate_prices(prices, date(2026, 1, 9))
    assert truncate_prices(prices, DAYS[2]).dates == DAYS[:3]


def test_core_comparison_refuses_a_core_that_ends_on_another_day() -> None:
    prices = _prices([100, 100, 110, 99], [100, 110, 99, 108.9])
    path = _run(prices, 0.0, {0: 1.0})
    core = pd.DataFrame({"Date": DAYS[:3], "equity": [1.0, 1.0, 1.0]})

    with pytest.raises(ValueError, match="끝날"):
        compare_with_core(path, core)


def test_core_comparison_of_identical_curves_blends_to_the_same_curve() -> None:
    days = [date(2026, m, 1 + d) for m in (1, 2, 3, 4) for d in (4, 11)]
    values = [100.0, 110.0, 105.0, 120.0, 90.0, 95.0, 130.0, 125.0]
    prices = AlignedPrices(dates=days, opens={"a": np.array([100.0, *values[:-1]])}, closes={"a": np.array(values)})
    path = run_account(
        prices, _rates(0.0, len(days)), _weights(len(days), {0: 1.0}), 0, 100.0, 0.0, taxed=False, record_trades=False
    )
    core = pd.DataFrame({"Date": days, "equity": path.equity})

    comparison = compare_with_core(path, core)

    assert comparison.monthly_correlation == pytest.approx(1.0, abs=1e-12)
    assert comparison.satellite_in_core_worst_pct == pytest.approx(comparison.core_worst_pct, abs=1e-9)
    _, blend_mdd = comparison.blends_pre_tax[0.2]
    assert blend_mdd == pytest.approx(comparison.core_worst_pct, abs=1e-9)


def test_worst_window_loss_is_the_largest_drop_over_that_many_days() -> None:
    equity = np.array([100.0, 90.0, 99.0, 79.2])

    assert worst_window_loss_pct(equity, 1) == pytest.approx(-20.0, abs=1e-9)
    assert worst_window_loss_pct(equity, 2) == pytest.approx(-12.0, abs=1e-9)


def test_account_that_gaps_below_zero_at_the_open_is_wiped_without_trading() -> None:
    prices = _prices([100, 100, 70, 50], [100, 100, 50, 50])

    path = _run(prices, 0.0, {0: 4.0, 1: 4.0})

    assert path.wiped_date == DAYS[2]
    assert path.equity.tolist() == pytest.approx([1000, 1000, 0, 0], rel=1e-12)
    assert path.final_weights == {"a": 0.0}
    assert [(t.side, t.exit_date, t.exit_price) for t in path.trades] == [(1, DAYS[2], 70)]


def test_trade_costs_go_to_the_trade_that_opens_or_closes_the_direction() -> None:
    prices = _prices([100, 100, 100, 100], [100, 100, 100, 100])

    path = _run(prices, 0.0, {0: 1.0, 1: -1.0}, cost=0.001)

    long_trade, short_trade = path.trades
    assert long_trade.contribution == pytest.approx(-2.0, rel=1e-12)
    assert short_trade.contribution == pytest.approx(-0.999, rel=1e-12)
    assert short_trade.entry_equity == pytest.approx(999.0, rel=1e-12)
    assert long_trade.contribution + short_trade.contribution == pytest.approx(path.equity[-1] - 1000, rel=1e-12)


def test_core_result_that_ends_before_the_current_data_is_rejected() -> None:
    core = pd.DataFrame({"Date": DAYS[:2], "equity": [1.0, 1.0]})

    with pytest.raises(ValueError, match="포트폴리오 러너"):
        require_current_core(core, DAYS[2])
    assert require_current_core(core, DAYS[1]) == DAYS[1]


def test_partial_run_refuses_saved_results_from_another_period(tmp_path: Path) -> None:
    def config(name: str) -> FuturesExperimentConfig:
        return FuturesExperimentConfig(name, name, (), FuturesRule.TREND, (), DAYS[0], tmp_path / name)

    saved, other_period, never_run = config("saved"), config("other"), config("never")
    for cfg, end in ((saved, DAYS[3]), (other_period, DAYS[2])):
        cfg.result_dir.mkdir()
        (cfg.result_dir / "summary.json").write_text(
            json.dumps({"start_date": str(DAYS[0]), "end_date": str(end)}), encoding="utf-8"
        )

    check_saved_periods([saved, never_run], DAYS[0], DAYS[3])
    with pytest.raises(ValueError, match="other"):
        check_saved_periods([saved, other_period], DAYS[0], DAYS[3])


def test_monthly_rates_reject_blank_values_and_files_without_rows(tmp_path: Path) -> None:
    (tmp_path / "blank.csv").write_text("DATE,VALUE\n2026-01,0.03\n2026-02,\n", encoding="utf-8")
    (tmp_path / "empty.csv").write_text("DATE,VALUE\n", encoding="utf-8")

    with pytest.raises(ValueError, match="빈 달"):
        load_monthly_rates(tmp_path / "blank.csv")
    with pytest.raises(ValueError, match="행이 없습니다"):
        load_monthly_rates(tmp_path / "empty.csv")
