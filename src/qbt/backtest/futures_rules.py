"""선물 대리 비중 규칙 — 판단일 · 흔들림 · 추세 방향 · 목표 비중 (순수 함수)

i 행의 판단은 i 행까지의 종가만 본다. 비중은 i 행 종가에 정해 i+1 행 시가에 적용한다(도메인 규칙 3).
판단일은 시작일 · 주 마지막 거래일 · 어느 자산이든 방향이 바뀐 날이다. 마지막 행은 다음 날이 없어 판단하지 않는다.
흔들림 창(FUTURES_VOL_WINDOW)과 자산 하나의 비중 상한(FUTURES_MAX_ASSET_WEIGHT)은 앞선 측정(위성 연구)에서 쓴 값이다 —
상한은 흔들림이 아주 작은 날 노출이 끝없이 커지지 않게 둔다.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from qbt.backtest.constants import FUTURES_MAX_ASSET_WEIGHT, FUTURES_VOL_WINDOW, TRADING_DAYS_PER_YEAR
from qbt.backtest.futures_types import FuturesRule, FuturesVariant


@dataclass(frozen=True)
class WeightPlan:
    """변형 하나의 판단 결과.

    Attributes:
        weights: (거래일 수, 자산 수) — 판단일 행에 그날 종가로 정한 목표 비중, 아닌 행은 NaN
        cap_hits: 판단일 × 보유 자산 짝 가운데 상한에 걸린 수
        held_pairs: 판단일 × 보유 자산 짝의 수
        last_row_target: 마지막 행을 판단일로 볼 때의 자산별 목표 비중 — 백테스트에는 쓰지 않는 참고값(다음 주문용)
    """

    weights: np.ndarray
    cap_hits: int
    held_pairs: int
    last_row_target: dict[str, float]

    @property
    def cap_hit_ratio(self) -> float | None:
        """판단일 × 보유 자산 짝 가운데 상한에 걸린 비율 — 보유가 없었으면 None."""
        return self.cap_hits / self.held_pairs if self.held_pairs else None


def week_end_flags(dates: Sequence[date]) -> np.ndarray:
    """주 마지막 거래일 — 다음 거래일과 ISO 연 · 주가 다르면 True. 마지막 행은 다음 날이 없어 False."""
    flags = np.zeros(len(dates), dtype=bool)
    for i in range(len(dates) - 1):
        flags[i] = dates[i].isocalendar()[:2] != dates[i + 1].isocalendar()[:2]
    return flags


def realized_vol(closes: np.ndarray, window: int) -> np.ndarray:
    """연환산 흔들림 — i 행까지 최근 window 개 일간 로그수익률의 표본표준편차(ddof=1) × √252.

    수익률이 window 개 모자란 행(i < window)은 NaN.

    Raises:
        ValueError: window 가 2 미만일 때 (표본표준편차를 정의할 수 없다)
    """
    if window < 2:
        raise ValueError(f"흔들림 창은 2 이상이어야 합니다: {window}")
    log_returns = pd.Series(np.log(closes)).diff()
    return (log_returns.rolling(window).std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR)).to_numpy()


def prior_high(closes: np.ndarray, window: int) -> np.ndarray:
    """i 행 직전 window 거래일(i-window ~ i-1)의 최고 종가 — 그날 종가는 넣지 않는다. 모자라면 NaN."""
    return pd.Series(closes).rolling(window).max().shift(1).to_numpy()


def prior_low(closes: np.ndarray, window: int) -> np.ndarray:
    """i 행 직전 window 거래일(i-window ~ i-1)의 최저 종가 — 그날 종가는 넣지 않는다. 모자라면 NaN."""
    return pd.Series(closes).rolling(window).min().shift(1).to_numpy()


def trend_positions(
    closes: np.ndarray,
    entry_window: int,
    exit_window: int,
    allow_short: bool,
    start_index: int,
) -> np.ndarray:
    """추세 방향 — 1 롱 · -1 숏 · 0 없음. start_index 행에서 없음으로 시작해 그 행부터 판단한다(앞 행은 0).

    - 롱인데 종가 < 전날까지 exit_window 최저가 → 없음, 숏인데 종가 > 전날까지 exit_window 최고가 → 없음
    - 없음이면(같은 날 청산한 뒤 포함) 종가 > 전날까지 entry_window 최고가 → 롱, 허용 시 종가 < 전날까지 entry_window 최저가 → 숏

    Raises:
        ValueError: 창이 1 미만이거나, start_index 에서 창이 채워지지 않았을 때
    """
    if entry_window < 1 or exit_window < 1:
        raise ValueError(f"돌파 기간은 1 이상이어야 합니다: 진입 {entry_window} · 청산 {exit_window}")
    if start_index < max(entry_window, exit_window):
        raise ValueError(
            f"시작 행 {start_index} 에서 돌파 기간(진입 {entry_window} · 청산 {exit_window})이 채워지지 않습니다"
        )
    high_entry, low_entry = prior_high(closes, entry_window), prior_low(closes, entry_window)
    high_exit, low_exit = prior_high(closes, exit_window), prior_low(closes, exit_window)
    positions = np.zeros(len(closes), dtype=int)
    position = 0
    for i in range(start_index, len(closes)):
        close = closes[i]
        if position > 0 and close < low_exit[i]:
            position = 0
        elif position < 0 and close > high_exit[i]:
            position = 0
        if position == 0:
            if close > high_entry[i]:
                position = 1
            elif allow_short and close < low_entry[i]:
                position = -1
        positions[i] = position
    return positions


def required_warmup_rows(rule: FuturesRule, variant: FuturesVariant) -> int:
    """첫 판단 행이 이 값 이상이어야 흔들림 · 돌파 기간이 모두 채워진다."""
    if rule is FuturesRule.TREND:
        return max(variant.entry_window, variant.exit_window, FUTURES_VOL_WINDOW)
    return FUTURES_VOL_WINDOW


def _raw_weights(
    positions: np.ndarray, vols: np.ndarray, budget: float, i: int, dates: Sequence[date], asset_ids: Sequence[str]
) -> np.ndarray:
    held = positions[:, i] != 0
    bad = held & ~(np.isfinite(vols[:, i]) & (vols[:, i] > 0))
    if bad.any():
        names = [asset_ids[int(k)] for k in np.flatnonzero(bad)]
        raise ValueError(
            f"{dates[i]} 에 보유할 자산 {names} 의 흔들림이 0 이거나 없습니다 — 시세가 멈춰 있는지 확인하세요"
        )
    raw = np.zeros(len(asset_ids))
    raw[held] = positions[held, i] * budget / vols[held, i]
    return raw


def plan_weights(
    closes: Mapping[str, np.ndarray],
    dates: Sequence[date],
    rule: FuturesRule,
    variant: FuturesVariant,
    start_index: int,
) -> WeightPlan:
    """변형 하나의 판단일별 목표 비중.

    자산마다 target_vol ÷ √자산 수 의 흔들림을 맡긴다 — 비중 = 방향 × 맡긴 흔들림 ÷ 그 자산의 흔들림(FUTURES_VOL_WINDOW 일),
    절대값은 FUTURES_MAX_ASSET_WEIGHT 까지. 방향이 없는 자산은 0 이다.

    Args:
        closes: 자산 id → 교집합 달력의 1배 종가 (모두 같은 길이, dates 와 같은 순서)
        dates: 교집합 달력
        rule: 비중 규칙
        variant: 변형
        start_index: 첫 판단 행 — required_warmup_rows 이상이어야 한다

    Raises:
        ValueError: start_index 가 워밍업보다 이르거나 마지막 행 이후일 때, 보유할 자산의 흔들림이 0 이거나 없을 때
    """
    warmup = required_warmup_rows(rule, variant)
    if start_index < warmup:
        raise ValueError(f"시작 행 {start_index} 가 워밍업 {warmup} 행보다 이릅니다 (변형 {variant.variant_id})")
    if start_index >= len(dates) - 1:
        raise ValueError(f"시작 행 {start_index} 뒤에 거래일이 없습니다 (거래일 {len(dates)}개)")
    asset_ids = list(closes)
    budget = variant.target_vol / math.sqrt(len(asset_ids))
    vols = np.vstack([realized_vol(closes[a], FUTURES_VOL_WINDOW) for a in asset_ids])
    if rule is FuturesRule.TREND:
        positions = np.vstack(
            [
                trend_positions(closes[a], variant.entry_window, variant.exit_window, variant.allow_short, start_index)
                for a in asset_ids
            ]
        )
    else:
        positions = np.zeros((len(asset_ids), len(dates)), dtype=int)
        positions[:, start_index:] = 1
    week_end = week_end_flags(dates)

    weights = np.full((len(dates), len(asset_ids)), np.nan)
    cap_hits = 0
    held_pairs = 0
    for i in range(start_index, len(dates) - 1):
        changed = bool((positions[:, i] != positions[:, i - 1]).any())
        if not (i == start_index or week_end[i] or changed):
            continue
        raw = _raw_weights(positions, vols, budget, i, dates, asset_ids)
        held = positions[:, i] != 0
        held_pairs += int(held.sum())
        cap_hits += int((np.abs(raw[held]) > FUTURES_MAX_ASSET_WEIGHT).sum())
        weights[i] = np.clip(raw, -FUTURES_MAX_ASSET_WEIGHT, FUTURES_MAX_ASSET_WEIGHT)

    last = len(dates) - 1
    last_raw = np.clip(
        _raw_weights(positions, vols, budget, last, dates, asset_ids),
        -FUTURES_MAX_ASSET_WEIGHT,
        FUTURES_MAX_ASSET_WEIGHT,
    )
    last_row_target = {a: float(w) for a, w in zip(asset_ids, last_raw, strict=True)}
    return WeightPlan(weights=weights, cap_hits=cap_hits, held_pairs=held_pairs, last_row_target=last_row_target)
