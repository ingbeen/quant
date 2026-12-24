"""선물 대리 백테스트 실행 스크립트 — 위성 후보(원자재 롱 · 숏 추세)와 비교 기준

등록 실험(src/qbt/backtest/futures_configs.py)의 변형마다 세전 · 세후 계좌를 굴리고, 코어(운용 포트폴리오)와 견준 값을
함께 저장한다. 쓰기 전에 다음을 모두 확인한다 — 코어 결과의 끝날이 지금 시세로 코어가 끝나는 날과 같은가, 대상 실험의
시세 · 시작일 · 워밍업 · 금리, 일부만 돌릴 때 다른 실험의 저장 결과가 같은 기간(시작일 · 끝날)인가. 모든 실험은 코어 결과의
끝날까지 자른다. 끝날 · 기간만 견주므로 같은 기준일로 다시 받은 시세는 가리지 못한다 — 그때는 다시 돌리는 순서(docs/COMMANDS.md)대로 돈다.

실행 명령어:
    uv run python scripts/backtest/run_futures_backtest.py
    uv run python scripts/backtest/run_futures_backtest.py --experiment futures_commodity_trend_ls
"""

import argparse
import json
import sys
from typing import Any, Final

import pandas as pd

from qbt.backtest.constants import (
    CORE_BLEND_SATELLITE_WEIGHTS,
    DEFAULT_INITIAL_CAPITAL,
    EQUITY_FILENAME,
    FUTURES_COST_RATE,
    FUTURES_LOSS_WINDOWS,
    FUTURES_MAX_ASSET_WEIGHT,
    FUTURES_TAX_RATE,
    FUTURES_VOL_WINDOW,
    INTEREST_TAX_RATE,
    KEY_END_DATE,
    KEY_PERIOD_PERFORMANCE,
    KEY_START_DATE,
    SUMMARY_FILENAME,
    TRADES_FILENAME,
)
from qbt.backtest.engines.futures_engine import (
    PreparedExperiment,
    VariantMetrics,
    VariantOutcome,
    check_saved_periods,
    core_equity_frame,
    load_monthly_rates,
    measure_variant,
    prepare_experiment,
    require_current_core,
    run_variant,
    trades_table,
)
from qbt.backtest.engines.portfolio_engine import compute_portfolio_trading_dates
from qbt.backtest.futures_configs import FUTURES_CONFIGS, get_futures_config
from qbt.backtest.futures_types import FuturesExperimentConfig, FuturesRule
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
AFTER_TAX_SUFFIX: Final = "_after_tax"
CRISIS_YEARS: Final = (2008, 2020, 2022)

_CAPITAL_KEYS: Final = ("initial_capital", "final_capital", "total_return")
_PERCENT_KEYS: Final = ("total_return_pct", "cagr", "mdd")
_RATIO_KEYS: Final = ("calmar",)

_SIDE_DISPLAY: Final = {1: "롱", -1: "숏"}
_TRADES_DISPLAY: Final = {
    "variant": "변형",
    "asset": "자산",
    "side": "방향",
    "entry_date": "진입일",
    "entry_price": "진입가(1배 시가)",
    "exit_date": "청산일",
    "exit_price": "청산가(1배)",
    "price_change_pct": "1배 가격 등락 %",
    "contribution": "계좌 기여",
    "contribution_pct": "계좌 기여 %",
}


def _blend_label(weight: float) -> str:
    return f"{round(weight * 100)}"


def _summary_display() -> dict[str, str]:
    columns = {
        "variant": "변형",
        "target_vol": "목표 흔들림",
        "entry_window": "진입 돌파",
        "exit_window": "청산 돌파",
        "allow_short": "숏 허용",
        "wiped_date": "계좌 소멸일",
        "after_tax_wiped_date": "세후 계좌 소멸일",
        "cap_hit_ratio": "상한 걸린 비율",
        "cagr": "연 수익 %",
        "mdd": "최악 낙폭 %",
        "after_tax_cagr": "세후 연 수익 %",
        "after_tax_mdd": "세후 최악 낙폭 %",
        "mean_exposure": "평균 노출 합",
        "max_exposure": "최대 노출 합",
        **{f"worst_loss_{d}d": f"{d}일 최악 손실 %" for d in FUTURES_LOSS_WINDOWS},
        "worst_year": "최악 해",
        "worst_year_pct": "최악 해 수익 %",
        **{f"return_{y}": f"{y} 수익 %" for y in CRISIS_YEARS},
        "mean_without_top3_pct": "최고 3해 0% 로 바꾼 평균 %",
        "core_correlation": "코어 월간 상관",
        "core_worst_pct": "코어 최악 구간 코어 %",
        "satellite_in_core_worst_pct": "코어 최악 구간 위성 %",
    }
    for weight in CORE_BLEND_SATELLITE_WEIGHTS:
        label = _blend_label(weight)
        columns[f"blend{label}_cagr"] = f"코어+위성 {label}% 연 수익 % (세전)"
        columns[f"blend{label}_mdd"] = f"코어+위성 {label}% 최악 낙폭 % (세전)"
    return columns


def _round_summary(summary: dict[str, object]) -> dict[str, object]:
    rounded: dict[str, object] = {}
    for key, value in summary.items():
        if key in _CAPITAL_KEYS:
            rounded[key] = int(round(float(str(value)), ROUND_CAPITAL))
        elif key in _PERCENT_KEYS:
            rounded[key] = round(float(str(value)), ROUND_PERCENT)
        elif key in _RATIO_KEYS:
            rounded[key] = round(float(str(value)), ROUND_RATIO)
        else:
            rounded[key] = value
    return rounded


def _variant_record(outcome: VariantOutcome, metrics: VariantMetrics | None) -> dict[str, Any]:
    variant, pre, post = outcome.variant, outcome.pre_tax, outcome.after_tax
    cap_hit_ratio = outcome.plan.cap_hit_ratio
    record: dict[str, Any] = {
        "variant": variant.variant_id,
        "target_vol": round(variant.target_vol, ROUND_RATIO),
        "entry_window": variant.entry_window,
        "exit_window": variant.exit_window,
        "allow_short": variant.allow_short,
        "wiped_date": str(pre.wiped_date) if pre.wiped_date else None,
        "after_tax_wiped_date": str(post.wiped_date) if post.wiped_date else None,
        "cap_hit_ratio": round(cap_hit_ratio, ROUND_RATIO) if cap_hit_ratio is not None else None,
        "final_weights": {a: round(w, ROUND_RATIO) for a, w in pre.final_weights.items()},
        "last_row_target": {a: round(w, ROUND_RATIO) for a, w in outcome.plan.last_row_target.items()},
    }
    if metrics is None:
        return record
    core = metrics.core
    record |= {
        "summary": _round_summary(metrics.summary),
        "after_tax_summary": _round_summary(metrics.after_tax_summary) if metrics.after_tax_summary else None,
        "gross_exposure": {
            "mean": round(metrics.mean_exposure, ROUND_RATIO),
            "max": round(metrics.max_exposure, ROUND_RATIO),
        },
        "worst_loss_pct": {f"{d}d": round(v, ROUND_PERCENT) for d, v in metrics.worst_loss_pct.items()},
        "yearly_returns": metrics.yearly_returns,
        "worst_year": metrics.worst_year,
        KEY_PERIOD_PERFORMANCE: metrics.period_performance,
        "core": {
            "experiment": CORE_EXPERIMENT_NAME,
            "period": [str(core.start_date), str(core.end_date)],
            "monthly_correlation": round(core.monthly_correlation, ROUND_RATIO),
            "core_worst": [
                str(core.core_worst_peak),
                str(core.core_worst_trough),
                round(core.core_worst_pct, ROUND_PERCENT),
            ],
            "satellite_in_core_worst_pct": round(core.satellite_in_core_worst_pct, ROUND_PERCENT),
            "blends_pre_tax": {
                f"satellite_{_blend_label(w)}pct": {"cagr": round(c, ROUND_PERCENT), "mdd": round(m, ROUND_PERCENT)}
                for w, (c, m) in core.blends_pre_tax.items()
            },
        },
    }
    return record


def _summary_row(record: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        key: record[key]
        for key in (
            "variant",
            "target_vol",
            "entry_window",
            "exit_window",
            "allow_short",
            "wiped_date",
            "after_tax_wiped_date",
            "cap_hit_ratio",
        )
    }
    if "summary" not in record:
        return row
    after = record["after_tax_summary"] or {}
    yearly = {int(r["year"]): r["return_pct"] for r in record["yearly_returns"]}
    core = record["core"]
    row |= {
        "cagr": record["summary"]["cagr"],
        "mdd": record["summary"]["mdd"],
        "after_tax_cagr": after.get("cagr"),
        "after_tax_mdd": after.get("mdd"),
        "mean_exposure": record["gross_exposure"]["mean"],
        "max_exposure": record["gross_exposure"]["max"],
        **{f"worst_loss_{d}d": record["worst_loss_pct"][f"{d}d"] for d in FUTURES_LOSS_WINDOWS},
        "worst_year": record["worst_year"]["year"],
        "worst_year_pct": record["worst_year"]["return_pct"],
        **{f"return_{y}": yearly.get(y) for y in CRISIS_YEARS},
        "mean_without_top3_pct": record[KEY_PERIOD_PERFORMANCE]["concentration"]["mean_without_top3_pct"],
        "core_correlation": core["monthly_correlation"],
        "core_worst_pct": core["core_worst"][2],
        "satellite_in_core_worst_pct": core["satellite_in_core_worst_pct"],
    }
    for weight in CORE_BLEND_SATELLITE_WEIGHTS:
        label = _blend_label(weight)
        blend = core["blends_pre_tax"][f"satellite_{label}pct"]
        row[f"blend{label}_cagr"] = blend["cagr"]
        row[f"blend{label}_mdd"] = blend["mdd"]
    return row


def _save(
    prepared: PreparedExperiment, outcomes: list[VariantOutcome], records: list[dict[str, Any]], core_path: str
) -> None:
    config = prepared.config
    config.result_dir.mkdir(parents=True, exist_ok=True)

    equity = pd.DataFrame({COL_DATE: outcomes[0].pre_tax.dates})
    for outcome in outcomes:
        equity[outcome.variant.variant_id] = outcome.pre_tax.equity
        equity[outcome.variant.variant_id + AFTER_TAX_SUFFIX] = outcome.after_tax.equity
    value_cols = [c for c in equity.columns if c != COL_DATE]
    equity[value_cols] = equity[value_cols].round(ROUND_CAPITAL).astype("int64")
    equity.to_csv(config.result_dir / EQUITY_FILENAME, index=False)

    display = _summary_display()
    summary = pd.DataFrame([_summary_row(r) for r in records])
    summary.rename(columns=display)[[display[c] for c in summary.columns]].to_csv(
        config.result_dir / SUMMARY_CSV_FILENAME, index=False
    )

    trades_path = config.result_dir / TRADES_FILENAME
    if config.rule is FuturesRule.TREND:
        trades = trades_table({o.variant.variant_id: o.pre_tax for o in outcomes})
        if not trades.empty:
            trades["side"] = trades["side"].map(_SIDE_DISPLAY)
            trades = trades.round(
                {
                    "entry_price": ROUND_PRICE,
                    "exit_price": ROUND_PRICE,
                    "price_change_pct": ROUND_PERCENT,
                    "contribution": ROUND_CAPITAL,
                    "contribution_pct": ROUND_PERCENT,
                }
            ).rename(columns=_TRADES_DISPLAY)
        trades.to_csv(trades_path, index=False)
    elif trades_path.exists():
        trades_path.unlink()

    payload = {
        "experiment_name": config.experiment_name,
        "display_name": config.display_name,
        "rule": config.rule.value,
        "assets": [{"asset_id": a.asset_id, "data_path": str(a.data_path)} for a in config.assets],
        KEY_START_DATE: str(prepared.prices.dates[prepared.start_index]),
        KEY_END_DATE: str(prepared.prices.dates[-1]),
        "params": {
            "initial_capital": DEFAULT_INITIAL_CAPITAL,
            "cost_rate": FUTURES_COST_RATE,
            "futures_tax_rate": FUTURES_TAX_RATE,
            "interest_tax_rate": INTEREST_TAX_RATE,
            "vol_window": FUTURES_VOL_WINDOW,
            "max_asset_weight": FUTURES_MAX_ASSET_WEIGHT,
            "rate_data_path": str(FED_FUNDS_RATE_DATA_PATH),
            "rate_carried_months": prepared.rates.carried_months,
            "core_equity_path": core_path,
        },
        "variants": records,
    }
    with open(config.result_dir / SUMMARY_FILENAME, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False, default=str)


def _print_table(config: FuturesExperimentConfig, records: list[dict[str, Any]]) -> None:
    blend_weight = CORE_BLEND_SATELLITE_WEIGHTS[-1]
    blend_key = f"satellite_{_blend_label(blend_weight)}pct"
    columns = [
        ("변형", 26, Align.LEFT),
        ("연수익", 8, Align.RIGHT),
        ("낙폭", 8, Align.RIGHT),
        ("세후", 8, Align.RIGHT),
        ("코어상관", 8, Align.RIGHT),
        ("코어최악때", 10, Align.RIGHT),
        (f"섞기{_blend_label(blend_weight)}%", 16, Align.RIGHT),
        ("소멸일", 12, Align.LEFT),
    ]
    rows = []
    for record in records:
        if "summary" not in record:
            rows.append([record["variant"], "", "", "", "", "", "", record["wiped_date"]])
            continue
        core = record["core"]
        blend = core["blends_pre_tax"][blend_key]
        after = record["after_tax_summary"]
        rows.append(
            [
                record["variant"],
                f"{record['summary']['cagr']:.2f}",
                f"{record['summary']['mdd']:.2f}",
                f"{after['cagr']:.2f}" if after else "",
                f"{core['monthly_correlation']:.2f}",
                f"{core['satellite_in_core_worst_pct']:.2f}",
                f"{blend['cagr']:.2f}/{blend['mdd']:.2f}",
                record["after_tax_wiped_date"] or "",
            ]
        )
    TableLogger(columns, logger).print_table(
        rows, title=f"[{config.display_name}] 세전 % · 세후 % · 코어와 섞은 전체 계좌(세전)"
    )


@cli_exception_handler
def main() -> int:
    """메인 실행 함수.

    Returns:
        종료 코드 (0: 성공, 1: 실패)
    """
    parser = argparse.ArgumentParser(description="선물 대리 백테스트 실행")
    parser.add_argument(
        "--experiment",
        choices=["all", *(c.experiment_name for c in FUTURES_CONFIGS)],
        default="all",
        help="실행할 실험 (기본값: all)",
    )
    args = parser.parse_args()
    targets = list(FUTURES_CONFIGS) if args.experiment == "all" else [get_futures_config(args.experiment)]

    core_config = get_portfolio_config(CORE_EXPERIMENT_NAME)
    core_path = core_config.result_dir / EQUITY_FILENAME
    core_frame = core_equity_frame(core_path)
    end_date = require_current_core(core_frame, compute_portfolio_trading_dates(core_config)[-1])
    monthly_rates = load_monthly_rates(FED_FUNDS_RATE_DATA_PATH)
    prepared = [prepare_experiment(config, monthly_rates, end_date) for config in targets]
    others = [c for c in FUTURES_CONFIGS if c not in targets]
    for item in prepared:
        check_saved_periods(others, item.prices.dates[item.start_index], item.prices.dates[-1])

    for item in prepared:
        logger.debug(
            f"실험 시작: {item.config.experiment_name} — {item.prices.dates[item.start_index]} ~ {item.prices.dates[-1]}, "
            f"변형 {len(item.config.variants)}개, 금리 이어 쓴 달 {item.rates.carried_months}"
        )
        outcomes = [run_variant(item, variant) for variant in item.config.variants]
        records = [_variant_record(outcome, measure_variant(outcome, core_frame)) for outcome in outcomes]
        _save(item, outcomes, records, str(core_path))
        _print_table(item.config, records)
        logger.debug(f"결과 저장: {item.config.result_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
