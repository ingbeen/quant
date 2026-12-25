"""무기한 선물 계좌 — 펀딩비 · 강제청산 · 이동평균 방향 · 네 몫 묶음 · 지표

거래마다 수량을 고정하고, 날마다 펀딩비를 주고받고, 그날 고가 · 저가로 강제청산을 판정한다. 규칙과 가정 전체는
`src/qbt/backtest/CLAUDE.md` 도메인 규칙 10 「무기한 선물 계좌」.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final

import numpy as np
import pandas as pd

from qbt.backtest.analysis import add_moving_averages, calculate_summary, calculate_yearly_returns
from qbt.backtest.constants import (
    ANNUAL_DAYS,
    COL_EQUITY,
    COL_PNL,
    DEFAULT_INITIAL_CAPITAL,
    EPSILON,
    PERPETUAL_ACTUAL_FUNDING_START,
    PERPETUAL_ASSUMED_FUNDING_RATE,
    PERPETUAL_COST_RATE,
    PERPETUAL_LONG_ONLY,
    PERPETUAL_LONG_SHORT,
    PERPETUAL_MAINTENANCE_RATE,
    PERPETUAL_SHORT_ONLY,
    PERPETUAL_SPLIT_DATE,
    PERPETUAL_SPOT_HOLD,
    ma_col_name,
)
from qbt.backtest.engines.futures_engine import CoreComparison, compare_with_core, daily_rates, trades_table
from qbt.backtest.futures_types import AccountPath, TradeRecord
from qbt.backtest.perpetual_configs import PerpetualExperimentConfig
from qbt.common_constants import COL_CLOSE, COL_DATE, COL_HIGH, COL_LOW, COL_OPEN
from qbt.utils.data_loader import load_stock_data

ASSET_ID: Final = "btc"

_FUNDING_COL_VALUE: Final = "Value"
_FUNDING_ABS_MAX: Final = 0.02
_ASSUMED_FUNDING_DAYS: Final = 365
_BISECTION_STEPS: Final = 60
_BEST_TRADES_REMOVED: Final = 3


@dataclass(frozen=True)
class PerpetualBars:
    """빠진 날이 없는 일봉."""

    dates: list[date]
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray


@dataclass(frozen=True)
class DailyFunding:
    """날마다 포지션 금액에 곱할 펀딩비 (비율). 양수면 롱이 내고 숏이 받는다."""

    long_pays: np.ndarray
    short_receives: np.ndarray


@dataclass(frozen=True)
class PreparedPerpetual:
    """시세 · 펀딩비 · 시작일 · 이동평균 준비 기간 · 금리를 확인한 실험 — 데이터 문제가 이것을 만들 때 모두 드러난다.

    Attributes:
        sides: 이동평균 기간 → 날마다 종가로 정한 방향 (1 롱 · -1 숏 · 0 없음)
        averages: 이동평균 기간 → 날마다 평균값
        cash_rates: 날마다 연 기준금리 — 낙폭을 맞출 때 섞는 현금에만 쓴다
        rate_carried_months: 금리 파일에 없어 마지막 달 값을 이어 쓴 달
    """

    config: PerpetualExperimentConfig
    bars: PerpetualBars
    funding: DailyFunding
    sides: dict[int, np.ndarray]
    averages: dict[int, np.ndarray]
    cash_rates: np.ndarray
    rate_carried_months: list[str]
    start_index: int


@dataclass(frozen=True)
class PerpetualOutcome:
    """실험 하나의 계좌 전부.

    Attributes:
        dates: 시작일부터 끝날까지
        equities: 계좌 id → 날마다 계좌 (현물 보유 · 롱만 · 숏만 · 롱숏 · 롱숏 이동평균별)
        long_short_shares: 롱숏의 이동평균별 몫 — 거래 기록의 출처
    """

    dates: list[date]
    equities: dict[str, np.ndarray]
    long_short_shares: dict[str, AccountPath]


@dataclass(frozen=True)
class SegmentMetrics:
    cagr: float
    mdd: float


@dataclass(frozen=True)
class AccountMetrics:
    """계좌 하나의 지표 (단위 %, 세전).

    Attributes:
        full: 전체 기간
        through_split: 시작일 ~ PERPETUAL_SPLIT_DATE
        after_split_return_pct · after_split_mdd: PERPETUAL_SPLIT_DATE 종가 대비 그다음 해 안의 수익(연으로 바꾸지 않음)과 최악 낙폭
        mean_year_pct · mean_year_without_best_pct: 해마다 수익의 평균, 가장 좋은 해를 0% 로 바꾼 평균
        core: 코어 끝날까지 자른 계좌와 코어의 비교
    """

    full: SegmentMetrics
    through_split: SegmentMetrics
    after_split_return_pct: float
    after_split_mdd: float
    yearly_returns: list[dict[str, object]]
    mean_year_pct: float
    mean_year_without_best_pct: float
    core: CoreComparison


@dataclass(frozen=True)
class DrawdownMatch:
    """두 계좌의 최악 낙폭을 맞춘 값 — 낙폭이 깊은 쪽에만 현금이 섞인다."""

    drawdown_pct: float
    first_cagr: float
    second_cagr: float
    cash_in_first: float
    cash_in_second: float


@dataclass
class _Position:
    side: int
    units: float
    entry_date: date
    entry_price: float
    entry_equity: float
    contribution: float


def long_short_id(window: int) -> str:
    """이동평균 하나로 돌린 롱숏 계좌의 id. 예: long_short_id(20) -> 'long_short_20'"""
    return f"{PERPETUAL_LONG_SHORT}_{window}"


def load_daily_funding(path: Path) -> pd.Series:
    """하루 펀딩비 합계를 읽는다 — 인덱스는 날짜, 값은 비율.

    Raises:
        FileNotFoundError: 파일이 없을 때
        ValueError: 열이 다르거나 행이 없을 때, 값이 비었을 때, 날이 겹치거나 빠졌을 때, 절대값이 _FUNDING_ABS_MAX 를
            넘을 때(% 단위로 들어온 것으로 본다) — 메우지 않는다
    """
    if not path.exists():
        raise FileNotFoundError(
            f"펀딩비 파일을 찾을 수 없습니다: {path} — quant-data 에서 내보내기를 하세요 (docs/COMMANDS.md 워크플로우 1)"
        )
    frame = pd.read_csv(path)
    expected_columns = [COL_DATE, _FUNDING_COL_VALUE]
    if list(frame.columns) != expected_columns:
        raise ValueError(f"펀딩비 파일 {path} 의 열이 {expected_columns} 가 아닙니다: {list(frame.columns)}")
    if frame.empty:
        raise ValueError(f"펀딩비 파일 {path} 에 행이 없습니다")
    blank = frame.loc[frame[_FUNDING_COL_VALUE].isna(), COL_DATE].tolist()
    if blank:
        raise ValueError(f"펀딩비 파일 {path} 에 값이 빈 날이 있습니다: {blank[:5]}")
    days = pd.to_datetime(frame[COL_DATE]).dt.date
    if days.duplicated().any():
        raise ValueError(f"펀딩비 파일 {path} 에 같은 날이 두 번 있습니다: {days[days.duplicated()].tolist()[:5]}")
    series = pd.Series(frame[_FUNDING_COL_VALUE].to_numpy(dtype=float), index=days.tolist()).sort_index()
    _require_consecutive_days(list(series.index), f"펀딩비 파일 {path}")
    too_large = series[series.abs() > _FUNDING_ABS_MAX]
    if not too_large.empty:
        raise ValueError(
            f"펀딩비 절대값이 하루 {_FUNDING_ABS_MAX} 를 넘습니다 — 퍼센트 단위인지 확인하세요: "
            f"{ {str(day): float(value) for day, value in too_large.head(3).items()} }"
        )
    return series


def _require_consecutive_days(days: Sequence[date], label: str) -> None:
    gaps = [f"{a} ~ {b}" for a, b in zip(days[:-1], days[1:], strict=True) if (b - a).days != 1]
    if gaps:
        raise ValueError(f"{label} 에 빠진 날이 있습니다: {gaps[:5]}")


def daily_funding(dates: Sequence[date], actual: pd.Series) -> DailyFunding:
    """날마다 낼 · 받을 펀딩비. PERPETUAL_ACTUAL_FUNDING_START 앞은 롱이 연 PERPETUAL_ASSUMED_FUNDING_RATE 를 내고 숏은 받지 않는다.

    Raises:
        ValueError: PERPETUAL_ACTUAL_FUNDING_START 부터 끝날까지 가운데 기록이 없는 날이 있을 때
    """
    by_day = {day: float(value) for day, value in actual.items()}
    missing = [day for day in dates if day >= PERPETUAL_ACTUAL_FUNDING_START and day not in by_day]
    if missing:
        raise ValueError(
            f"펀딩비 기록이 없는 날이 {len(missing)}일 있습니다 ({missing[0]} ~ {missing[-1]}) — "
            "펀딩비는 한 번만 받는 고정 자료라 시세를 새로 받아도 늘지 않습니다 "
            "(docs/COMMANDS.md 「시세를 다시 받은 뒤 다시 돌리는 순서」)"
        )
    assumed = PERPETUAL_ASSUMED_FUNDING_RATE / _ASSUMED_FUNDING_DAYS
    return DailyFunding(
        long_pays=np.array([by_day[d] if d >= PERPETUAL_ACTUAL_FUNDING_START else assumed for d in dates]),
        short_receives=np.array([by_day[d] if d >= PERPETUAL_ACTUAL_FUNDING_START else 0.0 for d in dates]),
    )


def moving_average(closes: np.ndarray, window: int) -> np.ndarray:
    """날마다 종가의 단순이동평균 — 앞 window - 1 행은 NaN."""
    frame = add_moving_averages(pd.DataFrame({COL_CLOSE: closes}), [window])
    return frame[ma_col_name(window)].to_numpy(dtype=float)


def ma_sides(closes: np.ndarray, average: np.ndarray) -> np.ndarray:
    """날마다 종가로 정한 방향 — 평균보다 위면 1, 아래면 -1, 같거나 평균이 아직 없으면 0. 체결은 다음 날 시가다."""
    return np.where(np.isnan(average), 0, np.sign(closes - average)).astype(int)


def prepare_perpetual_experiment(config: PerpetualExperimentConfig, monthly_rates: pd.Series) -> PreparedPerpetual:
    """시세 · 펀딩비를 읽고 시작일 · 이동평균 준비 기간 · 금리를 확인한다. 아무것도 쓰지 않는다.

    Raises:
        ValueError: 시세에 빠진 날이 있을 때, 펀딩비가 시세 끝날까지 없을 때, 시작일이 시세에 없을 때, 이동평균이
            시작일에 아직 없을 때, 금리가 그 기간을 덮지 못할 때
    """
    prices = load_stock_data(config.price_path)
    dates: list[date] = prices[COL_DATE].tolist()
    _require_consecutive_days(dates, f"시세 {config.price_path}")
    if config.start_date not in dates[:-1]:
        raise ValueError(
            f"{config.experiment_name} 의 시작일 {config.start_date} 이 시세({dates[0]} ~ {dates[-1]}) 안에 없거나 마지막 날입니다"
        )
    start_index = dates.index(config.start_date)
    longest = max(config.ma_windows)
    if start_index < longest - 1:
        raise ValueError(
            f"{config.experiment_name} 의 이동평균 {longest}일이 시작일 {config.start_date} 에 아직 없습니다 — 시작일을 늦추세요"
        )
    closes = prices[COL_CLOSE].to_numpy(dtype=float)
    averages = {window: moving_average(closes, window) for window in config.ma_windows}
    rates = daily_rates(dates, monthly_rates)
    return PreparedPerpetual(
        config=config,
        bars=PerpetualBars(
            dates=dates,
            opens=prices[COL_OPEN].to_numpy(dtype=float),
            highs=prices[COL_HIGH].to_numpy(dtype=float),
            lows=prices[COL_LOW].to_numpy(dtype=float),
            closes=closes,
        ),
        funding=daily_funding(dates, load_daily_funding(config.funding_path)),
        sides={window: ma_sides(closes, average) for window, average in averages.items()},
        averages=averages,
        cash_rates=rates.annual,
        rate_carried_months=rates.carried_months,
        start_index=start_index,
    )


def run_perpetual_account(
    bars: PerpetualBars,
    sides: np.ndarray,
    funding: DailyFunding,
    start_index: int,
    *,
    initial_capital: float,
    cost_rate: float,
    maintenance_rate: float,
) -> AccountPath:
    """1배 무기한 선물 계좌를 굴린다.

    하루: ① 시가 — 전날 종가에 정한 방향이 지금과 다르면 닫고(비용) 새로 연다(비용). 수량은 여는 순간의 계좌 ÷ 시가이고
    닫을 때까지 그대로다 ② 장중 — 롱은 저가, 숏은 고가에서 계좌가 포지션 금액 × maintenance_rate 이하면 그날 소멸한다 —
    그 뒤 계좌 0, 보유 없음 ③ 종가 평가 ④ 종가 포지션 금액에 그날 펀딩비를 주고받는다. 노출(gross_exposure)과
    끝날 비중(final_weights)은 재지 않는다(NaN · 빈 사전).

    Args:
        sides: 날마다 종가로 정한 방향 (1 · -1 · 0)
        start_index: 시작 행 — 이 행의 계좌가 initial_capital 이고 이 행의 방향이 첫 판단이다
    """
    equity = initial_capital
    mark = float(bars.closes[start_index])
    position: _Position | None = None
    wiped: date | None = None
    trades: list[TradeRecord] = []
    equity_path = [equity]

    def record(closed: _Position, exit_date: date | None, exit_price: float) -> None:
        trades.append(
            TradeRecord(
                asset_id=ASSET_ID,
                side=closed.side,
                entry_date=closed.entry_date,
                entry_price=closed.entry_price,
                exit_date=exit_date,
                exit_price=exit_price,
                contribution=closed.contribution,
                entry_equity=closed.entry_equity,
            )
        )

    def move_to(price: float) -> None:
        nonlocal equity, mark
        if position is not None:
            gain = position.side * position.units * (price - mark)
            equity += gain
            position.contribution += gain
        mark = price

    for i in range(start_index + 1, len(bars.dates)):
        if wiped is not None:
            equity_path.append(0.0)
            continue
        today, open_price, close_price = bars.dates[i], float(bars.opens[i]), float(bars.closes[i])
        move_to(open_price)
        wanted = int(sides[i - 1])
        if wanted != (position.side if position is not None else 0):
            if position is not None:
                cost = position.units * open_price * cost_rate
                equity -= cost
                position.contribution -= cost
                record(position, today, open_price)
                position = None
            if wanted != 0:
                entry_equity, units = equity, equity / open_price
                cost = units * open_price * cost_rate
                equity -= cost
                position = _Position(wanted, units, today, open_price, entry_equity, -cost)

        if position is not None:
            worst = float(bars.lows[i] if position.side > 0 else bars.highs[i])
            account_at_worst = equity + position.side * position.units * (worst - mark)
            if account_at_worst <= maintenance_rate * position.units * worst:
                position.contribution = -position.entry_equity
                record(position, today, worst)
                position, wiped, equity = None, today, 0.0
                equity_path.append(0.0)
                continue

        move_to(close_price)
        if position is not None:
            notional = position.units * close_price
            received = (
                -notional * float(funding.long_pays[i])
                if position.side > 0
                else notional * float(funding.short_receives[i])
            )
            equity += received
            position.contribution += received
        equity_path.append(equity)

    if position is not None:
        record(position, None, mark)
    return AccountPath(
        dates=list(bars.dates[start_index:]),
        equity=np.array(equity_path),
        gross_exposure=np.full(len(equity_path), np.nan),
        wiped_date=wiped,
        trades=trades,
    )


def blend_monthly(
    dates: Sequence[date], equities: Sequence[np.ndarray], weights: Sequence[float], initial_capital: float
) -> np.ndarray:
    """여러 계좌를 weights 로 나눠 시작해 달 안에서는 각자 굴러가고, 새 달 첫날 앞에서 weights 로 되돌린 계좌.

    Raises:
        ValueError: 비율의 합이 1 이 아닐 때, 소멸한 계좌가 있을 때 — 되돌리면 잃은 몫을 다른 몫의 돈으로 되살린다
    """
    if abs(sum(weights) - 1.0) > EPSILON:
        raise ValueError(f"섞는 비율의 합이 1 이 아닙니다: {list(weights)}")
    stacked = np.vstack(equities).astype(float)
    if (stacked <= 0).any():
        raise ValueError("소멸한 계좌가 있어 섞지 않습니다 — 달마다 비율을 되돌리면 잃은 몫이 되살아납니다")
    share = np.asarray(weights, dtype=float)
    month = np.array([day.year * 12 + day.month for day in dates])
    month_starts = [i for i in range(1, len(dates)) if i == 1 or month[i] != month[i - 1]]
    total = np.empty(len(dates))
    total[0] = initial_capital
    for first, stop in zip(month_starts, [*month_starts[1:], len(dates)], strict=True):
        growth = stacked[:, first:stop] / stacked[:, first - 1 : first]
        total[first:stop] = total[first - 1] * (share @ growth)
    return total


def _segment(dates: Sequence[date], equity: np.ndarray) -> SegmentMetrics:
    frame = pd.DataFrame({COL_DATE: list(dates), COL_EQUITY: equity})
    summary = calculate_summary(pd.DataFrame(columns=[COL_PNL]), frame, float(equity[0]))
    return SegmentMetrics(cagr=float(summary["cagr"]), mdd=float(summary["mdd"]))


def match_drawdown(
    dates: Sequence[date], first: np.ndarray, second: np.ndarray, cash_rates: np.ndarray
) -> DrawdownMatch:
    """최악 낙폭이 깊은 쪽에 현금을 섞어 얕은 쪽에 맞춘 뒤의 연 수익. 현금은 기준금리를 받고 비율은 달마다 되돌린다."""
    first_metrics, second_metrics = _segment(dates, first), _segment(dates, second)
    first_is_deeper = first_metrics.mdd < second_metrics.mdd
    deep, target = (first, second_metrics.mdd) if first_is_deeper else (second, first_metrics.mdd)
    days = np.array([0, *((b - a).days for a, b in zip(dates[:-1], dates[1:], strict=True))])
    cash = np.cumprod(1.0 + cash_rates * days / ANNUAL_DAYS)

    def mixed(cash_ratio: float) -> SegmentMetrics:
        return _segment(dates, blend_monthly(dates, [deep, cash], [1.0 - cash_ratio, cash_ratio], 1.0))

    if abs(first_metrics.mdd - second_metrics.mdd) <= EPSILON:
        return DrawdownMatch(target, first_metrics.cagr, second_metrics.cagr, 0.0, 0.0)
    low, high = 0.0, 1.0
    for _ in range(_BISECTION_STEPS):
        middle = (low + high) / 2
        if mixed(middle).mdd < target:
            low = middle
        else:
            high = middle
    matched = mixed(high)
    if first_is_deeper:
        return DrawdownMatch(target, matched.cagr, second_metrics.cagr, high, 0.0)
    return DrawdownMatch(target, first_metrics.cagr, matched.cagr, 0.0, high)


def run_perpetual_experiment(prepared: PreparedPerpetual) -> PerpetualOutcome:
    """현물 보유와 롱만 · 숏만 · 롱숏(이동평균마다 같은 몫), 이동평균 하나씩의 롱숏을 같은 기간으로 굴린다.

    현물 보유는 펀딩비 · 강제청산 없이 처음 살 때만 비용을 낸다.

    Raises:
        ValueError: 소멸한 몫이 있을 때 (blend_monthly)
    """
    bars, start = prepared.bars, prepared.start_index

    def run(sides: np.ndarray) -> AccountPath:
        return run_perpetual_account(
            bars,
            sides,
            prepared.funding,
            start,
            initial_capital=DEFAULT_INITIAL_CAPITAL,
            cost_rate=PERPETUAL_COST_RATE,
            maintenance_rate=PERPETUAL_MAINTENANCE_RATE,
        )

    no_funding = np.zeros(len(bars.dates))
    spot = run_perpetual_account(
        bars,
        np.ones(len(bars.dates), dtype=int),
        DailyFunding(long_pays=no_funding, short_receives=no_funding),
        start,
        initial_capital=DEFAULT_INITIAL_CAPITAL,
        cost_rate=PERPETUAL_COST_RATE,
        maintenance_rate=0.0,
    )
    dates = spot.dates
    shares = {long_short_id(window): run(sides) for window, sides in prepared.sides.items()}

    def blended(paths: Sequence[AccountPath]) -> np.ndarray:
        weights = [1.0 / len(paths)] * len(paths)
        return blend_monthly(dates, [path.equity for path in paths], weights, DEFAULT_INITIAL_CAPITAL)

    return PerpetualOutcome(
        dates=dates,
        equities={
            PERPETUAL_SPOT_HOLD: spot.equity,
            PERPETUAL_LONG_ONLY: blended([run(np.maximum(sides, 0)) for sides in prepared.sides.values()]),
            PERPETUAL_SHORT_ONLY: blended([run(np.minimum(sides, 0)) for sides in prepared.sides.values()]),
            PERPETUAL_LONG_SHORT: blended(list(shares.values())),
            **{share_id: path.equity for share_id, path in shares.items()},
        },
        long_short_shares=shares,
    )


def _year_returns_pct(dates: Sequence[date], equity: np.ndarray) -> list[float]:
    """반올림하지 않은 해마다 수익 (%) — 첫 해는 첫 행 대비, 그 뒤는 앞 해 끝 대비 (`calculate_yearly_returns` 와 같은 해)."""
    last = len(dates) - 1
    ends = [i for i in range(1, len(dates)) if i == last or dates[i + 1].year != dates[i].year]
    return [float(equity[end] / equity[start] - 1) * 100 for start, end in zip([0, *ends[:-1]], ends, strict=True)]


def measure_account(dates: Sequence[date], equity: np.ndarray, core_equity: pd.DataFrame) -> AccountMetrics:
    """계좌 하나의 지표. 구간 값은 그 구간 앞날 종가의 계좌를 처음 자본으로 잰다.

    Raises:
        ValueError: PERPETUAL_SPLIT_DATE 나 코어 끝날이 계좌 기간에 없을 때
    """
    days = list(dates)
    core_end: date = core_equity[COL_DATE].iloc[-1]
    for label, day in (("구간을 가르는 날", PERPETUAL_SPLIT_DATE), ("코어 결과의 끝날", core_end)):
        if day not in days:
            raise ValueError(
                f"{label} {day} 이 계좌 기간({days[0]} ~ {days[-1]})에 없습니다 (docs/COMMANDS.md 「시세를 다시 받은 뒤 다시 돌리는 순서」)"
            )
    split, core_stop = days.index(PERPETUAL_SPLIT_DATE), days.index(core_end) + 1
    next_year_stop = sum(day.year <= PERPETUAL_SPLIT_DATE.year + 1 for day in days)
    after = equity[split:next_year_stop]
    returns = _year_returns_pct(days, equity)
    return AccountMetrics(
        full=_segment(days, equity),
        through_split=_segment(days[: split + 1], equity[: split + 1]),
        after_split_return_pct=float(after[-1] / after[0] - 1) * 100,
        after_split_mdd=float((after / np.maximum.accumulate(after) - 1).min()) * 100,
        yearly_returns=calculate_yearly_returns(pd.DataFrame({COL_DATE: days, COL_EQUITY: equity})),
        mean_year_pct=sum(returns) / len(returns),
        mean_year_without_best_pct=(sum(returns) - max(returns)) / len(returns),
        core=compare_with_core(
            AccountPath(
                dates=days[:core_stop],
                equity=equity[:core_stop],
                gross_exposure=np.full(core_stop, np.nan),
                wiped_date=None,
            ),
            core_equity,
        ),
    )


def core_alone(dates: Sequence[date], core_equity: pd.DataFrame) -> SegmentMetrics:
    """계좌 기간과 겹치는 날의 코어 단독 연 수익 · 최악 낙폭 — 섞은 값과 견줄 기준."""
    common = core_equity[core_equity[COL_DATE].isin(set(dates))]
    return _segment(common[COL_DATE].tolist(), common[COL_EQUITY].to_numpy(dtype=float))


def long_short_trades(outcome: PerpetualOutcome) -> pd.DataFrame:
    """롱숏 네 몫의 거래를 한 표로 — `trades_table` 의 열 그대로, 이동평균 기간 · 진입일 순."""
    return pd.concat(
        [trades_table({share_id: path}) for share_id, path in outcome.long_short_shares.items()], ignore_index=True
    )


def trade_stats(trades: pd.DataFrame) -> pd.DataFrame:
    """이동평균 × 방향별로 끝난 거래의 진입가 대비 손익(%) 요약 — 건수 · 이긴 비율 · 중앙값 · 평균 · 가장 좋은 3건을 뺀 합.

    끝날까지 들고 있는 거래는 그날 종가로 평가한 값이라 요약에 넣지 않고 건수(open_count)만 센다. 끝난 거래가 없으면 요약은 NaN 이다.
    """
    rows = []
    for variant, share in trades.groupby("variant", sort=False):
        for side in (1, -1):
            group = share[share["side"] == side]
            if group.empty:
                continue
            ended = group["exit_date"].notna()
            profit = group.loc[ended, "price_change_pct"].sort_values(ascending=False)
            rows.append(
                {
                    "variant": variant,
                    "side": side,
                    "count": len(profit),
                    "open_count": int((~ended).sum()),
                    "win_rate_pct": float((profit > 0).mean()) * 100,
                    "median_pct": float(profit.median()),
                    "mean_pct": float(profit.mean()),
                    "sum_without_best3_pct": float(profit.iloc[_BEST_TRADES_REMOVED:].sum()),
                }
            )
    return pd.DataFrame(rows)
