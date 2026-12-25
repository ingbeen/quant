"""무기한 선물 등록 실험 — 비트코인 이동평균 롱숏

규칙 · 가정은 `src/qbt/backtest/CLAUDE.md` 도메인 규칙 10, 결론 · 근거는 docs/research/위성_전략_연구.md 4.8.
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final

from qbt.common_constants import BTCUSD_DATA_PATH, BTCUSDT_FUNDING_DATA_PATH, PERPETUAL_RESULTS_DIR

_MA_WINDOWS: Final = (20, 50, 100, 200)


@dataclass(frozen=True)
class PerpetualExperimentConfig:
    """무기한 선물 실험 설정.

    Attributes:
        experiment_name: 실험 식별자 (결과 폴더 이름)
        display_name: 표시 이름
        price_path: 신호 · 체결 가격으로 쓰는 일봉
        funding_path: 하루 펀딩비 합계
        ma_windows: 계좌를 똑같이 나눠 맡길 이동평균 기간
        start_date: 첫 판단일. 그날 종가에 방향을 정하고 다음 날 시가에 연다
        result_dir: 결과 저장 폴더
    """

    experiment_name: str
    display_name: str
    price_path: Path
    funding_path: Path
    ma_windows: tuple[int, ...]
    start_date: date
    result_dir: Path


def _btc_config(experiment_name: str, display_name: str, start_date: date) -> PerpetualExperimentConfig:
    return PerpetualExperimentConfig(
        experiment_name=experiment_name,
        display_name=display_name,
        price_path=BTCUSD_DATA_PATH,
        funding_path=BTCUSDT_FUNDING_DATA_PATH,
        ma_windows=_MA_WINDOWS,
        start_date=start_date,
        result_dir=PERPETUAL_RESULTS_DIR / experiment_name,
    )


PERPETUAL_CONFIGS: Final[tuple[PerpetualExperimentConfig, ...]] = (
    _btc_config("perpetual_btc_2020", "비트코인 롱숏 2020년부터 (펀딩비 실제 기록)", date(2019, 12, 31)),
    _btc_config("perpetual_btc_2014", "비트코인 롱숏 2014년부터 (2019-09-10 까지 펀딩비 가정)", date(2013, 12, 31)),
)
