"""무기한 선물 백테스트 실행 스크립트 — 비트코인 이동평균 롱숏과 비교 계좌

등록 실험(src/qbt/backtest/perpetual_configs.py)을 모두 굴려 계좌 8개의 지표 · 거래 · 신호를 저장한다. 수치는 모두 세전이다.
쓰기 전에 모든 실험의 시세 · 펀딩비 · 시작일 · 금리와, 코어 결과의 끝날이 지금 시세로 코어가 끝나는 날과 같은가를 확인하고,
모든 실험의 계산을 마친다.

실행 명령어:
    uv run python scripts/backtest/run_perpetual_backtest.py
"""

import json
import sys
from dataclasses import dataclass
from typing import Any, Final

import pandas as pd

from qbt.backtest.constants import (
    CORE_BLEND_SATELLITE_WEIGHTS,
    DEFAULT_INITIAL_CAPITAL,
    EQUITY_FILENAME,
    KEY_END_DATE,
    KEY_START_DATE,
    PERPETUAL_ACTUAL_FUNDING_START,
    PERPETUAL_ASSUMED_FUNDING_RATE,
    PERPETUAL_COST_RATE,
    PERPETUAL_LONG_ONLY,
    PERPETUAL_LONG_SHORT,
    PERPETUAL_MAINTENANCE_RATE,
    PERPETUAL_SHORT_ONLY,
    PERPETUAL_SPLIT_DATE,
    PERPETUAL_SPOT_HOLD,
    SUMMARY_FILENAME,
    TRADES_FILENAME,
)
from qbt.backtest.engines.futures_engine import core_equity_frame, load_monthly_rates, require_current_core
from qbt.backtest.engines.perpetual_engine import (
    AccountMetrics,
    DrawdownMatch,
    PerpetualOutcome,
    PreparedPerpetual,
    SegmentMetrics,
    core_alone,
    long_short_id,
    long_short_trades,
    match_drawdown,
    measure_account,
    prepare_perpetual_experiment,
    run_perpetual_experiment,
    trade_stats,
)
from qbt.backtest.engines.portfolio_engine import compute_portfolio_trading_dates
from qbt.backtest.perpetual_configs import PERPETUAL_CONFIGS
from qbt.backtest.portfolio_configs import get_portfolio_config
from qbt.common_constants import (
    COL_DATE,
    FED_FUNDS_RATE_DATA_PATH,
    ROUND_CAPITAL,
    ROUND_PERCENT,
    ROUND_PRICE,
    ROUND_RATIO,
)
from qbt.utils import get_logger
from qbt.utils.cli_helpers import cli_exception_handler
from qbt.utils.formatting import Align, TableLogger

logger = get_logger(__name__)

CORE_EXPERIMENT_NAME: Final = "portfolio_q2_2xs_h20"
SUMMARY_CSV_FILENAME: Final = "summary.csv"
YEARLY_FILENAME: Final = "yearly.csv"
TRADE_STATS_FILENAME: Final = "trade_stats.csv"
SIGNALS_FILENAME: Final = "signals.csv"

_SIDE_DISPLAY: Final = {1: "롱", -1: "숏", 0: "없음"}
_TRADES_DISPLAY: Final = {
    "variant": "계좌",
    "side": "방향",
    "entry_date": "진입일",
    "entry_price": "진입가",
    "exit_date": "청산일",
    "exit_price": "청산가",
    "price_change_pct": "진입가 대비 손익 %",
    "contribution": "계좌 기여",
    "contribution_pct": "계좌 기여 %",
}
_TRADE_STATS_DISPLAY: Final = {
    "variant": "계좌",
    "side": "방향",
    "count": "끝난 거래 수",
    "open_count": "보유 중",
    "win_rate_pct": "이긴 비율 %",
    "median_pct": "중앙값 %",
    "mean_pct": "평균 %",
    "sum_without_best3_pct": "가장 좋은 3건을 뺀 합 %",
}


@dataclass(frozen=True)
class _Report:
    prepared: PreparedPerpetual
    outcome: PerpetualOutcome
    metrics: dict[str, AccountMetrics]
    matches: dict[str, DrawdownMatch]
    core: SegmentMetrics


def _account_display(windows: tuple[int, ...]) -> dict[str, str]:
    return {
        PERPETUAL_SPOT_HOLD: "현물 보유",
        PERPETUAL_LONG_ONLY: "롱만",
        PERPETUAL_SHORT_ONLY: "숏만",
        PERPETUAL_LONG_SHORT: "롱숏",
        **{long_short_id(window): f"롱숏 {window}일" for window in windows},
    }


def _percent(value: float) -> float:
    return round(value, ROUND_PERCENT)


def _segment_record(segment: SegmentMetrics) -> dict[str, float]:
    return {"cagr": _percent(segment.cagr), "mdd": _percent(segment.mdd)}


def _match_record(match: DrawdownMatch | None, display: str) -> dict[str, Any] | None:
    if match is None:
        return None
    cash_side = display if match.cash_in_first > 0 else "롱숏" if match.cash_in_second > 0 else None
    return {
        "drawdown": _percent(match.drawdown_pct),
        "cagr": _percent(match.first_cagr),
        "long_short_cagr": _percent(match.second_cagr),
        "cash_in": cash_side,
        "cash_ratio": round(max(match.cash_in_first, match.cash_in_second), ROUND_RATIO),
    }


def _account_record(metrics: AccountMetrics, match: DrawdownMatch | None, display: str) -> dict[str, Any]:
    return {
        "full": _segment_record(metrics.full),
        "through_split": _segment_record(metrics.through_split),
        "after_split": {
            "return_pct": _percent(metrics.after_split_return_pct),
            "mdd": _percent(metrics.after_split_mdd),
        },
        "yearly_returns": metrics.yearly_returns,
        "mean_year_pct": _percent(metrics.mean_year_pct),
        "mean_year_without_best_pct": _percent(metrics.mean_year_without_best_pct),
        "core": {
            "period": [str(metrics.core.start_date), str(metrics.core.end_date)],
            "monthly_correlation": round(metrics.core.monthly_correlation, ROUND_RATIO),
            "blends": {
                f"{round(weight * 100)}pct": {"cagr": _percent(cagr), "mdd": _percent(mdd)}
                for weight, (cagr, mdd) in metrics.core.blends_pre_tax.items()
            },
        },
        "matched_drawdown": _match_record(match, display),
    }


def _summary_row(experiment: str, display: str, record: dict[str, Any]) -> dict[str, Any]:
    split = PERPETUAL_SPLIT_DATE.year
    match = record["matched_drawdown"] or {}
    row: dict[str, Any] = {
        "실험": experiment,
        "계좌": display,
        "연 수익 % (세전)": record["full"]["cagr"],
        "최악 낙폭 %": record["full"]["mdd"],
        f"{split}년까지 연 수익 % (세전)": record["through_split"]["cagr"],
        f"{split}년까지 최악 낙폭 %": record["through_split"]["mdd"],
        f"{split + 1}년 그해 수익 % (세전)": record["after_split"]["return_pct"],
        f"{split + 1}년 최악 낙폭 %": record["after_split"]["mdd"],
        "해마다 평균 % (세전)": record["mean_year_pct"],
        "가장 좋은 해를 0% 로 바꾼 평균 % (세전)": record["mean_year_without_best_pct"],
        "코어 월간 상관": record["core"]["monthly_correlation"],
    }
    for weight in CORE_BLEND_SATELLITE_WEIGHTS:
        label = round(weight * 100)
        blend = record["core"]["blends"][f"{label}pct"]
        row[f"코어에 {label}% 섞은 연 수익 % (세전)"] = blend["cagr"]
        row[f"코어에 {label}% 섞은 최악 낙폭 %"] = blend["mdd"]
    return row | {
        "롱숏과 맞춘 낙폭 %": match.get("drawdown"),
        "낙폭을 맞춘 이 계좌 연 수익 % (세전)": match.get("cagr"),
        "낙폭을 맞춘 롱숏 연 수익 % (세전)": match.get("long_short_cagr"),
        "현금을 섞은 쪽": match.get("cash_in"),
        "현금 비율": match.get("cash_ratio"),
    }


def _signals_frame(prepared: PreparedPerpetual) -> pd.DataFrame:
    start = prepared.start_index
    frame = pd.DataFrame(
        {COL_DATE: prepared.bars.dates[start:], "종가": prepared.bars.closes[start:].round(ROUND_PRICE)}
    )
    for window, average in prepared.averages.items():
        frame[f"이동평균 {window}일"] = average[start:].round(ROUND_PRICE)
    for window, sides in prepared.sides.items():
        frame[f"방향 {window}일 (종가 기준 · 다음 날 시가 체결)"] = [_SIDE_DISPLAY[int(s)] for s in sides[start:]]
    return frame


def _save(report: _Report, core_path: str) -> dict[str, dict[str, Any]]:
    config, outcome = report.prepared.config, report.outcome
    display = _account_display(config.ma_windows)
    records = {
        account: _account_record(metrics, report.matches.get(account), display[account])
        for account, metrics in report.metrics.items()
    }
    config.result_dir.mkdir(parents=True, exist_ok=True)

    equity = pd.DataFrame({COL_DATE: outcome.dates, **outcome.equities})
    equity[list(outcome.equities)] = equity[list(outcome.equities)].round(ROUND_CAPITAL).astype("int64")
    equity.to_csv(config.result_dir / EQUITY_FILENAME, index=False)

    pd.DataFrame(
        [_summary_row(config.display_name, display[account], record) for account, record in records.items()]
    ).to_csv(config.result_dir / SUMMARY_CSV_FILENAME, index=False)

    yearly = pd.DataFrame(
        {
            display[account]: {int(str(row["year"])): row["return_pct"] for row in metrics.yearly_returns}
            for account, metrics in report.metrics.items()
        }
    )
    yearly.rename_axis("해").to_csv(config.result_dir / YEARLY_FILENAME)

    trades = long_short_trades(outcome)
    stats = trade_stats(trades).round(
        {column: ROUND_PERCENT for column in _TRADE_STATS_DISPLAY if column.endswith("_pct")}
    )
    trades = trades.round(
        {
            "entry_price": ROUND_PRICE,
            "exit_price": ROUND_PRICE,
            "price_change_pct": ROUND_PERCENT,
            "contribution": ROUND_CAPITAL,
            "contribution_pct": ROUND_PERCENT,
        }
    ).astype({"contribution": "int64"})
    for frame, columns, filename in (
        (trades, _TRADES_DISPLAY, TRADES_FILENAME),
        (stats, _TRADE_STATS_DISPLAY, TRADE_STATS_FILENAME),
    ):
        labelled = frame.assign(variant=frame["variant"].map(display), side=frame["side"].map(_SIDE_DISPLAY))
        labelled[list(columns)].rename(columns=columns).to_csv(config.result_dir / filename, index=False)

    _signals_frame(report.prepared).to_csv(config.result_dir / SIGNALS_FILENAME, index=False)

    payload = {
        "experiment_name": config.experiment_name,
        "display_name": config.display_name,
        "tax": "세전",
        KEY_START_DATE: str(outcome.dates[0]),
        KEY_END_DATE: str(outcome.dates[-1]),
        "params": {
            "initial_capital": DEFAULT_INITIAL_CAPITAL,
            "ma_windows": list(config.ma_windows),
            "leverage": 1,
            "cost_rate": PERPETUAL_COST_RATE,
            "maintenance_rate": PERPETUAL_MAINTENANCE_RATE,
            "assumed_long_funding_rate_per_year": PERPETUAL_ASSUMED_FUNDING_RATE,
            "assumed_short_funding_rate_per_year": 0.0,
            "actual_funding_start": str(PERPETUAL_ACTUAL_FUNDING_START),
            "price_path": str(config.price_path),
            "funding_path": str(config.funding_path),
            "cash_rate_path": str(FED_FUNDS_RATE_DATA_PATH),
            "rate_carried_months": report.prepared.rate_carried_months,
            "core_equity_path": core_path,
        },
        "core_alone": _segment_record(report.core),
        "accounts": {account: {"display_name": display[account], **record} for account, record in records.items()},
    }
    with open(config.result_dir / SUMMARY_FILENAME, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return records


def _print_table(report: _Report, records: dict[str, dict[str, Any]]) -> None:
    display = _account_display(report.prepared.config.ma_windows)
    columns = [
        ("계좌", 14, Align.LEFT),
        ("연수익", 8, Align.RIGHT),
        ("낙폭", 8, Align.RIGHT),
        (f"~{PERPETUAL_SPLIT_DATE.year}", 8, Align.RIGHT),
        (f"{PERPETUAL_SPLIT_DATE.year + 1}", 8, Align.RIGHT),
        ("코어상관", 10, Align.RIGHT),
    ]
    rows = [
        [
            display[account],
            f"{record['full']['cagr']:.2f}",
            f"{record['full']['mdd']:.2f}",
            f"{record['through_split']['cagr']:.2f}",
            f"{record['after_split']['return_pct']:.2f}",
            f"{record['core']['monthly_correlation']:.2f}",
        ]
        for account, record in records.items()
    ]
    TableLogger(columns, logger).print_table(rows, title=f"[{report.prepared.config.display_name}] 세전 %")


@cli_exception_handler
def main() -> int:
    """메인 실행 함수.

    Returns:
        종료 코드 (0: 성공, 1: 실패)
    """
    core_config = get_portfolio_config(CORE_EXPERIMENT_NAME)
    core_path = core_config.result_dir / EQUITY_FILENAME
    core_frame = core_equity_frame(core_path)
    require_current_core(core_frame, compute_portfolio_trading_dates(core_config)[-1])
    monthly_rates = load_monthly_rates(FED_FUNDS_RATE_DATA_PATH)
    prepared = [prepare_perpetual_experiment(config, monthly_rates) for config in PERPETUAL_CONFIGS]

    reports = []
    for item in prepared:
        outcome = run_perpetual_experiment(item)
        long_short = outcome.equities[PERPETUAL_LONG_SHORT]
        cash_rates = item.cash_rates[item.start_index :]
        reports.append(
            _Report(
                prepared=item,
                outcome=outcome,
                metrics={a: measure_account(outcome.dates, e, core_frame) for a, e in outcome.equities.items()},
                matches={
                    a: match_drawdown(outcome.dates, e, long_short, cash_rates)
                    for a, e in outcome.equities.items()
                    if a != PERPETUAL_LONG_SHORT
                },
                core=core_alone(outcome.dates, core_frame),
            )
        )
    for report in reports:
        records = _save(report, str(core_path))
        _print_table(report, records)
        logger.debug(f"결과 저장: {report.prepared.config.result_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
