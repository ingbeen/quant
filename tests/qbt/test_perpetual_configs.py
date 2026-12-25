from datetime import date
from pathlib import Path

from qbt.backtest.perpetual_configs import PERPETUAL_CONFIGS


def test_experiments_differ_only_in_the_first_judgement_day() -> None:
    starts = {c.experiment_name: c.start_date for c in PERPETUAL_CONFIGS}

    assert starts == {"perpetual_btc_2020": date(2019, 12, 31), "perpetual_btc_2014": date(2013, 12, 31)}
    assert {c.ma_windows for c in PERPETUAL_CONFIGS} == {(20, 50, 100, 200)}


def test_experiments_read_the_copies_exported_by_quant_data_and_write_to_their_own_folder() -> None:
    for config in PERPETUAL_CONFIGS:
        assert config.price_path == Path("storage/crypto/BTCUSD_raw.csv")
        assert config.funding_path == Path("storage/crypto/BTCUSDT_funding.csv")
        assert config.result_dir == Path("storage/results/perpetual") / config.experiment_name
