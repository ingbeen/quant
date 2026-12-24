"""선물 대리 계좌 — 금리 · 시세 맞추기 · 실험 준비 · 계좌 계산 · 지표 · 코어 비교

선물을 같은 자산의 ETF 로 대신한다. 선물 대리 가격은 「ETF 총수익 − 기준금리」로 굴러가고, 증거금(계좌 전체)에는
기준금리 이자가 붙는다. 판단일 사이에는 보유 수량을 고정한다 — 가격이 움직이면 비중도 움직인다. 규칙 전체는
`src/qbt/backtest/CLAUDE.md` 도메인 규칙 9 「선물 대리 계좌」.

금리 파일은 quant-data 의 FRED 월별(`DATE`=YYYY-MM · `VALUE`=비율)이다. 값이 비율 범위(_RATE_MIN ~ _RATE_MAX)를 벗어나면
퍼센트 단위로 들어온 것으로 보고 멈춘다. 월평균은 그달이 끝나야 나오므로, 시세의 달이 금리 마지막 달보다 뒤면 마지막 값을
MAX_RATE_CARRY_MONTHS 달까지 이어 쓴다.
"""

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final

import numpy as np
import pandas as pd

from qbt.backtest.analysis import calculate_drawdown_pct_series, calculate_summary, calculate_yearly_returns
from qbt.backtest.constants import (
    ANNUAL_DAYS,
    COL_EQUITY,
    COL_PNL,
    CORE_BLEND_SATELLITE_WEIGHTS,
    DEFAULT_INITIAL_CAPITAL,
    FUTURES_COST_RATE,
    FUTURES_LOSS_WINDOWS,
    FUTURES_TAX_RATE,
    INTEREST_TAX_RATE,
    KEY_END_DATE,
    KEY_START_DATE,
    SUMMARY_FILENAME,
)
from qbt.backtest.futures_rules import WeightPlan, plan_weights, required_warmup_rows
from qbt.backtest.futures_types import (
    AccountPath,
    FuturesAsset,
    FuturesExperimentConfig,
    FuturesRule,
    FuturesVariant,
    TradeRecord,
)
from qbt.backtest.period_performance import PeriodPerformanceDict, calculate_period_performance
from qbt.common_constants import COL_CLOSE, COL_DATE, COL_OPEN
from qbt.utils.data_loader import load_stock_data

_RATE_COL_MONTH: Final = "DATE"
_RATE_COL_VALUE: Final = "VALUE"
_RATE_MIN: Final = -0.01
_RATE_MAX: Final = 0.25
MAX_RATE_CARRY_MONTHS: Final = 2


@dataclass(frozen=True)
class AlignedPrices:
    """교집합 달력에 맞춘 시세.

    Attributes:
        dates: 모든 자산이 시세를 가진 거래일 (오름차순)
        opens: 자산 id → 그 달력의 1배 시가
        closes: 자산 id → 그 달력의 1배 종가
    """

    dates: list[date]
    opens: dict[str, np.ndarray]
    closes: dict[str, np.ndarray]


@dataclass(frozen=True)
class DailyRates:
    """거래일별 연 기준금리 (비율).

    Attributes:
        annual: dates 와 같은 길이의 연 금리
        carried_months: 금리 파일에 없어 마지막 달 값을 이어 쓴 달 (YYYY-MM)
    """

    annual: np.ndarray
    carried_months: list[str]


@dataclass(frozen=True)
class CoreComparison:
    """위성과 코어(운용 포트폴리오)의 관계 — 겹친 기간에서 잰다.

    Attributes:
        start_date · end_date: 겹친 기간
        monthly_correlation: 월말 수익률의 상관계수
        core_worst_peak · core_worst_trough: 겹친 기간에서 코어가 가장 크게 빠진 구간의 고점일 · 바닥일
        core_worst_pct: 그 구간 코어 등락 (%)
        satellite_in_core_worst_pct: 같은 구간 위성 등락 (%)
        blends_pre_tax: 위성 몫 → (전체 계좌 연 수익 %, 최악 낙폭 %). 코어 · 위성 모두 세전이고, 매달 첫 거래일에 몫을 되돌린다
    """

    start_date: date
    end_date: date
    monthly_correlation: float
    core_worst_peak: date
    core_worst_trough: date
    core_worst_pct: float
    satellite_in_core_worst_pct: float
    blends_pre_tax: dict[float, tuple[float, float]]


@dataclass(frozen=True)
class PreparedExperiment:
    """시세 · 시작일 · 워밍업 · 금리를 확인한 실험 — 이것을 만들 때 데이터 문제가 모두 드러난다.

    Attributes:
        config: 실험 설정
        prices: 교집합 달력의 시세 (끝날까지 자른 것)
        rates: 거래일별 기준금리
        start_index: 시작일의 행
    """

    config: FuturesExperimentConfig
    prices: AlignedPrices
    rates: DailyRates
    start_index: int


@dataclass(frozen=True)
class VariantOutcome:
    """변형 하나를 세전 · 세후로 굴린 결과."""

    variant: FuturesVariant
    plan: WeightPlan
    pre_tax: AccountPath
    after_tax: AccountPath


@dataclass(frozen=True)
class VariantMetrics:
    """변형 하나의 지표 (세전 계좌가 소멸하지 않았을 때).

    Attributes:
        summary · after_tax_summary: calculate_summary 의 연 수익 · 최악 낙폭 등 (세후 계좌가 소멸했으면 None)
        mean_exposure · max_exposure: 노출 합의 평균 · 최대 (시작일 행 제외)
        worst_loss_pct: 거래일 수 → 그 기간 종가 기준 최악 손실 (%)
        yearly_returns: calculate_yearly_returns
        worst_year: yearly_returns 가운데 수익이 가장 낮은 해
        period_performance: calculate_period_performance (세전)
        core: 코어 비교
    """

    summary: dict[str, object]
    after_tax_summary: dict[str, object] | None
    mean_exposure: float
    max_exposure: float
    worst_loss_pct: dict[int, float]
    yearly_returns: list[dict[str, object]]
    worst_year: dict[str, object]
    period_performance: PeriodPerformanceDict
    core: CoreComparison


@dataclass
class _OpenTrade:
    side: int
    entry_date: date
    entry_price: float
    entry_equity: float
    contribution: float


def load_monthly_rates(path: Path) -> pd.Series:
    """월별 연 기준금리(비율)를 읽는다 — 인덱스는 월(pd.Period), 값은 비율.

    Raises:
        FileNotFoundError: 파일이 없을 때
        ValueError: 열이 없거나 행이 없을 때, 값이 비었을 때, 달이 겹치거나 빠졌을 때(이어지지 않음),
            값이 비율 범위 밖일 때 — 메우지 않는다
    """
    if not path.exists():
        raise FileNotFoundError(
            f"금리 파일을 찾을 수 없습니다: {path} — quant-data 에서 내보내기를 하세요 (docs/COMMANDS.md 워크플로우 1)"
        )
    df = pd.read_csv(path)
    missing = {_RATE_COL_MONTH, _RATE_COL_VALUE} - set(df.columns)
    if missing:
        raise ValueError(f"금리 파일 {path} 에 열 {sorted(missing)} 가 없습니다")
    if df.empty:
        raise ValueError(f"금리 파일 {path} 에 행이 없습니다")
    blank = df.loc[df[_RATE_COL_VALUE].isna(), _RATE_COL_MONTH].tolist()
    if blank:
        raise ValueError(f"금리 파일 {path} 에 값이 빈 달이 있습니다: {blank[:5]}")
    months = pd.PeriodIndex(df[_RATE_COL_MONTH], freq="M")
    if months.has_duplicates:
        raise ValueError(
            f"금리 파일 {path} 에 같은 달이 두 번 있습니다: {sorted({str(m) for m in months[months.duplicated()]})}"
        )
    series = pd.Series(df[_RATE_COL_VALUE].to_numpy(dtype=float), index=months).sort_index()
    expected = pd.period_range(series.index[0], series.index[-1], freq="M")
    if len(expected) != len(series):
        gaps = sorted(str(m) for m in set(expected) - set(series.index))
        raise ValueError(f"금리 파일 {path} 에 빠진 달이 있습니다: {gaps[:5]}")
    out_of_range = series[(series < _RATE_MIN) | (series > _RATE_MAX)]
    if not out_of_range.empty:
        raise ValueError(
            f"금리 값이 비율 범위({_RATE_MIN} ~ {_RATE_MAX}) 밖입니다 — 퍼센트 단위인지 확인하세요: "
            f"{ {str(k): float(v) for k, v in out_of_range.head(3).items()} }"
        )
    return series


def daily_rates(dates: Sequence[date], monthly: pd.Series) -> DailyRates:
    """거래일마다 그달의 연 금리. 금리 파일 마지막 달 뒤의 달은 마지막 값을 MAX_RATE_CARRY_MONTHS 달까지 이어 쓴다.

    Raises:
        ValueError: 거래일이 금리 첫 달보다 이르거나, 마지막 금리 달보다 MAX_RATE_CARRY_MONTHS 달 넘게 뒤일 때
    """
    by_month = {str(month): float(value) for month, value in monthly.items()}
    first, last = pd.Period(monthly.index[0], freq="M"), pd.Period(monthly.index[-1], freq="M")
    annual = np.empty(len(dates))
    carried: list[str] = []
    for i, day in enumerate(dates):
        month = pd.Period(day, freq="M")
        if month < first:
            raise ValueError(f"거래일 {day} 이 금리 파일 첫 달 {first} 보다 이릅니다")
        if month > last:
            gap = (month.year - last.year) * 12 + month.month - last.month
            if gap > MAX_RATE_CARRY_MONTHS:
                raise ValueError(
                    f"거래일 {day} 이 금리 파일 마지막 달 {last} 보다 {gap}달 뒤입니다 — quant-data 를 갱신 · 내보내기 하세요"
                )
            if str(month) not in carried:
                carried.append(str(month))
            annual[i] = by_month[str(last)]
        else:
            annual[i] = by_month[str(month)]
    return DailyRates(annual=annual, carried_months=carried)


def align_prices(assets: Sequence[FuturesAsset]) -> AlignedPrices:
    """자산 시세를 읽어 모든 자산이 가진 거래일로 맞춘다.

    Raises:
        ValueError: 자산이 없거나 겹치는 거래일이 2일 미만일 때 (시세 검증 실패는 load_stock_data 가 낸다)
    """
    if not assets:
        raise ValueError("자산이 없습니다")
    frames = {asset.asset_id: load_stock_data(asset.data_path).set_index(COL_DATE) for asset in assets}
    common = sorted(set.intersection(*(set(df.index) for df in frames.values())))
    if len(common) < 2:
        raise ValueError(f"자산 {list(frames)} 의 겹치는 거래일이 {len(common)}일뿐입니다")
    opens = {a: df.loc[common, COL_OPEN].to_numpy(dtype=float) for a, df in frames.items()}
    closes = {a: df.loc[common, COL_CLOSE].to_numpy(dtype=float) for a, df in frames.items()}
    return AlignedPrices(dates=list(common), opens=opens, closes=closes)


def truncate_prices(prices: AlignedPrices, end_date: date) -> AlignedPrices:
    """end_date 까지로 자른다 — 코어 결과와 같은 끝날에서 견주려고.

    Raises:
        ValueError: end_date 가 교집합 달력의 거래일이 아닐 때 — 시세가 그날까지 오지 않았으면 다시 받아야 한다
    """
    if end_date not in prices.dates:
        raise ValueError(
            f"끝날 {end_date} 이 자산 교집합 달력({prices.dates[0]} ~ {prices.dates[-1]})의 거래일이 아닙니다 — "
            "선물 대리 시세가 코어 시세보다 낡았으면 quant-data 에서 다시 내보내세요 (docs/COMMANDS.md)"
        )
    stop = prices.dates.index(end_date) + 1
    return AlignedPrices(
        dates=prices.dates[:stop],
        opens={a: v[:stop] for a, v in prices.opens.items()},
        closes={a: v[:stop] for a, v in prices.closes.items()},
    )


def find_start_index(dates: Sequence[date], start_date: date) -> int:
    """시작일의 행 번호.

    Raises:
        ValueError: 시작일이 교집합 달력의 거래일이 아닐 때 — 조용히 다음 날로 미루면 같은 기간 비교가 깨진다
    """
    try:
        return list(dates).index(start_date)
    except ValueError:
        raise ValueError(
            f"시작일 {start_date} 이 자산 교집합 달력의 거래일이 아닙니다 (달력 {dates[0]} ~ {dates[-1]}) — 설정의 시작일을 고치세요"
        ) from None


def prepare_experiment(config: FuturesExperimentConfig, monthly_rates: pd.Series, end_date: date) -> PreparedExperiment:
    """시세를 읽어 end_date 까지 자르고 시작일 · 모든 변형의 워밍업 · 금리를 확인한다.

    Raises:
        ValueError: 시작일 · 끝날이 교집합 달력의 거래일이 아니거나, 어느 변형의 워밍업이 시작일에 끝나지 않았을 때,
            금리가 그 기간을 덮지 못할 때
    """
    prices = truncate_prices(align_prices(config.assets), end_date)
    start_index = find_start_index(prices.dates, config.start_date)
    for variant in config.variants:
        warmup = required_warmup_rows(config.rule, variant)
        if start_index < warmup:
            raise ValueError(
                f"{config.experiment_name} 의 변형 {variant.variant_id} 은 워밍업 {warmup}행이 필요한데 "
                f"시작일 {config.start_date} 은 교집합 달력의 {start_index}번째 행입니다 — 설정의 시작일을 늦추세요"
            )
    return PreparedExperiment(config, prices, daily_rates(prices.dates, monthly_rates), start_index)


def _proxy_prices(prices: AlignedPrices, rates: DailyRates) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """선물 대리 시가 · 종가와 행 사이 날짜 수. 종가는 1배 종가 수익 − 그 기간 금리만큼 굴러간다."""
    asset_ids = list(prices.closes)
    opens = np.vstack([prices.opens[a] for a in asset_ids]).astype(float)
    closes = np.vstack([prices.closes[a] for a in asset_ids]).astype(float)
    days = np.zeros(len(prices.dates))
    days[1:] = [(b - a).days for a, b in zip(prices.dates[:-1], prices.dates[1:], strict=True)]
    proxy_open = np.empty_like(opens)
    proxy_close = np.empty_like(closes)
    proxy_open[:, 0] = opens[:, 0]
    proxy_close[:, 0] = closes[:, 0]
    for i in range(1, len(prices.dates)):
        carry = rates.annual[i] * days[i] / ANNUAL_DAYS
        proxy_open[:, i] = proxy_close[:, i - 1] * opens[:, i] / closes[:, i - 1]
        proxy_close[:, i] = proxy_close[:, i - 1] * (closes[:, i] / closes[:, i - 1] - carry)
    return proxy_open, proxy_close, days


def _realize(old_units: float, new_units: float, price: float, avg: float) -> tuple[float, float]:
    """보유 수량이 old → new 로 바뀔 때의 실현 손익과 새 평균 단가 (선물 대리 가격 기준)."""
    if old_units == 0:
        return 0.0, price if new_units != 0 else 0.0
    side = math.copysign(1.0, old_units)
    if new_units != 0 and math.copysign(1.0, new_units) == side:
        if abs(new_units) >= abs(old_units):
            added = abs(new_units) - abs(old_units)
            return 0.0, (avg * abs(old_units) + price * added) / abs(new_units)
        return (price - avg) * (abs(old_units) - abs(new_units)) * side, avg
    realized = (price - avg) * abs(old_units) * side
    return realized, price if new_units != 0 else 0.0


def run_account(
    prices: AlignedPrices,
    rates: DailyRates,
    weights: np.ndarray,
    start_index: int,
    initial_capital: float,
    cost_rate: float,
    *,
    taxed: bool,
    record_trades: bool,
) -> AccountPath:
    """선물 대리 계좌를 굴린다.

    거래일 i 하루: ① 시가 — 전날 수량으로 밤사이 손익. 여기서 계좌가 0 이하면 그날 시가로 소멸 ② 시가 — 전날 종가에 정한
    목표 비중이 있으면 그 비중 × 그때 계좌로 수량을 바꾸고 바뀐 노출액 × cost_rate 를 낸다 ③ 종가 — 새 수량으로 낮 손익
    (선물 대리 가격이라 기준금리만큼의 보유 비용이 들어 있다) ④ 전날 종가 계좌에 기준금리 × 날수 ÷ 365.25 만큼의 증거금 이자.
    taxed 면 해마다 마지막 거래일(끝날 포함)에 그해 청산 손익(비용을 뺀) 합이 양수일 때 FUTURES_TAX_RATE, 이자 합이 양수일 때
    INTEREST_TAX_RATE 를 뺀다 — 들고 있는 동안의 평가 손익에는 매기지 않는다. 계좌가 0 이하가 되면 그날로 소멸 — 그 뒤 계좌 0,
    보유 없음. 거래 기록의 비용은 방향을 닫는 몫은 닫히는 거래에, 여는 몫은 새 거래에, 같은 방향의 크기 조정은 그 거래에 붙는다.

    Args:
        prices: 교집합 달력의 시세
        rates: 거래일별 기준금리
        weights: (거래일 수, 자산 수) 목표 비중 — 판단일 행만 값, 나머지 NaN (futures_rules.plan_weights)
        start_index: 시작 행 — 이 행 종가 계좌가 initial_capital 이고 이 행 종가 판단이 첫 판단이다
        initial_capital: 처음 계좌
        cost_rate: 바뀐 노출액당 비용 비율
        taxed: 세금을 매기는가
        record_trades: 방향별 거래를 기록하는가 (추세 규칙)
    """
    asset_ids = list(prices.closes)
    n_assets, n_days = len(asset_ids), len(prices.dates)
    proxy_open, proxy_close, days = _proxy_prices(prices, rates)
    raw_open = np.vstack([prices.opens[a] for a in asset_ids]).astype(float)
    raw_close = np.vstack([prices.closes[a] for a in asset_ids]).astype(float)

    equity = initial_capital
    units = np.zeros(n_assets)
    avg_price = np.zeros(n_assets)
    realized_year = 0.0
    interest_year = 0.0
    wiped: date | None = None
    open_trades: dict[int, _OpenTrade] = {}
    trades: list[TradeRecord] = []
    equity_path = [equity]
    exposure_path = [0.0]
    pending = weights[start_index]

    def close_trade(k: int, exit_date: date | None, exit_price: float) -> None:
        trade = open_trades.pop(k)
        trades.append(
            TradeRecord(
                asset_id=asset_ids[k],
                side=trade.side,
                entry_date=trade.entry_date,
                entry_price=trade.entry_price,
                exit_date=exit_date,
                exit_price=exit_price,
                contribution=trade.contribution,
                entry_equity=trade.entry_equity,
            )
        )

    def wipe(day: date, exit_prices: np.ndarray) -> None:
        nonlocal wiped, equity, units
        wiped = day
        for k in list(open_trades):
            close_trade(k, day, float(exit_prices[k]))
        equity, units = 0.0, np.zeros(n_assets)
        equity_path.append(0.0)
        exposure_path.append(0.0)

    for i in range(start_index + 1, n_days):
        today = prices.dates[i]
        if wiped is not None:
            equity_path.append(0.0)
            exposure_path.append(0.0)
            continue
        interest = equity * rates.annual[i] * days[i] / ANNUAL_DAYS
        overnight = units * (proxy_open[:, i] - proxy_close[:, i - 1])
        equity += float(overnight.sum())
        for k, trade in open_trades.items():
            trade.contribution += float(overnight[k])
        if equity <= 0:
            wipe(today, raw_open[:, i])
            continue

        if not np.isnan(pending).all():
            equity_before_trade = equity
            new_units = pending * equity / proxy_open[:, i]
            for k in range(n_assets):
                old, new = float(units[k]), float(new_units[k])
                if new == old:
                    continue
                price = float(proxy_open[k, i])
                gain, avg_price[k] = _realize(old, new, price, float(avg_price[k]))
                old_side, new_side = int(np.sign(old)), int(np.sign(new))
                direction_changed = old_side != new_side
                close_cost = cost_rate * (abs(old) if direction_changed else abs(new - old)) * price
                open_cost = cost_rate * abs(new) * price if direction_changed else 0.0
                equity -= close_cost + open_cost
                realized_year += gain - close_cost - open_cost
                if not record_trades:
                    continue
                if k in open_trades:
                    open_trades[k].contribution -= close_cost
                if direction_changed and k in open_trades:
                    close_trade(k, today, float(raw_open[k, i]))
                if direction_changed and new_side != 0:
                    open_trades[k] = _OpenTrade(new_side, today, float(raw_open[k, i]), equity_before_trade, -open_cost)
            units = new_units
            pending = np.full(n_assets, np.nan)

        intraday = units * (proxy_close[:, i] - proxy_open[:, i])
        equity += float(intraday.sum()) + interest
        interest_year += interest
        for k, trade in open_trades.items():
            trade.contribution += float(intraday[k])

        year_end = i == n_days - 1 or prices.dates[i + 1].year != today.year
        if taxed and year_end and equity > 0:
            equity -= FUTURES_TAX_RATE * max(0.0, realized_year) + INTEREST_TAX_RATE * max(0.0, interest_year)
        if year_end:
            realized_year, interest_year = 0.0, 0.0

        if equity <= 0:
            wipe(today, raw_close[:, i])
            continue

        equity_path.append(equity)
        exposure_path.append(float(np.abs(units * proxy_close[:, i]).sum() / equity))
        if i < n_days - 1 and not np.isnan(weights[i]).all():
            pending = weights[i]

    for k in list(open_trades):
        close_trade(k, None, float(raw_close[k, -1]))
    final_weights = (
        {a: float(units[k] * proxy_close[k, -1] / equity) for k, a in enumerate(asset_ids)}
        if wiped is None
        else dict.fromkeys(asset_ids, 0.0)
    )
    return AccountPath(
        dates=list(prices.dates[start_index:]),
        equity=np.array(equity_path),
        gross_exposure=np.array(exposure_path),
        wiped_date=wiped,
        trades=trades,
        final_weights=final_weights,
    )


def run_variant(prepared: PreparedExperiment, variant: FuturesVariant) -> VariantOutcome:
    """변형 하나를 세전 · 세후로 굴린다 (처음 계좌 DEFAULT_INITIAL_CAPITAL, 비용 FUTURES_COST_RATE)."""
    config = prepared.config
    plan = plan_weights(prepared.prices.closes, prepared.prices.dates, config.rule, variant, prepared.start_index)

    def run(taxed: bool, record_trades: bool) -> AccountPath:
        return run_account(
            prepared.prices,
            prepared.rates,
            plan.weights,
            prepared.start_index,
            DEFAULT_INITIAL_CAPITAL,
            FUTURES_COST_RATE,
            taxed=taxed,
            record_trades=record_trades,
        )

    return VariantOutcome(variant, plan, run(False, config.rule is FuturesRule.TREND), run(True, False))


def summary_of(path: AccountPath, initial_capital: float) -> dict[str, object]:
    """계좌 경로의 연 수익 · 최악 낙폭 등 (calculate_summary 그대로, 거래 칸은 뺀다 — 선물 대리에는 주식 매매 단위가 없다).

    Raises:
        ValueError: 계좌가 소멸한 경로일 때 — 연 수익을 정의할 수 없다. 소멸일은 path.wiped_date
    """
    if path.wiped_date is not None:
        raise ValueError(f"계좌가 {path.wiped_date} 에 소멸한 경로는 요약하지 않습니다")
    summary = calculate_summary(pd.DataFrame(columns=[COL_PNL]), path.to_frame(COL_EQUITY), initial_capital)
    return {
        key: value
        for key, value in summary.items()
        if key not in ("total_trades", "winning_trades", "losing_trades", "win_rate")
    }


def worst_window_loss_pct(equity: np.ndarray, days: int) -> float:
    """종가 기준 days 거래일 동안 계좌가 가장 크게 빠진 비율 (%) — 증거금을 얼마나 계좌에 둘지 정하는 기준."""
    if len(equity) <= days:
        raise ValueError(f"거래일 {len(equity)}개로는 {days}일 낙폭을 잴 수 없습니다")
    return float(np.min(equity[days:] / equity[:-days] - 1) * 100)


def measure_variant(outcome: VariantOutcome, core_equity: pd.DataFrame) -> VariantMetrics | None:
    """변형 하나의 지표. 세전 계좌가 소멸했으면 None — 연 수익을 정의할 수 없다(소멸일은 outcome.pre_tax.wiped_date)."""
    pre, post = outcome.pre_tax, outcome.after_tax
    if pre.wiped_date is not None:
        return None
    held = pre.gross_exposure[1:]
    yearly = calculate_yearly_returns(pre.to_frame(COL_EQUITY))
    return VariantMetrics(
        summary=summary_of(pre, DEFAULT_INITIAL_CAPITAL),
        after_tax_summary=summary_of(post, DEFAULT_INITIAL_CAPITAL) if post.wiped_date is None else None,
        mean_exposure=float(held.mean()),
        max_exposure=float(held.max()),
        worst_loss_pct={d: worst_window_loss_pct(pre.equity, d) for d in FUTURES_LOSS_WINDOWS},
        yearly_returns=yearly,
        worst_year=min(yearly, key=lambda row: float(str(row["return_pct"]))),
        period_performance=calculate_period_performance(pre.to_frame(COL_EQUITY), signal_df=None),
        core=compare_with_core(pre, core_equity),
    )


def _month_end_values(dates: Sequence[date], values: np.ndarray) -> pd.Series:
    index = pd.DatetimeIndex(pd.to_datetime(list(dates)))
    return pd.Series(values, index=index).groupby(index.to_period("M")).last()


def compare_with_core(path: AccountPath, core_equity: pd.DataFrame) -> CoreComparison:
    """위성 계좌와 코어 계좌(운용 포트폴리오 equity.csv)를 겹친 기간에서 견준다.

    Raises:
        ValueError: 위성이 소멸했거나, 코어 끝날이 위성 끝날과 다를 때 — 다른 기간끼리 조용히 견주지 않는다
    """
    if path.wiped_date is not None:
        raise ValueError(f"계좌가 {path.wiped_date} 에 소멸한 경로는 코어와 견주지 않습니다")
    core = core_equity.copy()
    core[COL_DATE] = pd.to_datetime(core[COL_DATE]).dt.date
    core_series = core.set_index(COL_DATE)[COL_EQUITY].astype(float)
    core_end, satellite_end = core_series.index[-1], path.dates[-1]
    if core_end != satellite_end:
        raise ValueError(
            f"코어 결과의 끝날 {core_end} 가 위성의 끝날 {satellite_end} 와 다릅니다 — 같은 끝날까지 자른 뒤 견줍니다"
        )
    satellite_series = pd.Series(path.equity, index=path.dates)
    common = sorted(set(core_series.index) & set(satellite_series.index))
    if len(common) < 2:
        raise ValueError("코어와 위성의 겹치는 거래일이 2일 미만입니다")
    core_values = core_series.loc[common].to_numpy()
    satellite_values = satellite_series.loc[common].to_numpy()

    core_monthly = _month_end_values(common, core_values).pct_change().dropna()
    satellite_monthly = _month_end_values(common, satellite_values).pct_change().dropna()
    correlation = float(core_monthly.corr(satellite_monthly))

    drawdown = calculate_drawdown_pct_series(pd.Series(core_values))
    trough = int(drawdown.idxmin())
    peak = int(np.argmax(core_values[: trough + 1]))
    blends: dict[float, tuple[float, float]] = {}
    for satellite_weight in CORE_BLEND_SATELLITE_WEIGHTS:
        blended = _monthly_rebalanced_blend(common, core_values, satellite_values, satellite_weight)
        frame = pd.DataFrame({COL_DATE: common, COL_EQUITY: blended})
        summary = calculate_summary(pd.DataFrame(columns=[COL_PNL]), frame, float(blended[0]))
        blends[satellite_weight] = (float(summary["cagr"]), float(summary["mdd"]))
    return CoreComparison(
        start_date=common[0],
        end_date=common[-1],
        monthly_correlation=correlation,
        core_worst_peak=common[peak],
        core_worst_trough=common[trough],
        core_worst_pct=float(drawdown.iloc[trough]),
        satellite_in_core_worst_pct=float((satellite_values[trough] / satellite_values[peak] - 1) * 100),
        blends_pre_tax=blends,
    )


def _monthly_rebalanced_blend(
    dates: Sequence[date], core: np.ndarray, satellite: np.ndarray, satellite_weight: float
) -> np.ndarray:
    """코어 (1 - w) · 위성 w 로 시작해 달 안에서는 각자 굴러가고, 새 달 첫 거래일 시작 전에 w 로 되돌린 계좌."""
    total = np.empty(len(dates))
    total[0] = 1.0
    core_part, satellite_part = 1.0 - satellite_weight, satellite_weight
    for i in range(1, len(dates)):
        if (dates[i].year, dates[i].month) != (dates[i - 1].year, dates[i - 1].month):
            core_part, satellite_part = total[i - 1] * (1.0 - satellite_weight), total[i - 1] * satellite_weight
        core_part *= core[i] / core[i - 1]
        satellite_part *= satellite[i] / satellite[i - 1]
        total[i] = core_part + satellite_part
    return total


def core_equity_frame(path: Path) -> pd.DataFrame:
    """코어 포트폴리오 equity.csv 의 날짜 · 계좌 열 (날짜는 date).

    Raises:
        FileNotFoundError: 파일이 없을 때 — 포트폴리오 러너를 먼저 돌린다
    """
    if not path.exists():
        raise FileNotFoundError(f"코어 결과 {path} 가 없습니다 — 포트폴리오 러너를 먼저 돌리세요 (docs/COMMANDS.md)")
    frame = pd.read_csv(path, usecols=[COL_DATE, COL_EQUITY])
    frame[COL_DATE] = pd.to_datetime(frame[COL_DATE]).dt.date
    return frame


def require_current_core(core_equity: pd.DataFrame, current_end: date) -> date:
    """코어 결과의 끝날이 지금 시세로 코어가 돌았을 때의 끝날과 같은지 보고 그 끝날을 돌려준다.

    Raises:
        ValueError: 다를 때 — 코어 결과가 지금 시세보다 낡았다(시세를 다시 받고 포트폴리오 러너를 돌리지 않았다)
    """
    core_end = core_equity[COL_DATE].iloc[-1]
    if core_end != current_end:
        raise ValueError(
            f"코어 결과의 끝날 {core_end} 가 지금 시세로 코어가 끝나는 날 {current_end} 와 다릅니다 — "
            "포트폴리오 러너를 먼저 다시 돌리세요 (docs/COMMANDS.md 「시세를 다시 받은 뒤 다시 돌리는 순서」)"
        )
    return core_end


def check_saved_periods(others: Sequence[FuturesExperimentConfig], start: date, end: date) -> None:
    """이번에 돌리지 않는 실험의 저장 결과가 이번 기간(시작일 · 끝날)과 같은지 본다 — 저장 결과가 없으면 건너뛴다.

    Raises:
        ValueError: 기간이 다른 저장 결과가 있을 때 — 일부만 돌려 결과 폴더에 기간이 다른 결과가 섞이지 않게
    """
    mismatched = []
    for config in others:
        path = config.result_dir / SUMMARY_FILENAME
        if not path.exists():
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        period = (saved.get(KEY_START_DATE), saved.get(KEY_END_DATE))
        if period != (str(start), str(end)):
            mismatched.append(f"{config.experiment_name} {period[0]} ~ {period[1]}")
    if mismatched:
        raise ValueError(
            f"이번 기간 {start} ~ {end} 와 다른 저장 결과가 있습니다: {mismatched} — --experiment 없이 전체를 돌리세요"
        )


def trades_table(paths: Mapping[str, AccountPath]) -> pd.DataFrame:
    """변형 id → 계좌 경로의 거래 기록을 한 표로 (변형 · 자산 · 진입일 순). 열 이름은 내부 키다."""
    rows = []
    for variant_id, path in paths.items():
        for trade in path.trades:
            rows.append(
                {
                    "variant": variant_id,
                    "asset": trade.asset_id,
                    "side": trade.side,
                    "entry_date": trade.entry_date,
                    "entry_price": trade.entry_price,
                    "exit_date": trade.exit_date,
                    "exit_price": trade.exit_price,
                    "price_change_pct": (trade.exit_price / trade.entry_price - 1) * 100 * trade.side,
                    "contribution": trade.contribution,
                    "contribution_pct": trade.contribution / trade.entry_equity * 100,
                }
            )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(["variant", "asset", "entry_date"]).reset_index(drop=True)
