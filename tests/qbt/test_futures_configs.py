from pathlib import Path

import pytest

from qbt.backtest.futures_configs import COMMODITY_TICKERS, FUTURES_CONFIGS, FUTURES_START_DATE, get_futures_config
from qbt.backtest.futures_types import FuturesRule


def test_experiment_and_variant_names_are_unique() -> None:
    names = [c.experiment_name for c in FUTURES_CONFIGS]

    assert len(names) == len(set(names))
    for config in FUTURES_CONFIGS:
        variant_ids = [v.variant_id for v in config.variants]
        assert len(variant_ids) == len(set(variant_ids)), config.experiment_name


def test_every_experiment_starts_on_the_same_day_so_results_share_one_period() -> None:
    assert {c.start_date for c in FUTURES_CONFIGS} == {FUTURES_START_DATE}


def test_commodity_experiments_read_the_five_commodity_etf_adjusted_files_in_the_futures_folder() -> None:
    expected = [Path("storage/futures") / f"{t}_adjusted.csv" for t in COMMODITY_TICKERS]

    commodity = [c for c in FUTURES_CONFIGS if c.experiment_name.startswith("futures_commodity_")]

    assert commodity
    for config in commodity:
        assert [a.data_path for a in config.assets] == expected


def test_core_same_comparison_reads_the_synthetic_series_like_every_other_backtest() -> None:
    config = get_futures_config("futures_core_trend_long")

    assert config.rule is FuturesRule.TREND
    assert all(a.data_path.name.endswith("_synthetic.csv") for a in config.assets)


def test_unknown_experiment_is_rejected() -> None:
    with pytest.raises(ValueError, match="등록되지 않은"):
        get_futures_config("futures_nope")
