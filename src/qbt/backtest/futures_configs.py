"""선물 대리 등록 실험 — 위성 후보(원자재 롱 · 숏 추세)와 비교 기준

위성 연구의 결론 · 근거는 docs/research/위성_전략_연구.md. 모든 실험은 같은 날(FUTURES_START_DATE) 시작한다 —
같은 기간에서 견준다. 그날은 원자재 5종 교집합 달력(첫날 UNG 상장 2007-04-18)에서 가장 긴 돌파 기간(150일)이 채워지는 날이다.
원자재는 선물 대신 ETF(원유 USO · 천연가스 UNG · 비철금속 DBB · 농산물 DBA · 은 SLV)로 잰다.
변형 값(돌파 기간 · 목표 흔들림)은 앞선 측정에서 쓴 값과 그 옆 값이다 — 결과를 보고 고른 하나가 아니라 모양을 보려는 격자다.
"""

from collections.abc import Sequence
from datetime import date
from typing import Final

from qbt.backtest.futures_types import FuturesAsset, FuturesExperimentConfig, FuturesRule, FuturesVariant
from qbt.common_constants import (
    FUTURES_DIR,
    FUTURES_RESULTS_DIR,
    GLD_SYNTHETIC_DATA_PATH,
    QQQ_SYNTHETIC_DATA_PATH,
    SPY_SYNTHETIC_DATA_PATH,
    TLT_SYNTHETIC_DATA_PATH,
)

FUTURES_START_DATE: Final = date(2007, 11, 19)
COMMODITY_TICKERS: Final = ("USO", "UNG", "DBB", "DBA", "SLV")
_BREAKOUTS: Final = ((55, 20), (100, 50), (150, 75))


def _trend_variants(
    breakouts: Sequence[tuple[int, int]], target_vols: Sequence[float], allow_short: bool
) -> tuple[FuturesVariant, ...]:
    return tuple(
        FuturesVariant(
            variant_id=f"breakout{entry}_{exit_}_vol{round(vol * 100)}",
            target_vol=vol,
            entry_window=entry,
            exit_window=exit_,
            allow_short=allow_short,
        )
        for entry, exit_ in breakouts
        for vol in target_vols
    )


_COMMODITY_ASSETS: Final = tuple(
    FuturesAsset(asset_id=ticker.lower(), data_path=FUTURES_DIR / f"{ticker}_adjusted.csv")
    for ticker in COMMODITY_TICKERS
)

_CORE_SAME_ASSETS: Final = (
    FuturesAsset("qqq", QQQ_SYNTHETIC_DATA_PATH),
    FuturesAsset("spy", SPY_SYNTHETIC_DATA_PATH),
    FuturesAsset("gld", GLD_SYNTHETIC_DATA_PATH),
    FuturesAsset("tlt", TLT_SYNTHETIC_DATA_PATH),
)

FUTURES_CONFIGS: Final[tuple[FuturesExperimentConfig, ...]] = (
    FuturesExperimentConfig(
        experiment_name="futures_commodity_trend_ls",
        display_name="원자재 롱 · 숏 추세",
        assets=_COMMODITY_ASSETS,
        rule=FuturesRule.TREND,
        variants=_trend_variants(_BREAKOUTS, (0.2, 0.3, 0.4, 0.5, 0.6), allow_short=True),
        start_date=FUTURES_START_DATE,
        result_dir=FUTURES_RESULTS_DIR / "futures_commodity_trend_ls",
    ),
    FuturesExperimentConfig(
        experiment_name="futures_commodity_trend_long",
        display_name="원자재 롱만 추세 (비교)",
        assets=_COMMODITY_ASSETS,
        rule=FuturesRule.TREND,
        variants=_trend_variants(_BREAKOUTS, (0.3, 0.4), allow_short=False),
        start_date=FUTURES_START_DATE,
        result_dir=FUTURES_RESULTS_DIR / "futures_commodity_trend_long",
    ),
    FuturesExperimentConfig(
        experiment_name="futures_commodity_hold",
        display_name="원자재 변동성 맞춤 보유 (비교 — 추세 없음)",
        assets=_COMMODITY_ASSETS,
        rule=FuturesRule.VOL_PARITY_HOLD,
        variants=tuple(FuturesVariant(variant_id=f"vol{round(v * 100)}", target_vol=v) for v in (0.2, 0.3, 0.4)),
        start_date=FUTURES_START_DATE,
        result_dir=FUTURES_RESULTS_DIR / "futures_commodity_hold",
    ),
    FuturesExperimentConfig(
        experiment_name="futures_core_trend_long",
        display_name="코어와 같은 4종목 추세 롱 (비교 — 종목이 코어와 겹침)",
        assets=_CORE_SAME_ASSETS,
        rule=FuturesRule.TREND,
        variants=_trend_variants(((150, 75),), (0.3, 0.4, 0.5), allow_short=False),
        start_date=FUTURES_START_DATE,
        result_dir=FUTURES_RESULTS_DIR / "futures_core_trend_long",
    ),
)


def get_futures_config(experiment_name: str) -> FuturesExperimentConfig:
    """이름으로 등록 실험을 찾는다.

    Raises:
        ValueError: 등록되지 않은 이름일 때
    """
    for config in FUTURES_CONFIGS:
        if config.experiment_name == experiment_name:
            return config
    raise ValueError(
        f"등록되지 않은 선물 대리 실험입니다: {experiment_name} — 등록 목록 {[c.experiment_name for c in FUTURES_CONFIGS]}"
    )
