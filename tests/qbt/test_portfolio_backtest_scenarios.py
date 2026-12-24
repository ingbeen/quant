"""포트폴리오 백테스트 시나리오 테스트

run_portfolio_backtest()의 핵심 시나리오와 edge case를 검증한다.
"""

import json
from dataclasses import fields, replace
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from qbt.backtest.constants import (
    KEY_END_DATE,
    KEY_PORTFOLIO_SUMMARY,
    KEY_START_DATE,
    REBALANCE_REASON_MONTHLY,
    SLIPPAGE_RATE,
    SUMMARY_FILENAME,
)
from qbt.backtest.engines.portfolio_engine import (
    compute_portfolio_effective_start_date,
    compute_portfolio_trading_dates,
    plan_run_start_dates,
    planned_start_dates,
    run_portfolio_backtest,
    run_with_start_check,
)
from qbt.backtest.engines.portfolio_planning import (
    compute_portfolio_equity,
)
from qbt.backtest.engines.portfolio_rebalance import (
    DEFAULT_REBALANCE_POLICY,
    is_last_trading_day_of_month,
)
from qbt.backtest.portfolio_types import AssetSlotConfig, PortfolioConfig
from qbt.common_constants import COL_CLOSE, COL_DATE, COL_HIGH, COL_LOW, COL_OPEN, COL_VOLUME

from helpers import make_portfolio_config, make_rise_then_fall_stock_df, make_rising_stock_df, weekdays

# ============================================================================
# 테스트 클래스
# ============================================================================


class TestQQQTQQQSharedSignal:
    """QQQ와 TQQQ가 동일한 signal_data_path를 사용할 때 시그널이 공유되어야 한다.

    핵심 계약: signal_data_path가 동일한 자산은 동일 날짜에 같은 시그널을 발생시킨다.
    QQQ 매도 시 TQQQ도 같은 날 매도 pending_order가 생성된다.
    """

    def test_qqq_tqqq_shared_signal(self, tmp_path: Path, create_csv_file):
        """
        목적: QQQ/TQQQ 공유 시그널 메커니즘 검증.

        Given: QQQ AssetSlotConfig(signal_data_path=QQQ_PATH)
               TQQQ AssetSlotConfig(signal_data_path=QQQ_PATH) ← 동일 경로
               QQQ 데이터: buy → sell 전환 포함, TQQQ 매매 데이터: 돌파 없이 평탄
        When:  run_portfolio_backtest() 실행
        Then:  QQQ와 TQQQ가 동일한 날짜에 exit (trades_df에 같은 exit_date)
               두 포지션 모두 청산되어 equity_df에서 QQQ/TQQQ 포지션 = 0
        """
        # Given: buy → sell 전환이 있는 신호 데이터. 매매 데이터에는 돌파가 없다 — TQQQ 가 사고판다면 신호가 QQQ 에서 온 것이다
        stock_df = make_rise_then_fall_stock_df(n_rows=60)
        flat_df = stock_df.assign(**{COL_OPEN: 49.5, COL_HIGH: 51.0, COL_LOW: 49.0, COL_CLOSE: 50.0})
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        tqqq_path = create_csv_file("TQQQ_synthetic_max.csv", flat_df)

        # QQQ와 TQQQ 모두 QQQ 데이터를 시그널 소스로 사용
        config = make_portfolio_config(
            asset_paths={
                "qqq": (qqq_path, qqq_path),
                "tqqq": (qqq_path, tqqq_path),  # ← 시그널은 QQQ 경로 공유
            },
            result_dir=tmp_path,
            target_weights={"qqq": 0.50, "tqqq": 0.50},
            ma_window=5,
            hold_days=0,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then
        trades = result.trades_df
        qqq_trades = trades[trades["asset_id"] == "qqq"]
        tqqq_trades = trades[trades["asset_id"] == "tqqq"]

        # 두 자산 모두 거래가 발생해야 함 (buy + sell)
        assert len(qqq_trades) > 0, "QQQ 거래 내역이 있어야 함"
        assert len(tqqq_trades) > 0, "TQQQ 거래 내역이 있어야 함"

        # 마지막 매도(exit)의 날짜가 동일해야 함 (공유 시그널로 동시 청산)
        qqq_last_exit = qqq_trades["exit_date"].max()
        tqqq_last_exit = tqqq_trades["exit_date"].max()
        assert qqq_last_exit == tqqq_last_exit, (
            f"QQQ({qqq_last_exit})와 TQQQ({tqqq_last_exit})의 마지막 매도 날짜가 동일해야 함"
        )


class TestSignalAndTradeDataSeparation:
    """신호 시세와 매매 시세가 다른 슬롯은 매매 시세로 체결하고 평가한다.

    핵심 계약: signal_data_path 는 신호만 정한다. 체결가는 매매 시세의 시가, 평가는 매매 시세의 종가다
    (Q-2-2XS 의 SPY · QQQ 신호 → SSO · QLD 매매가 이 경로를 쓴다).
    """

    def test_signal_from_signal_data_fills_and_valuation_from_trade_data(self, tmp_path: Path, create_csv_file):
        """
        목적: 신호는 신호 시세에서, 체결 주수 · 평균 단가 · 평가액은 매매 시세에서 나오는지 검증

        Given: 11번째 거래일에 상향 돌파하는 신호 시세(100 → 110)와, 돌파 없이 평탄한 매매 시세(종가 50 · 시가 49.5),
               슬롯 하나(비중 1.0)
        When:  run_portfolio_backtest() 실행
        Then:  첫 보유일 = 신호 시세의 돌파 다음 거래일 — 매매 시세에는 돌파가 없으므로 신호가 매매 시세에서 나왔다면 매수가 없다
               그날의 주수 = 자본 ÷ (매매 시가 × (1 + 슬리피지)), 평균 단가 = 매매 시가 × (1 + 슬리피지),
               평가액 = 주수 × 매매 종가 — 체결을 신호 시세로 했다면 주수가 절반 아래로,
               평가를 신호 시세로 했다면 평가액이 두 배 넘게 나온다
        """
        # Given
        signal_df = make_rising_stock_df(n_rows=30, base_price=100.0)
        trade_close, trade_open = 50.0, 49.5
        trade_df = signal_df.assign(
            **{COL_OPEN: trade_open, COL_HIGH: trade_close + 1.0, COL_LOW: trade_close - 1.0, COL_CLOSE: trade_close}
        )
        signal_path = create_csv_file("SIGNAL_max.csv", signal_df)
        trade_path = create_csv_file("TRADE_max.csv", trade_df)
        capital = 10_000_000.0
        config = make_portfolio_config(
            asset_paths={"a": (signal_path, trade_path)},
            result_dir=tmp_path,
            target_weights={"a": 1.0},
            ma_window=5,
            hold_days=0,
            total_capital=capital,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then: make_rising_stock_df 의 신호 시세는 11번째 거래일(인덱스 10) 종가에 돌파한다 → 다음 거래일 시가에 체결
        buy_price = trade_open * (1 + SLIPPAGE_RATE)
        expected_shares = int(capital / buy_price)
        held = result.equity_df[result.equity_df["a_shares"] > 0]
        assert not held.empty, "매수 체결이 있어야 함"
        first = held.iloc[0]
        assert first[COL_DATE] == signal_df[COL_DATE].iloc[11]
        assert first["a_shares"] == expected_shares
        assert first["a_avg_price"] == pytest.approx(buy_price, abs=1e-6)
        assert first["a_value"] == pytest.approx(expected_shares * trade_close, abs=0.01)
        assert first["equity"] == pytest.approx(
            capital - expected_shares * buy_price + expected_shares * trade_close, abs=0.01
        )


class TestPortfolioEquityFormula:
    """에쿼티 산식 검증.

    핵심 계약: equity = shared_cash + Σ(position × close)
    """

    def test_portfolio_equity_formula(self):
        """
        목적: 에쿼티가 올바른 산식으로 계산되어야 함.

        Given: shared_cash=3,000,000
               QQQ 10,000주 × close=400.0
               GLD 5,000주 × close=200.0
        When:  compute_portfolio_equity() 호출
        Then:  equity = 3,000,000 + 4,000,000 + 1,000,000 = 8,000,000
        """
        # Given
        shared_cash = 3_000_000.0
        asset_positions = {"qqq": 10_000, "gld": 5_000}
        asset_closes = {"qqq": 400.0, "gld": 200.0}

        # When
        equity = compute_portfolio_equity(shared_cash, asset_positions, asset_closes)

        # Then: 3,000,000 + 10,000×400 + 5,000×200 = 8,000,000
        assert equity == pytest.approx(8_000_000.0, abs=0.01), f"에쿼티가 8,000,000이어야 함 (현재: {equity})"


class TestMonthEndRebalanceCheckDay:
    """리밸런싱 판단일(월 마지막 거래일) 판정 테스트.

    핵심 계약: 다음 거래일의 월이 바뀌면 True (그 달의 마지막 거래일).
    다음 거래일이 없는 마지막 행은 체결할 날이 없으므로 False.
    """

    def test_true_only_on_last_trading_day_of_month(self):
        """
        목적: is_last_trading_day_of_month()가 달의 마지막 거래일만 True를 반환하는지 검증.

        Given: 날짜 목록 [2024-01-30, 2024-01-31, 2024-02-01, 2024-02-02]
        When:  인덱스 0 ~ 2 에 대해 is_last_trading_day_of_month() 호출
        Then:  인덱스 0 (2024-01-30) → False (다음 거래일도 1월)
               인덱스 1 (2024-01-31) → True  (다음 거래일이 2월)
               인덱스 2 (2024-02-01) → False (다음 거래일도 2월)
        """
        # Given
        trade_dates = [
            date(2024, 1, 30),
            date(2024, 1, 31),
            date(2024, 2, 1),
            date(2024, 2, 2),
        ]

        # When & Then
        assert is_last_trading_day_of_month(trade_dates, 0) is False, (
            "2024-01-30: 다음 거래일도 1월이므로 False이어야 함"
        )
        assert is_last_trading_day_of_month(trade_dates, 1) is True, "2024-01-31: 다음 거래일이 2월이므로 True이어야 함"
        assert is_last_trading_day_of_month(trade_dates, 2) is False, (
            "2024-02-01: 다음 거래일도 2월이므로 False이어야 함"
        )

    def test_last_row_is_false(self):
        """
        목적: 데이터의 마지막 행은 달력상 월말이어도 False 임을 검증 (체결할 다음 거래일이 없다).

        Given: 날짜 목록 [2024-01-30, 2024-01-31] (1월 31일에서 데이터 종료)
        When:  마지막 인덱스 1 에 대해 is_last_trading_day_of_month() 호출
        Then:  False
        """
        # Given
        trade_dates = [date(2024, 1, 30), date(2024, 1, 31)]

        # When & Then
        assert is_last_trading_day_of_month(trade_dates, 1) is False, (
            "마지막 행은 다음 거래일이 없으므로 False이어야 함"
        )

    def test_true_when_next_row_is_same_month_of_later_year(self):
        """
        목적: 데이터가 비어 이웃한 두 거래일이 정확히 12개월 떨어져도 판단일을 놓치지 않음을 검증
              (월만 비교하면 같은 3월로 보여 False 가 된다).

        Given: 날짜 목록 [2008-03-28, 2008-03-31, 2009-03-02]
        When:  인덱스 1 (2008-03-31) 에 대해 is_last_trading_day_of_month() 호출
        Then:  True (다음 거래일이 다른 해의 3월)
        """
        # Given
        trade_dates = [date(2008, 3, 28), date(2008, 3, 31), date(2009, 3, 2)]

        # When & Then
        assert is_last_trading_day_of_month(trade_dates, 1) is True, (
            "2008-03-31 다음 거래일이 2009-03 이므로 True이어야 함"
        )

    @pytest.mark.parametrize("index", [-1, 3])
    def test_out_of_range_index_raises(self, index: int):
        """
        목적: 범위 밖 인덱스를 조용히 False 로 처리하지 않고 ValueError 로 알림을 검증.

        Given: 날짜 3개
        When:  인덱스 -1 또는 3(길이) 으로 호출
        Then:  ValueError
        """
        # Given
        trade_dates = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1)]

        # When & Then
        with pytest.raises(ValueError, match="인덱스"):
            is_last_trading_day_of_month(trade_dates, index)


def _make_jump_df(jump_date: date, price_before: float, price_after: float) -> pd.DataFrame:
    """2024-01-02 ~ 2024-02-29 평일 데이터. jump_date 부터 시가·종가가 price_after 로 바뀐다."""
    dates: list[date] = []
    current = date(2024, 1, 2)
    while current <= date(2024, 2, 29):
        if current.weekday() < 5:
            dates.append(current)
        current += timedelta(days=1)

    closes = [price_after if d >= jump_date else price_before for d in dates]
    return pd.DataFrame(
        {
            COL_DATE: dates,
            COL_OPEN: closes,
            COL_HIGH: [c + 1.0 for c in closes],
            COL_LOW: [c - 1.0 for c in closes],
            COL_CLOSE: closes,
            COL_VOLUME: [1_000_000] * len(dates),
        }
    )


class TestMonthEndRebalanceSchedule:
    """엔진의 리밸런싱 시점 계약 테스트.

    핵심 계약: 리밸런싱은 월 마지막 거래일 종가로 판단해 다음 거래일 시가에 체결한다.
    월중에는 편차가 아무리 커도 리밸런싱하지 않는다 (평일 긴급 리밸런싱 없음).

    시나리오: 보유(B&H) 자산 a·b 50:50. a 가 2024-01-15 시가부터 100 → 160 (+60%).
    a 비중 ≈ 0.8 / 1.3 = 0.615, 목표 대비 상대 편차 ≈ 23% — 판단 임계값 10% 의 두 배를 넘는 큰 이탈.
    """

    def _run(self, tmp_path: Path, create_csv_file, a_price_after: float = 160.0):
        a_path = create_csv_file("A_max.csv", _make_jump_df(date(2024, 1, 15), 100.0, a_price_after))
        b_path = create_csv_file("B_max.csv", _make_jump_df(date(2024, 1, 15), 100.0, 100.0))
        config = PortfolioConfig(
            experiment_name="test_month_end",
            display_name="Test Month End",
            asset_slots=(
                AssetSlotConfig("a", a_path, a_path, target_weight=0.50, strategy_id="buy_and_hold"),
                AssetSlotConfig("b", b_path, b_path, target_weight=0.50, strategy_id="buy_and_hold"),
            ),
            total_capital=10_000_000.0,
            result_dir=tmp_path,
        )
        return run_portfolio_backtest(config)

    def test_rebalances_only_on_next_day_after_month_end(self, tmp_path: Path, create_csv_file):
        """
        목적: 월중 편차가 20% 를 넘어도 그 달에는 리밸런싱하지 않고,
              월 마지막 거래일(2024-01-31) 판단 → 다음 거래일(2024-02-01) 한 번만 체결됨을 검증.

        Given: a 가 2024-01-15 에 +60% (상대 편차 약 23%)
        When:  run_portfolio_backtest() 실행
        Then:  rebalanced=True 인 날짜 == [2024-02-01]
        """
        # When
        result = self._run(tmp_path, create_csv_file)

        # Then
        equity_df = result.equity_df
        rebalanced_dates = list(equity_df.loc[equity_df["rebalanced"], COL_DATE])
        assert rebalanced_dates == [date(2024, 2, 1)], (
            f"리밸런싱은 2024-02-01 하루뿐이어야 함 (실제: {rebalanced_dates})"
        )

    def test_no_rebalance_on_month_end_within_threshold(self, tmp_path: Path, create_csv_file):
        """
        목적: 판단일이어도 편차가 임계값 10% 이하이면 리밸런싱하지 않음을 엔진 수준에서 검증
              (판단일마다 무조건 맞추는 규칙과 구분된다).

        Given: a 가 2024-01-15 에 +15% → a 비중 ≈ 0.575 / 1.075 = 0.535, 상대 편차 ≈ 7%
        When:  run_portfolio_backtest() 실행
        Then:  rebalanced=True 인 날이 없다
        """
        # When
        result = self._run(tmp_path, create_csv_file, a_price_after=115.0)

        # Then
        equity_df = result.equity_df
        rebalanced_dates = list(equity_df.loc[equity_df["rebalanced"], COL_DATE])
        assert rebalanced_dates == [], (
            f"편차 7% 는 임계값 10% 이하이므로 리밸런싱이 없어야 함 (실제: {rebalanced_dates})"
        )

    def test_check_day_logged_on_month_end(self, tmp_path: Path, create_csv_file):
        """
        목적: state_log 의 판단일 컬럼이 월 마지막 거래일에만 True 임을 검증.

        Given: 2024-01-02 ~ 2024-02-29 데이터 (2024-02-29 는 데이터 마지막 행)
        When:  run_portfolio_backtest() 실행
        Then:  is_month_end=True 인 날짜 == [2024-01-31]
        """
        # When
        result = self._run(tmp_path, create_csv_file)

        # Then
        state_log_df = result.state_log_df
        check_days = list(state_log_df.loc[state_log_df["is_month_end"], COL_DATE])
        assert check_days == [date(2024, 1, 31)], f"판단일은 2024-01-31 하루뿐이어야 함 (실제: {check_days})"

    def test_rebalance_logged_on_execution_day(self, tmp_path: Path, create_csv_file):
        """
        목적: state_log 의 리밸런싱 표시와 사유가 체결일에만 기록됨을 검증 — 정합성 검사기는 장부를 읽으므로
              state_log 의 이 두 열은 이 테스트가 고정한다.

        Given: a 가 2024-01-15 에 +60% → 2024-01-31 판단, 2024-02-01 체결
        When:  run_portfolio_backtest() 실행
        Then:  rebalanced=True 인 날짜 == [2024-02-01], 사유가 있는 날도 그날 하나이고 값은 월말 리밸런싱
        """
        # When
        result = self._run(tmp_path, create_csv_file)

        # Then
        state_log_df = result.state_log_df
        rebalanced_dates = list(state_log_df.loc[state_log_df["rebalanced"], COL_DATE])
        assert rebalanced_dates == [date(2024, 2, 1)], (
            f"리밸런싱 표시는 2024-02-01 하루뿐이어야 함 (실제: {rebalanced_dates})"
        )
        reasons = state_log_df.loc[state_log_df["rebalance_reason"] != "", [COL_DATE, "rebalance_reason"]]
        assert list(reasons.itertuples(index=False, name=None)) == [(date(2024, 2, 1), REBALANCE_REASON_MONTHLY)]

    def test_rebalance_sell_executes_at_next_day_open(self, tmp_path: Path, create_csv_file):
        """
        목적: 리밸런싱 매도가 판단 다음 거래일 시가 × (1 - 슬리피지)로 체결됨을 검증.

        Given: a 의 2024-02-01 시가 = 160
        When:  run_portfolio_backtest() 실행
        Then:  a 의 REDUCE 매도 체결가 == 160 × (1 - SLIPPAGE_RATE), 체결일 2024-02-01
        """
        # When
        result = self._run(tmp_path, create_csv_file)

        # Then
        trades_df = result.trades_df
        a_sells = trades_df[(trades_df["asset_id"] == "a") & (trades_df["trade_type"] == "rebalance")]
        assert len(a_sells) == 1, f"a 의 리밸런싱 매도는 1건이어야 함 (실제: {len(a_sells)})"
        assert a_sells["exit_date"].iloc[0] == date(2024, 2, 1)
        assert a_sells["exit_price"].iloc[0] == pytest.approx(160.0 * (1 - SLIPPAGE_RATE), abs=1e-6)


class TestEnteringAssetOnCheckDay:
    """판단일에 진입 신호가 난 자산의 엔진 수준 계약 (전략_검증_보고서 부록 L.5).

    핵심 계약: 진입 자산은 리밸런싱 편차 판정에서 빠진다. 남은 자산의 편차가 10% 이하면
    진입 자산만 사고, 10% 를 넘으면 진입 자산까지 보유 자산 전부를 맞춘다.

    시나리오: 버퍼존 자산 a(MA5, hold_days 0) 50% · 보유 자산 b 50%.
    a 는 2024-01-31(월 마지막 거래일) 종가에 100 → 110 으로 뛰어 매수 신호가 난다
    (MA5 = 102, 상단 밴드 105.06 돌파). b 는 2024-01-15 부터 b_price_after 로 바뀐다.
    """

    def _run(self, tmp_path: Path, create_csv_file, b_price_after: float):
        a_path = create_csv_file("A_max.csv", _make_jump_df(date(2024, 1, 31), 100.0, 110.0))
        b_path = create_csv_file("B_max.csv", _make_jump_df(date(2024, 1, 15), 100.0, b_price_after))
        config = PortfolioConfig(
            experiment_name="test_entering_on_check_day",
            display_name="Test Entering On Check Day",
            asset_slots=(
                AssetSlotConfig("a", a_path, a_path, target_weight=0.50, ma_window=5, hold_days=0),
                AssetSlotConfig("b", b_path, b_path, target_weight=0.50, strategy_id="buy_and_hold"),
            ),
            total_capital=10_000_000.0,
            result_dir=tmp_path,
        )
        return run_portfolio_backtest(config)

    def _shares_on(self, result, asset_id: str, d: date) -> int:
        equity_df = result.equity_df
        return int(equity_df.loc[equity_df[COL_DATE] == d, f"{asset_id}_shares"].iloc[0])

    def test_only_entering_asset_trades_when_others_within_threshold(self, tmp_path: Path, create_csv_file):
        """
        목적: 남은 자산의 편차가 0 보다 크고 10% 이하면 판단일 진입이 리밸런싱을 일으키지 않음을 검증.

        Given: b 가 +5% → b 비중 ≈ 0.5114, 상대 편차 ≈ 2.3% (0 이 아니어야 지금 코드에서 b 주문이 생긴다)
        When:  run_portfolio_backtest() 실행
        Then:  리밸런싱한 날이 없고, 2024-02-01 에 a 만 매수되며 b 주수는 그대로다
        """
        # When
        result = self._run(tmp_path, create_csv_file, b_price_after=105.0)

        # Then
        equity_df = result.equity_df
        rebalanced_dates = list(equity_df.loc[equity_df["rebalanced"], COL_DATE])
        assert rebalanced_dates == [], f"진입 자산만으로는 리밸런싱이 없어야 함 (실제: {rebalanced_dates})"
        assert self._shares_on(result, "a", date(2024, 2, 1)) > 0, "a 는 2024-02-01 시가에 진입해야 함"
        assert self._shares_on(result, "b", date(2024, 2, 1)) == self._shares_on(result, "b", date(2024, 1, 31)), (
            "b 는 편차 10% 이하이므로 주수가 그대로여야 함"
        )

    def test_all_assets_rebalanced_when_other_exceeds_threshold(self, tmp_path: Path, create_csv_file):
        """
        목적: 남은 자산의 편차가 10% 를 넘으면 진입 자산과 함께 보유 자산도 맞춰짐을 검증.

        Given: b 가 +30% → b 비중 ≈ 0.5645, 상대 편차 ≈ 12.9%
        When:  run_portfolio_backtest() 실행
        Then:  2024-02-01 하루 리밸런싱, a 진입, b 주수 감소
        """
        # When
        result = self._run(tmp_path, create_csv_file, b_price_after=130.0)

        # Then
        equity_df = result.equity_df
        rebalanced_dates = list(equity_df.loc[equity_df["rebalanced"], COL_DATE])
        assert rebalanced_dates == [date(2024, 2, 1)], f"리밸런싱은 2024-02-01 하루여야 함 (실제: {rebalanced_dates})"
        assert self._shares_on(result, "a", date(2024, 2, 1)) > 0, "a 는 2024-02-01 시가에 진입해야 함"
        assert self._shares_on(result, "b", date(2024, 2, 1)) < self._shares_on(result, "b", date(2024, 1, 31)), (
            "b 는 편차 12.9% 이므로 줄여야 함"
        )


class TestB1CashBuffer:
    """B-1 포트폴리오 초기 현금 버퍼 테스트.

    핵심 계약: target_weight 합이 1.0 미만이면 잔여분이 현금으로 유지된다.
    """

    def test_b1_initial_cash_stays_uninvested(self, tmp_path: Path, create_csv_file):
        """
        목적: B-1 포트폴리오에서 target_weight 합 = 0.86 → 14% 현금 유지 검증.

        Given: B-1 config (QQQ 19.5%, TQQQ 7%, SPY 19.5%, GLD 40%)
               target_weight 합 = 0.86 (현금 14% 자연 발생)
               전 자산 동일 상승 데이터 (buy signal 발생)
        When:  run_portfolio_backtest() 실행
        Then:  최초 매수 이후 shared_cash ≈ total_capital × 0.14
               투자된 총액 ≈ total_capital × 0.86
        """
        # Given: 모든 자산에 동일한 상승 데이터 사용 (buy signal 트리거)
        stock_df = make_rising_stock_df(n_rows=30)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        spy_path = create_csv_file("SPY_max.csv", stock_df)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        tqqq_path = create_csv_file("TQQQ_synthetic_max.csv", stock_df)

        total_capital = 10_000_000.0
        config = make_portfolio_config(
            asset_paths={
                "qqq": (qqq_path, qqq_path),
                "tqqq": (qqq_path, tqqq_path),  # TQQQ는 QQQ 시그널 공유
                "spy": (spy_path, spy_path),
                "gld": (gld_path, gld_path),
            },
            result_dir=tmp_path,
            target_weights={
                "qqq": 0.195,
                "tqqq": 0.07,
                "spy": 0.195,
                "gld": 0.40,
            },  # 합 = 0.86
            ma_window=5,
            hold_days=0,
            total_capital=total_capital,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then: 모든 buy signal이 실행된 이후 날짜의 cash 확인
        # equity_df에서 모든 자산이 투자된 이후 행을 찾아 cash 검증
        equity_df = result.equity_df
        # 4개 자산 모두 포지션이 있는 첫 번째 날
        invested_rows = equity_df[
            (equity_df.get("qqq_value", pd.Series([0.0])) > 0)
            & (equity_df.get("spy_value", pd.Series([0.0])) > 0)
            & (equity_df.get("gld_value", pd.Series([0.0])) > 0)
        ]
        assert len(invested_rows) > 0, "4개 자산 모두 투자된 날이 존재해야 함"

        # 최초 완전투자 이후 cash ≈ total_capital × 0.14
        first_invested_cash = invested_rows["cash"].iloc[0]
        expected_cash = total_capital * 0.14
        assert first_invested_cash == pytest.approx(expected_cash, rel=0.05), (
            f"초기 현금이 total × 14% ≈ {expected_cash:,.0f}이어야 함 (현재: {first_invested_cash:,.0f})"
        )


# ============================================================================
# 엣지 케이스 테스트
# ============================================================================


class TestInvalidConfig:
    """잘못된 설정 검증 테스트."""

    def test_invalid_config_weight_sum_exceeds_one(self):
        """
        목적: target_weight 합이 1.0 초과 시 ValueError 발생 검증.

        Given: 두 자산, 각각 target_weight=0.60 → 합 = 1.20 > 1.0
        When:  run_portfolio_backtest() 호출
        Then:  ValueError 발생
        """
        # Given
        config = PortfolioConfig(
            experiment_name="test",
            display_name="Test",
            asset_slots=(
                AssetSlotConfig("qqq", Path("dummy"), Path("dummy"), 0.60),
                AssetSlotConfig("spy", Path("dummy"), Path("dummy"), 0.60),
            ),
            total_capital=10_000_000.0,
            result_dir=Path("."),
        )

        # When & Then
        with pytest.raises(ValueError, match="target_weight"):
            run_portfolio_backtest(config)

    @pytest.mark.parametrize(
        ("buy_buffer_zone_pct", "sell_buffer_zone_pct", "hold_days", "message"),
        [(0.03, 0.05, -1, "hold_days"), (0.03, 1.5, 0, "sell_buffer_pct"), (5.0, 0.05, 0, "buy_buffer_pct")],
    )
    def test_out_of_range_slot_params_raise(
        self,
        tmp_path: Path,
        create_csv_file,
        buy_buffer_zone_pct: float,
        sell_buffer_zone_pct: float,
        hold_days: int,
        message: str,
    ):
        """
        목적: 슬롯의 버퍼존 비율 · 유지일수가 범위 밖이면 포트폴리오 백테스트가 멈추는지 검증.

        Given: 버퍼존 슬롯 하나, 파라미터 하나만 범위 밖 (음수 유지일 · 1 이상인 매도 버퍼 · 1 이상인 매수 버퍼)
        When:  run_portfolio_backtest() 호출
        Then:  ValueError 발생 (검증이 없으면 예외 없이 다른 최종 자본이 나온다)
        """
        # Given
        path = create_csv_file("QQQ_max.csv", make_rising_stock_df(n_rows=30))
        config = PortfolioConfig(
            experiment_name="test",
            display_name="Test",
            asset_slots=(
                AssetSlotConfig(
                    "qqq",
                    path,
                    path,
                    target_weight=1.0,
                    ma_window=5,
                    buy_buffer_zone_pct=buy_buffer_zone_pct,
                    sell_buffer_zone_pct=sell_buffer_zone_pct,
                    hold_days=hold_days,
                ),
            ),
            total_capital=10_000_000.0,
            result_dir=tmp_path,
        )

        # When & Then
        with pytest.raises(ValueError, match=message):
            run_portfolio_backtest(config)

    def test_invalid_config_duplicate_asset_id(self):
        """
        목적: asset_id 중복 시 ValueError 발생 검증.

        Given: asset_id="qqq"가 두 번 등장
        When:  run_portfolio_backtest() 호출
        Then:  ValueError 발생
        """
        # Given
        config = PortfolioConfig(
            experiment_name="test",
            display_name="Test",
            asset_slots=(
                AssetSlotConfig("qqq", Path("dummy"), Path("dummy"), 0.30),
                AssetSlotConfig("qqq", Path("dummy"), Path("dummy"), 0.30),  # 중복
            ),
            total_capital=10_000_000.0,
            result_dir=Path("."),
        )

        # When & Then
        with pytest.raises(ValueError, match="asset_id"):
            run_portfolio_backtest(config)


class TestNoOverlapPeriod:
    """공통 기간 없음 오류 테스트."""

    def test_no_overlap_period(self, tmp_path: Path, create_csv_file):
        """
        목적: 자산 간 공통 기간 없음 시 ValueError 발생 검증.

        Given: 자산 A: 2024-01 데이터, 자산 B: 2025-01 데이터 (겹침 없음)
        When:  run_portfolio_backtest() 호출
        Then:  ValueError 발생
        """
        # Given: 날짜가 겹치지 않는 두 개의 데이터셋
        start_a = date(2024, 1, 2)
        dates_a: list[date] = []
        current = start_a
        for _ in range(10):
            while current.weekday() >= 5:
                current += timedelta(days=1)
            dates_a.append(current)
            current += timedelta(days=1)

        start_b = date(2025, 6, 2)
        dates_b: list[date] = []
        current = start_b
        for _ in range(10):
            while current.weekday() >= 5:
                current += timedelta(days=1)
            dates_b.append(current)
            current += timedelta(days=1)

        df_a = pd.DataFrame(
            {
                COL_DATE: dates_a,
                COL_OPEN: [100.0] * 10,
                COL_HIGH: [101.0] * 10,
                COL_LOW: [99.0] * 10,
                COL_CLOSE: [100.0] * 10,
                COL_VOLUME: [1_000_000] * 10,
            }
        )
        df_b = pd.DataFrame(
            {
                COL_DATE: dates_b,
                COL_OPEN: [200.0] * 10,
                COL_HIGH: [201.0] * 10,
                COL_LOW: [199.0] * 10,
                COL_CLOSE: [200.0] * 10,
                COL_VOLUME: [1_000_000] * 10,
            }
        )
        path_a = create_csv_file("asset_a.csv", df_a)
        path_b = create_csv_file("asset_b.csv", df_b)

        config = make_portfolio_config(
            asset_paths={"a": (path_a, path_a), "b": (path_b, path_b)},
            result_dir=tmp_path,
            target_weights={"a": 0.50, "b": 0.50},
        )

        # When & Then
        with pytest.raises(ValueError):
            run_portfolio_backtest(config)


class TestSingleAssetPortfolio:
    """단일 자산 포트폴리오 정상 동작 테스트."""

    def test_single_asset_portfolio(self, tmp_path: Path, create_csv_file):
        """
        목적: 자산 1개 포트폴리오가 오류 없이 실행되어야 함.

        Given: GLD 100% 단일 자산 포트폴리오
        When:  run_portfolio_backtest() 실행
        Then:  PortfolioResult 반환, equity_df 존재, 오류 없음
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)

        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then
        assert result is not None
        assert isinstance(result.equity_df, pd.DataFrame)
        assert len(result.equity_df) > 0
        assert "equity" in result.equity_df.columns
        assert "cash" in result.equity_df.columns
        assert "gld_value" in result.equity_df.columns


class TestC1FullCashOnSell:
    """C-1 포트폴리오 매도 시 전액 현금화 테스트."""

    def test_c1_full_cash_on_sell(self, tmp_path: Path, create_csv_file):
        """
        목적: QQQ+TQQQ 전량 매도 후 shared_cash ≈ total_capital 검증.

        Given: C-1 (QQQ 50% + TQQQ 50%), 전액 매수 후 sell signal 발생
        When:  run_portfolio_backtest() 실행 (buy → sell 전환 포함)
        Then:  sell signal 이후 gld_value, qqq_value = 0
               shared_cash가 total_capital 근방으로 복귀 (슬리피지 제외)
        """
        # Given: buy → sell 전환 데이터
        stock_df = make_rise_then_fall_stock_df(n_rows=60)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        tqqq_path = create_csv_file("TQQQ_synthetic_max.csv", stock_df)

        total_capital = 10_000_000.0
        config = make_portfolio_config(
            asset_paths={
                "qqq": (qqq_path, qqq_path),
                "tqqq": (qqq_path, tqqq_path),  # 시그널 공유
            },
            result_dir=tmp_path,
            target_weights={"qqq": 0.50, "tqqq": 0.50},
            ma_window=5,
            hold_days=0,
            total_capital=total_capital,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then: 마지막 행에서 두 자산 모두 포지션 = 0 (전액 현금화)
        last_row = result.equity_df.iloc[-1]
        assert last_row["qqq_value"] == pytest.approx(0.0, abs=0.01), "QQQ 매도 후 value = 0이어야 함"
        assert last_row["tqqq_value"] == pytest.approx(0.0, abs=0.01), "TQQQ 매도 후 value = 0이어야 함"

        # 매도 후 equity = cash (포지션 없으므로 전액 현금)
        assert last_row["equity"] == pytest.approx(last_row["cash"], abs=0.01), (
            "매도 후 equity와 cash가 같아야 함 (전액 현금화)"
        )

        # trades_df에 두 자산의 거래가 각각 존재해야 함
        trades = result.trades_df
        assert len(trades[trades["asset_id"] == "qqq"]) > 0, "QQQ 거래 내역이 있어야 함"
        assert len(trades[trades["asset_id"] == "tqqq"]) > 0, "TQQQ 거래 내역이 있어야 함"


# ============================================================================
# start_date 파라미터 계약 + compute_portfolio_effective_start_date 계약
# ============================================================================


class TestStartDateConstraint:
    """run_portfolio_backtest()의 start_date 파라미터 계약 테스트.

    핵심 계약:
    - start_date가 주어지면 equity_df의 첫 날짜가 start_date 이상이어야 한다.
    - start_date=None이면 자연 시작일을 쓴다.
    """

    def test_start_date_filters_early_data(self, tmp_path: Path, create_csv_file):
        """
        목적: start_date가 주어지면 equity_df가 해당 날짜 이후부터 시작함을 검증.

        Given: 2024-01-02부터 시작하는 50행 데이터
               start_date = 2024-02-01 (데이터 중간 날짜)
        When:  run_portfolio_backtest(config, start_date=start_date) 실행
        Then:  equity_df의 첫 날짜 >= start_date
        """
        # Given: 충분히 긴 데이터 (MA 워밍업 포함)
        stock_df = make_rising_stock_df(n_rows=50)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)

        config = make_portfolio_config(
            asset_paths={"qqq": (qqq_path, qqq_path)},
            result_dir=tmp_path,
            target_weights={"qqq": 1.0},
            ma_window=5,
        )

        # 데이터 자연 시작일 이후 날짜 지정
        natural_result = run_portfolio_backtest(config)
        natural_start = natural_result.equity_df[COL_DATE].iloc[0]

        # natural_start보다 늦은 날짜를 start_date로 지정
        constrained_start = natural_start + timedelta(days=5)

        # When
        result = run_portfolio_backtest(config, start_date=constrained_start)

        # Then: equity_df 첫 날짜 >= constrained_start
        first_date = result.equity_df[COL_DATE].iloc[0]
        assert first_date >= constrained_start, (
            f"start_date={constrained_start} 지정 시 equity_df 첫 날짜({first_date})가 start_date 이상이어야 함"
        )

    def test_start_date_none_uses_natural_start(self, tmp_path: Path, create_csv_file):
        """
        목적: start_date=None이면 자연 시작일을 쓰는지 검증.

        Given: 단일 자산 포트폴리오 config
        When:  run_portfolio_backtest(config, start_date=None) 실행
        Then:  start_date 미전달 시와 equity_df 첫 날짜가 동일
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)

        config = make_portfolio_config(
            asset_paths={"qqq": (qqq_path, qqq_path)},
            result_dir=tmp_path,
            target_weights={"qqq": 1.0},
            ma_window=5,
        )

        # When
        result_no_date = run_portfolio_backtest(config)
        result_none = run_portfolio_backtest(config, start_date=None)

        # Then: 두 결과의 첫 날짜가 동일해야 함
        first_date_no = result_no_date.equity_df[COL_DATE].iloc[0]
        first_date_none = result_none.equity_df[COL_DATE].iloc[0]
        assert first_date_no == first_date_none, (
            f"start_date=None과 미전달 시 첫 날짜가 동일해야 함 (미전달={first_date_no}, None={first_date_none})"
        )


class TestComputeEffectiveStartDate:
    """compute_portfolio_effective_start_date() 계약 테스트.

    핵심 계약:
    - 반환값이 date 객체이어야 한다.
    - 반환된 날짜가 MA 워밍업 완료 이후(데이터의 ma_window번째 이후)이어야 한다.
    """

    def test_returns_date_object(self, tmp_path: Path, create_csv_file):
        """
        목적: compute_portfolio_effective_start_date()가 date 객체를 반환함을 검증.

        Given: 단일 자산 포트폴리오 config
        When:  compute_portfolio_effective_start_date(config) 호출
        Then:  반환값이 datetime.date 인스턴스
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)

        config = make_portfolio_config(
            asset_paths={"qqq": (qqq_path, qqq_path)},
            result_dir=tmp_path,
            target_weights={"qqq": 1.0},
            ma_window=5,
        )

        # When
        result = compute_portfolio_effective_start_date(config)

        # Then
        assert isinstance(result, date), f"반환값이 date 객체이어야 함 (현재: {type(result)})"

    def test_effective_start_matches_backtest_start(self, tmp_path: Path, create_csv_file):
        """
        목적: compute_portfolio_effective_start_date()가 run_portfolio_backtest()의
              equity_df 첫 날짜와 동일함을 검증.

        Given: ma_window=5 (앞 ma_window-1 행이 NaN 이라 워밍업이 생긴다) n_rows=20 데이터
        When:  compute_portfolio_effective_start_date(config) 호출
        Then:  반환 날짜 == run_portfolio_backtest()의 equity_df 첫 날짜
               반환 날짜가 데이터 시작일보다 이후 (ma_window-1 행은 NaN)
        """
        # Given: 처음 window-1 행이 NaN → 워밍업 발생
        stock_df = make_rising_stock_df(n_rows=20)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        data_start = stock_df[COL_DATE].iloc[0]

        config = PortfolioConfig(
            experiment_name="test_sma",
            display_name="Test SMA",
            asset_slots=(
                AssetSlotConfig(
                    asset_id="qqq",
                    signal_data_path=qqq_path,
                    trade_data_path=qqq_path,
                    target_weight=1.0,
                    ma_window=5,  # 처음 4행(window-1=4)이 NaN
                ),
            ),
            total_capital=10_000_000.0,
            result_dir=tmp_path,
        )

        # When
        effective_start = compute_portfolio_effective_start_date(config)

        # Then 1: SMA 워밍업으로 유효 시작일이 데이터 시작일보다 이후이어야 함
        assert effective_start > data_start, (
            f"SMA 워밍업으로 유효 시작일({effective_start})이 데이터 시작일({data_start})보다 이후여야 함"
        )

        # Then 2: run_portfolio_backtest()의 equity_df 첫 날짜와 일치해야 함 (핵심 계약)
        result = run_portfolio_backtest(config)
        backtest_start = result.equity_df[COL_DATE].iloc[0]
        assert effective_start == backtest_start, (
            f"compute_portfolio_effective_start_date({effective_start})와 "
            f"run_portfolio_backtest 첫 날짜({backtest_start})가 동일해야 함"
        )

    def test_trading_dates_are_backtest_dates(self, tmp_path: Path, create_csv_file):
        """
        목적: compute_portfolio_trading_dates() 는 엔진이 도는 날 그대로다 — 러너가 이 목록으로 함께 시작할 날을 고르므로,
              어긋나면 고른 날에 그 실험이 시작하지 않는다

        Given: 두 자산 중 하나에 하루가 빠진(공통 기간에서 빠짐) 이동평균 5일 설정
        When:  compute_portfolio_trading_dates(config)
        Then:  run_portfolio_backtest() 의 equity_df 날짜 목록과 같고, 첫날 = compute_portfolio_effective_start_date
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gap_df = stock_df.drop(index=12).reset_index(drop=True)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        gld_path = create_csv_file("GLD_max.csv", gap_df)
        config = make_portfolio_config(
            asset_paths={"qqq": (qqq_path, qqq_path), "gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"qqq": 0.5, "gld": 0.5},
            ma_window=5,
        )

        # When
        trading_dates = compute_portfolio_trading_dates(config)

        # Then
        assert trading_dates == list(run_portfolio_backtest(config).equity_df[COL_DATE])
        assert stock_df[COL_DATE].iloc[12] not in trading_dates
        assert trading_dates[0] == compute_portfolio_effective_start_date(config)


class TestSlotsSharingSignalData:
    """같은 신호 시세를 드는 슬롯들의 계약 테스트.

    핵심 계약: 슬롯은 신호 시세를 각자 읽는다.
    - 같은 signal_data_path 를 서로 다른 ma_window 로 써도 각자 자기 MA 컬럼을 가진다.
    - 같은 signal_data_path 를 서로 다른 매매 데이터로 들어도 슬롯 순서가 결과를 바꾸지 않는다.
    """

    def test_slot_order_does_not_change_start_date_or_equity(self, tmp_path: Path, create_csv_file) -> None:
        """
        목적: 같은 신호 시세를 다른 매매 데이터로 드는 두 슬롯의 순서를 바꿔도 시작일과 자본 곡선이 같은지 검증.

        Given: 슬롯 a(신호 S · 매매 S), 슬롯 b(신호 S · 매매 T — T 는 S 보다 4거래일 늦게 시작)
        When:  슬롯 순서 (a, b) 와 (b, a) 로 각각 실행
        Then:  유효 시작일과 날짜별 계좌 자본이 같다
               (슬롯끼리 신호 시세를 함께 쓰면, 먼저 읽은 슬롯의 매매 데이터 기간으로 잘린 이동평균을 뒤 슬롯이 받아 시작일이 달라진다)
               시작일 = T 의 첫 거래일부터 이동평균 기간을 채운 날 — 신호 시세가 더 길어도 이동평균은 매매 시세와 겹치는 기간에서 계산한다
        """
        # Given
        signal_df = make_rise_then_fall_stock_df(n_rows=60)
        s_path = create_csv_file("S_max.csv", signal_df)
        t_path = create_csv_file("T_max.csv", signal_df.iloc[4:].reset_index(drop=True))
        paths = {"a": (s_path, s_path), "b": (s_path, t_path)}

        def run(order: tuple[str, str]) -> tuple[date, pd.DataFrame]:
            config = make_portfolio_config(
                asset_paths={asset_id: paths[asset_id] for asset_id in order},
                result_dir=tmp_path,
                target_weights={"a": 0.5, "b": 0.5},
                ma_window=5,
            )
            return compute_portfolio_effective_start_date(config), run_portfolio_backtest(config).equity_df

        # When
        start_ab, equity_ab = run(("a", "b"))
        start_ba, equity_ba = run(("b", "a"))

        # Then: T 는 S 의 5번째 행에서 시작하고 ma_window=5 이므로 이동평균이 처음 나오는 날은 S 의 9번째 행이다
        assert start_ab == start_ba
        assert start_ab == signal_df[COL_DATE].iloc[8]
        assert list(equity_ab[COL_DATE]) == list(equity_ba[COL_DATE])
        assert equity_ab["equity"].iloc[-1] != pytest.approx(10_000_000.0, abs=1.0), "매매가 있어야 비교가 뜻이 있다"
        pd.testing.assert_series_equal(equity_ab["equity"], equity_ba["equity"], rtol=1e-12)

    def test_same_path_different_ma_window_no_collision(self, tmp_path: Path, create_csv_file) -> None:
        """
        목적: 동일 signal_data_path + 다른 ma_window 슬롯이 각자 올바른 MA 컬럼 사용 검증.

        Given: 두 슬롯이 같은 qqq_path를 signal 소스로 공유하되
               슬롯 A는 ma_window=5, 슬롯 B는 ma_window=10 사용
        When:  run_portfolio_backtest() 실행
        Then:  예외 없이 완료, 각 슬롯이 자기 MA 컬럼(ma_5 / ma_10)을 사용
        """
        # Given: 두 슬롯 모두 같은 CSV를 signal 소스로 사용하되 ma_window가 다름
        stock_df = make_rising_stock_df(n_rows=30)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)

        config = PortfolioConfig(
            experiment_name="test_cache_collision",
            display_name="Test Cache Collision",
            asset_slots=(
                AssetSlotConfig(
                    asset_id="slot_a",
                    signal_data_path=qqq_path,
                    trade_data_path=qqq_path,
                    target_weight=0.50,
                    ma_window=5,  # ma_5 컬럼
                ),
                AssetSlotConfig(
                    asset_id="slot_b",
                    signal_data_path=qqq_path,  # 동일 경로
                    trade_data_path=qqq_path,
                    target_weight=0.50,
                    ma_window=10,  # ma_10 컬럼
                ),
            ),
            total_capital=10_000_000.0,
            result_dir=tmp_path,
        )

        # When & Then: 예외 없이 실행 완료해야 함
        result = run_portfolio_backtest(config)
        assert result is not None, "두 슬롯이 자기 MA 컬럼으로 정상 실행되어야 함"
        assert isinstance(result.equity_df, pd.DataFrame)
        assert len(result.equity_df) > 0


# ============================================================================
# 자산별 실현/미실현 손익 컬럼 계약 테스트
# ============================================================================


class TestAssetPnlColumns:
    """equity_df의 자산별 realized_pnl / unrealized_pnl 컬럼 계약 테스트."""

    def test_pnl_columns_exist(self, tmp_path: Path, create_csv_file):
        """
        목적: equity_df에 자산별 _realized_pnl, _unrealized_pnl 컬럼이 존재함을 검증.

        Given: GLD 100% 단일 자산 포트폴리오
        When:  run_portfolio_backtest() 실행
        Then:  gld_realized_pnl, gld_unrealized_pnl 컬럼 존재
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then
        assert "gld_realized_pnl" in result.equity_df.columns
        assert "gld_unrealized_pnl" in result.equity_df.columns

    def test_pnl_zero_before_any_trade(self, tmp_path: Path, create_csv_file):
        """
        목적: 거래 발생 전 realized_pnl과 unrealized_pnl 모두 0임을 검증.

        Given: GLD 100% 포트폴리오, 초기 MA 워밍업 구간
        When:  run_portfolio_backtest() 실행
        Then:  첫 행에서 realized_pnl = 0, unrealized_pnl = 0
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then: 첫 행은 아직 거래 발생 전
        first_row = result.equity_df.iloc[0]
        assert first_row["gld_realized_pnl"] == pytest.approx(0.0, abs=0.01)
        assert first_row["gld_unrealized_pnl"] == pytest.approx(0.0, abs=0.01)

    def test_realized_pnl_persists_after_sell(self, tmp_path: Path, create_csv_file):
        """
        목적: 매도 후 realized_pnl이 유지되고 unrealized_pnl이 0이 됨을 검증.

        Given: QQQ+TQQQ 50/50 포트폴리오, buy -> sell 시그널 전환
        When:  run_portfolio_backtest() 실행
        Then:  매도 후 realized_pnl != 0 (거래 발생), unrealized_pnl = 0 (포지션 없음)
        """
        # Given
        stock_df = make_rise_then_fall_stock_df(n_rows=60)
        qqq_path = create_csv_file("QQQ_max.csv", stock_df)
        tqqq_path = create_csv_file("TQQQ_synthetic_max.csv", stock_df)

        config = make_portfolio_config(
            asset_paths={
                "qqq": (qqq_path, qqq_path),
                "tqqq": (qqq_path, tqqq_path),
            },
            result_dir=tmp_path,
            target_weights={"qqq": 0.50, "tqqq": 0.50},
            ma_window=5,
            hold_days=0,
        )

        # When
        result = run_portfolio_backtest(config)

        # Then: 마지막 행 (매도 후 상태)
        last_row = result.equity_df.iloc[-1]
        # value = 0이면 포지션 없음 → unrealized_pnl = 0
        if last_row["qqq_value"] == pytest.approx(0.0, abs=0.01):
            assert last_row["qqq_unrealized_pnl"] == pytest.approx(0.0, abs=0.01), (
                "포지션 없으면 unrealized_pnl = 0이어야 함"
            )
            # 거래가 있었으므로 realized_pnl은 0이 아님
            assert last_row["qqq_realized_pnl"] != pytest.approx(0.0, abs=0.01), "매도 후 realized_pnl이 유지되어야 함"

    def test_total_contribution_equals_realized_plus_unrealized(self, tmp_path: Path, create_csv_file):
        """
        목적: realized_pnl + unrealized_pnl이 자산의 진정한 수익 기여도임을 검증.

        Given: GLD 100% 포트폴리오, buy 시그널 발생 후 보유 중
        When:  run_portfolio_backtest() 실행
        Then:  보유 중일 때 unrealized_pnl = value - (avg_price * shares)
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )

        # When
        result = run_portfolio_backtest(config)
        equity_df = result.equity_df

        # Then: 보유 중인 행에서 unrealized = value - cost_basis
        holding_rows = equity_df[equity_df["gld_shares"] > 0]
        if len(holding_rows) > 0:
            row = holding_rows.iloc[-1]
            cost_basis = row["gld_avg_price"] * row["gld_shares"]
            expected_unrealized = row["gld_value"] - cost_basis
            assert row["gld_unrealized_pnl"] == pytest.approx(expected_unrealized, abs=1.0)


class TestPortfolioContributionColumn:
    """포트폴리오 엔진이 equity_df에 자산별 기여 손익 컬럼({asset_id}_contribution)을 넣는지 검증."""

    def test_contribution_column_equals_realized_plus_unrealized(self, tmp_path: Path, create_csv_file):
        """
        목적: equity_df의 {asset_id}_contribution 컬럼이 realized_pnl + unrealized_pnl과 일치함을 검증.

        Given: GLD 단일 자산 포트폴리오
        When:  run_portfolio_backtest 실행
        Then:  모든 행에서 gld_contribution == gld_realized_pnl + gld_unrealized_pnl
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )

        # When
        result = run_portfolio_backtest(config)
        equity_df = result.equity_df

        # Then
        assert "gld_contribution" in equity_df.columns
        for _, row in equity_df.iterrows():
            expected = row["gld_realized_pnl"] + row["gld_unrealized_pnl"]
            assert row["gld_contribution"] == pytest.approx(expected, abs=1e-9)


class TestParamsJson:
    """결과의 params_json(summary.json 의 portfolio_config)이 설정 전체를 담는지 검증."""

    def test_params_json_holds_every_config_field_as_plain_json(self, tmp_path: Path, create_csv_file):
        """
        목적: params_json 이 설정의 모든 칸을 json 이 그대로 쓸 수 있는 값으로 담음을 검증 —
              칸을 손으로 골라 옮기면 새로 생긴 칸(min_start_date)이 결과 파일에서 빠진다.

        Given: min_start_date 가 있는 슬롯 하나짜리 설정
        When:  run_portfolio_backtest 실행
        Then:  설정의 칸 이름이 모두 있고, 경로 · 날짜는 문자열이며(변환 함수 없이 json.dumps 성공),
               리밸런싱 규칙 두 칸이 함께 있다
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = replace(
            make_portfolio_config(
                asset_paths={"gld": (gld_path, gld_path)},
                result_dir=tmp_path,
                target_weights={"gld": 1.0},
                ma_window=5,
            ),
            min_start_date=date(2024, 1, 2),
        )

        # When
        params = run_portfolio_backtest(config).params_json

        # Then
        json.dumps(params)
        assert {f.name for f in fields(PortfolioConfig)} <= set(params)
        assert params["min_start_date"] == "2024-01-02"
        assert params["result_dir"] == str(tmp_path)
        assert params["asset_slots"][0]["trade_data_path"] == str(gld_path)
        assert params["asset_slots"][0]["ma_window"] == 5
        assert params["rebalance_check_day"] == "last_trading_day_of_month"
        assert params["rebalance_threshold_rate"] == DEFAULT_REBALANCE_POLICY.threshold_rate


class TestRunWithStartCheck:
    """설정이 시작일을 정한 실험은 그날 시작하거나 멈춘다 — 엔진의 start_date 는 하한이라 조용히 늦게 시작할 수 있다."""

    def test_starts_on_requested_date(self, tmp_path: Path, create_csv_file):
        """
        목적: 데이터가 있는 날을 주면 그날 시작한 결과를 돌려준다.

        Given: GLD 단일 자산 설정, 시작일 = 이동평균 워밍업이 끝난 첫날
        When:  run_with_start_check 실행
        Then:  자본 곡선의 첫 날짜가 그날이다
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )
        start = compute_portfolio_effective_start_date(config)

        # When
        result = run_with_start_check(config, start)

        # Then
        assert result.equity_df[COL_DATE].iloc[0] == start

    def test_rejects_start_inside_warmup(self, tmp_path: Path, create_csv_file):
        """
        목적: 이동평균 워밍업 안의 날을 주면 실제 시작이 늦어지므로 멈춘다.

        Given: GLD 단일 자산 설정(이동평균 5일), 시작일 = 시세 첫날
        When:  run_with_start_check 실행
        Then:  ValueError (실제 시작일이 다르다)
        """
        # Given
        stock_df = make_rising_stock_df(n_rows=30)
        gld_path = create_csv_file("GLD_max.csv", stock_df)
        config = make_portfolio_config(
            asset_paths={"gld": (gld_path, gld_path)},
            result_dir=tmp_path,
            target_weights={"gld": 1.0},
            ma_window=5,
        )
        first_day = stock_df[COL_DATE].iloc[0]

        # When / Then
        with pytest.raises(ValueError, match="실제 시작일"):
            run_with_start_check(config, first_day)


class TestPlannedStartDates:
    """러너가 실험마다 시작할 날 — 설정의 min_start_date, 없으면 그런 실험들이 함께 시작하는 날
    (그 실험들의 데이터 시작일 중 가장 늦은 날 이후, 그 실험들 모두의 거래일인 첫날 — docs/research/백테스트_기간_연장.md 결정 10)."""

    @staticmethod
    def _configs(tmp_path: Path, pinned: dict[str, date | None]) -> list[PortfolioConfig]:
        base = make_portfolio_config(asset_paths={"spy": (tmp_path / "s.csv", tmp_path / "s.csv")}, result_dir=tmp_path)
        return [replace(base, experiment_name=name, min_start_date=pin) for name, pin in pinned.items()]

    def test_unpinned_experiments_share_latest_data_start(self, tmp_path: Path):
        """
        목적: 시작일을 정하지 않은 실험은 모두 그 실험들의 데이터 시작일 중 가장 늦은 날에 시작한다

        Given: 시작일 없는 실험 셋 (평일 거래일, 데이터 시작 1985-10-01 · 1986-07-16 · 1986-03-03)
        When:  planned_start_dates
        Then:  셋 모두 1986-07-16
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "b": None, "c": None})
        end = date(1986, 12, 31)
        trading = {
            "a": weekdays(date(1985, 10, 1), end),
            "b": weekdays(date(1986, 7, 16), end),
            "c": weekdays(date(1986, 3, 3), end),
        }

        # When
        planned = planned_start_dates(configs, trading)

        # Then
        assert planned == {"a": date(1986, 7, 16), "b": date(1986, 7, 16), "c": date(1986, 7, 16)}

    def test_shared_start_moves_to_first_day_common_to_all(self, tmp_path: Path):
        """
        목적: 가장 늦은 데이터 시작일이 어느 실험의 거래일이 아니면 그 뒤 모두의 거래일인 첫날에 함께 시작한다 —
              그날로 돌리면 그 실험만 다음 날 시작해 같은 기간 비교가 깨진다 (금 합성에는 미국 거래일 110일이 없다)

        Given: 7월 평일 거래일 실험 a, 7/16 · 7/17 이 빠진 b, 7/16 에 데이터가 시작하는 c
        When:  planned_start_dates
        Then:  셋 모두 1986-07-18 (7/16 은 b 에 없고 7/17 도 b 에 없음)
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "b": None, "c": None})
        july = weekdays(date(1986, 7, 1), date(1986, 7, 31))
        trading = {
            "a": july,
            "b": [d for d in july if d not in (date(1986, 7, 16), date(1986, 7, 17))],
            "c": [d for d in july if d >= date(1986, 7, 16)],
        }

        # When
        planned = planned_start_dates(configs, trading)

        # Then
        assert planned == {"a": date(1986, 7, 18), "b": date(1986, 7, 18), "c": date(1986, 7, 18)}

    def test_no_common_day_after_latest_start_raises(self, tmp_path: Path):
        """
        목적: 가장 늦은 데이터 시작일 이후 모두의 거래일인 날이 없으면 날을 정하지 않고 멈춘다 (경계)

        Given: 1월에 끝나는 실험 a, 2월에 시작하는 실험 b
        When:  planned_start_dates
        Then:  ValueError (함께 시작할 날 없음)
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "b": None})
        trading = {
            "a": weekdays(date(1990, 1, 1), date(1990, 1, 31)),
            "b": weekdays(date(1990, 2, 1), date(1990, 2, 28)),
        }

        # When / Then
        with pytest.raises(ValueError, match="함께 시작할 날"):
            planned_start_dates(configs, trading)

    def test_pinned_experiment_keeps_its_date_and_is_left_out(self, tmp_path: Path):
        """
        목적: 시작일을 정한 실험은 그날 시작하고, 데이터가 더 늦게 시작해도 다른 실험의 날을 끌어올리지 않는다

        Given: 시작일 없는 실험 둘 (데이터 1985-10-01 · 1986-07-16), 시작일 2007-04-09 를 정한 실험 (데이터 2007-01-02)
        When:  planned_start_dates
        Then:  둘은 1986-07-16, 정한 실험은 2007-04-09
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "b": None, "pinned": date(2007, 4, 9)})
        end = date(2007, 12, 31)
        trading = {
            "a": weekdays(date(1985, 10, 1), end),
            "b": weekdays(date(1986, 7, 16), end),
            "pinned": weekdays(date(2007, 1, 2), end),
        }

        # When
        planned = planned_start_dates(configs, trading)

        # Then
        assert planned == {"a": date(1986, 7, 16), "b": date(1986, 7, 16), "pinned": date(2007, 4, 9)}

    @pytest.mark.parametrize(
        "pin",
        [date(2007, 4, 7), date(2006, 12, 1)],
        ids=["not_trading_day", "before_data_start"],
    )
    def test_pinned_date_not_trading_day_raises(self, tmp_path: Path, pin: date):
        """
        목적: 시작일을 정한 실험의 그날이 그 실험의 거래일이 아니면 어느 실험도 돌리기 전에 멈춘다 —
              엔진의 시작일은 하한이라 그대로 돌리면 조용히 늦게 시작한다

        Given: 평일 거래일(데이터 2007-01-02 ~)에 시작일을 토요일 2007-04-07 · 데이터 전 2006-12-01 로 정한 실험
        When:  planned_start_dates
        Then:  ValueError (실험 이름)
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "pinned": pin})
        trading = {
            "a": weekdays(date(2006, 1, 2), date(2007, 12, 31)),
            "pinned": weekdays(date(2007, 1, 2), date(2007, 12, 31)),
        }

        # When / Then
        with pytest.raises(ValueError, match="pinned"):
            planned_start_dates(configs, trading)

    def test_all_pinned(self, tmp_path: Path):
        """
        목적: 모든 실험이 시작일을 정했으면 함께 시작할 날 없이 각자 그날이다 (경계)

        Given: 시작일을 정한 실험 둘
        When:  planned_start_dates
        Then:  각자 정한 날
        """
        # Given
        configs = self._configs(tmp_path, {"a": date(2000, 1, 3), "b": date(2001, 1, 2)})
        trading = {name: weekdays(date(1990, 1, 2), date(2001, 12, 31)) for name in ("a", "b")}

        # When
        planned = planned_start_dates(configs, trading)

        # Then
        assert planned == {"a": date(2000, 1, 3), "b": date(2001, 1, 2)}

    def test_missing_trading_dates_raises(self, tmp_path: Path):
        """
        목적: 어느 실험의 거래일을 빠뜨리면 그 실험을 빼고 날을 정하지 않고 멈춘다

        Given: 시작일 없는 실험 둘 중 하나만 거래일이 있음
        When:  planned_start_dates
        Then:  ValueError (빠진 실험 이름)
        """
        # Given
        configs = self._configs(tmp_path, {"a": None, "b": None})

        # When / Then
        with pytest.raises(ValueError, match="b"):
            planned_start_dates(configs, {"a": weekdays(date(1990, 1, 2), date(1990, 1, 31))})


class TestPlanRunStartDates:
    """이번에 돌릴 실험의 시작할 날 — 등록 실험 전부로 날을 정하고, 돌리지 않는 실험의 저장 결과가 지금 정한 기간인지 대조한다
    (다르면 결과 폴더에 기간이 다른 결과가 섞인다)."""

    END = date(1986, 12, 31)

    @staticmethod
    def _config(tmp_path: Path, name: str, saved: tuple[str, str] | str | None = None) -> PortfolioConfig:
        result_dir = tmp_path / name
        if saved is not None:
            result_dir.mkdir()
            if isinstance(saved, str):
                text = saved
            else:
                text = json.dumps({KEY_PORTFOLIO_SUMMARY: {KEY_START_DATE: saved[0], KEY_END_DATE: saved[1]}})
            (result_dir / SUMMARY_FILENAME).write_text(text, encoding="utf-8")
        base = make_portfolio_config(
            asset_paths={"spy": (tmp_path / "s.csv", tmp_path / "s.csv")}, result_dir=result_dir
        )
        return replace(base, experiment_name=name)

    def _trading(self, starts: dict[str, date]) -> dict[str, list[date]]:
        return {name: weekdays(start, self.END) for name, start in starts.items()}

    def test_single_target_starts_on_date_of_all_registered(self, tmp_path: Path):
        """
        목적: 하나만 돌려도 등록 실험 전부로 정한 날에 시작한다 — 그 실험의 데이터 시작일로 시작하면 전체 실행과 기간이 갈린다

        Given: 데이터 1985-10-01 에 시작하는 실험 a, 1986-07-16 에 시작하는 실험 b (저장 결과 없음)
        When:  a 만 돌릴 실험으로 plan_run_start_dates
        Then:  {"a": 1986-07-16}
        """
        # Given
        registered = [self._config(tmp_path, "a"), self._config(tmp_path, "b")]
        trading = self._trading({"a": date(1985, 10, 1), "b": date(1986, 7, 16)})

        # When
        planned = plan_run_start_dates(registered, registered[:1], trading)

        # Then
        assert planned == {"a": date(1986, 7, 16)}

    def test_matching_or_missing_saved_results_pass(self, tmp_path: Path):
        """
        목적: 돌리지 않는 실험의 저장 결과가 지금 정한 기간이거나 저장 결과가 없으면 통과한다 (없는 실험은 대시보드에도 없다)

        Given: 돌릴 실험 a, 1986-07-16 ~ 1986-12-31 로 저장된 b, 저장 결과가 없는 c (거래일은 셋 다 그 기간)
        When:  a 만 돌릴 실험으로 plan_run_start_dates
        Then:  {"a": 1986-07-16}
        """
        # Given
        registered = [
            self._config(tmp_path, "a"),
            self._config(tmp_path, "b", ("1986-07-16", "1986-12-31")),
            self._config(tmp_path, "c"),
        ]
        trading = self._trading({"a": date(1986, 7, 16), "b": date(1986, 7, 16), "c": date(1986, 7, 16)})

        # When
        planned = plan_run_start_dates(registered, registered[:1], trading)

        # Then
        assert planned == {"a": date(1986, 7, 16)}

    @pytest.mark.parametrize(
        "saved",
        [("1986-07-16", "1986-12-31"), ("1986-07-21", "1986-11-28")],
        ids=["start_moved", "end_extended"],
    )
    def test_mismatching_saved_period_raises(self, tmp_path: Path, saved: tuple[str, str]):
        """
        목적: 돌리지 않는 실험의 저장 기간이 지금 정한 기간과 다르면 아무것도 쓰기 전에 멈춘다 — 늦게 시작하는 실험을 등록해
              함께 시작할 날이 옮겨가거나(시작일), 새 시세로 끝날이 늘었는데(끝날) 일부만 돌리면 나머지가 옛 기간으로 남는다

        Given: 돌릴 실험 a 와 데이터가 1986-07-21 에 시작하는 실험 c(함께 시작할 날 1986-07-21, 끝날 1986-12-31),
               저장된 기간이 그와 다른 b — 시작일만 다름 · 끝날만 다름
        When:  a 만 돌릴 실험으로 plan_run_start_dates
        Then:  ValueError (b · 저장 기간 · 전체 실행 안내)
        """
        # Given
        registered = [
            self._config(tmp_path, "a"),
            self._config(tmp_path, "b", saved),
            self._config(tmp_path, "c"),
        ]
        trading = self._trading({"a": date(1986, 7, 16), "b": date(1986, 7, 16), "c": date(1986, 7, 21)})

        # When / Then
        with pytest.raises(
            ValueError, match=rf"b\(저장 {saved[0]} ~ {saved[1]}, 지금 1986-07-21 ~ 1986-12-31\).*--experiment 없이"
        ):
            plan_run_start_dates(registered, registered[:1], trading)

    def test_unreadable_saved_result_raises(self, tmp_path: Path):
        """
        목적: 돌리지 않는 실험의 저장 결과를 읽을 수 없으면(쓰다 끊김 · 옛 형식) 그 파일과 할 일을 알리며 멈춘다

        Given: 돌릴 실험 a, summary.json 이 「{」 로 끊긴 b
        When:  a 만 돌릴 실험으로 plan_run_start_dates
        Then:  ValueError (읽을 수 없음 · 전체 실행 안내)
        """
        # Given
        registered = [self._config(tmp_path, "a"), self._config(tmp_path, "b", "{")]
        trading = self._trading({"a": date(1986, 7, 16), "b": date(1986, 7, 16)})

        # When / Then
        with pytest.raises(ValueError, match="읽을 수 없습니다.*--experiment 없이"):
            plan_run_start_dates(registered, registered[:1], trading)

    def test_running_all_skips_saved_check(self, tmp_path: Path):
        """
        목적: 전체를 돌리면 대조할 실험이 없다 — 저장 결과가 옛 기간이어도 이번 실행이 모두 덮어쓴다 (경계)

        Given: 옛 기간으로 저장된 a · b, 둘 다 돌릴 실험
        When:  plan_run_start_dates
        Then:  둘 다 1986-07-16
        """
        # Given
        registered = [
            self._config(tmp_path, "a", ("1985-10-01", "1986-10-31")),
            self._config(tmp_path, "b", ("1985-10-01", "1986-10-31")),
        ]
        trading = self._trading({"a": date(1986, 7, 16), "b": date(1986, 7, 16)})

        # When
        planned = plan_run_start_dates(registered, registered, trading)

        # Then
        assert planned == {"a": date(1986, 7, 16), "b": date(1986, 7, 16)}

    def test_unregistered_target_raises(self, tmp_path: Path):
        """
        목적: 등록되지 않은 실험은 돌릴 날을 정하지 않고 멈춘다 — 등록 실험으로 정한 날과 견줄 수 없다

        Given: 등록 실험 a, 등록되지 않은 실험 x
        When:  x 를 돌릴 실험으로 plan_run_start_dates
        Then:  ValueError (x)
        """
        # Given
        registered = [self._config(tmp_path, "a")]
        trading = self._trading({"a": date(1986, 7, 16)})

        # When / Then
        with pytest.raises(ValueError, match="x"):
            plan_run_start_dates(registered, [self._config(tmp_path, "x")], trading)
