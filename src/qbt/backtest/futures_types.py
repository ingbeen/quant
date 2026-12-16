"""선물 대리 백테스트 타입 — 실험 설정 · 변형 · 계좌 경로

선물 대리 계좌(`engines/futures_engine.py`)가 읽는 설정과 내는 결과의 모양을 정의한다. 계좌 규칙은
`src/qbt/backtest/CLAUDE.md` 도메인 규칙 9 「선물 대리 계좌」.
"""

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path

import numpy as np
import pandas as pd

from qbt.common_constants import COL_DATE


class FuturesRule(Enum):
    """비중 규칙 — 무엇을 들지(방향)를 정한다. 크기는 둘 다 변동성 맞춤이다.

    TREND: 전날까지 진입 기간 최고가를 넘으면 롱 · 최저가를 깨면 숏(허용 시), 청산 기간 반대 돌파로 청산
    VOL_PARITY_HOLD: 늘 롱 — 추세 판단 없이 크기만 맞춘다
    """

    TREND = "추세"
    VOL_PARITY_HOLD = "변동성 맞춤 보유"


@dataclass(frozen=True)
class FuturesAsset:
    """선물 대리 자산 — 같은 자산의 ETF 수정주가를 선물 대신 쓴다.

    Attributes:
        asset_id: 자산 식별자 (결과 열 이름)
        data_path: 시세 파일 경로 (`load_stock_data` 로 읽는다)
    """

    asset_id: str
    data_path: Path


@dataclass(frozen=True)
class FuturesVariant:
    """실험 안의 변형 하나 — 같은 자산 · 규칙에서 값만 다르다.

    Attributes:
        variant_id: 변형 식별자 (결과 열 이름의 앞부분)
        target_vol: 묶음 목표 흔들림 (0.3 = 30%). 자산마다 target_vol ÷ √자산 수 만큼의 흔들림을 맡긴다
        entry_window: 추세 진입 돌파 기간 (거래일). 변동성 맞춤 보유는 0
        exit_window: 추세 청산 돌파 기간 (거래일). 변동성 맞춤 보유는 0
        allow_short: 추세에서 아래로 돌파하면 숏을 잡는가
    """

    variant_id: str
    target_vol: float
    entry_window: int = 0
    exit_window: int = 0
    allow_short: bool = False


@dataclass(frozen=True)
class FuturesExperimentConfig:
    """선물 대리 실험 설정.

    Attributes:
        experiment_name: 실험 식별자 (결과 폴더 이름)
        display_name: 표시 이름
        assets: 자산 묶음 — 시세는 모든 자산의 거래일 교집합으로 맞춘다
        rule: 비중 규칙
        variants: 변형들 — 같은 기간 · 같은 자산으로 돈다
        start_date: 첫 판단일. 그날 종가에 첫 비중을 정하고 다음 거래일 시가부터 보유한다.
            모든 변형의 워밍업이 그날 끝나 있어야 하고 교집합 달력의 거래일이어야 한다 (러너가 확인)
        result_dir: 결과 저장 폴더
    """

    experiment_name: str
    display_name: str
    assets: tuple[FuturesAsset, ...]
    rule: FuturesRule
    variants: tuple[FuturesVariant, ...]
    start_date: date
    result_dir: Path


@dataclass(frozen=True)
class TradeRecord:
    """추세 규칙의 거래 하나 — 방향이 정해진 날부터 그 방향이 끝난 날까지.

    가격은 1배 자산(ETF)의 체결일 시가다. 계좌 기여는 그 거래가 보유한 동안 계좌에 더한 손익(비용 · 선물 보유 비용 포함)이다.

    Attributes:
        asset_id: 자산
        side: 1 = 롱, -1 = 숏
        entry_date: 진입 체결일 (판단 다음 거래일)
        entry_price: 진입 체결일 1배 시가
        exit_date: 청산 체결일. 마지막 날까지 들고 있으면 None
        exit_price: 청산 체결일 1배 시가. 미청산이면 마지막 날 1배 종가
        contribution: 계좌 기여 (계좌 통화)
        entry_equity: 진입 체결 직전 계좌
    """

    asset_id: str
    side: int
    entry_date: date
    entry_price: float
    exit_date: date | None
    exit_price: float
    contribution: float
    entry_equity: float


@dataclass
class AccountPath:
    """선물 대리 계좌 한 번의 경로.

    Attributes:
        dates: 시작일부터 끝날까지 거래일
        equity: 거래일 종가의 계좌
        gross_exposure: 거래일 종가의 노출 합 ÷ 계좌 (롱 · 숏 절대값 합)
        wiped_date: 계좌가 0 이하가 된 날. 없으면 None — 그날부터 계좌는 0, 보유 없음
        trades: 추세 규칙의 거래 기록 (변동성 맞춤 보유는 비어 있다)
        final_weights: 끝날 종가의 자산별 보유 비중 (부호 포함)
    """

    dates: list[date]
    equity: np.ndarray
    gross_exposure: np.ndarray
    wiped_date: date | None
    trades: list[TradeRecord] = field(default_factory=list)
    final_weights: dict[str, float] = field(default_factory=dict)

    def to_frame(self, equity_col: str) -> pd.DataFrame:
        """날짜 · 계좌 열의 표 — `calculate_summary` · `calculate_period_performance` 가 읽는 모양."""
        return pd.DataFrame({COL_DATE: self.dates, equity_col: self.equity})
