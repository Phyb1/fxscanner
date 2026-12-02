from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import bullish_engulfing_ltf, uptrend_htf

from fxscanner.backtest.analysis import (
    average_cost_r,
    bootstrap_ci,
    group_by,
    holdout_cutoff,
    partition_holdout,
    risk_buckets,
    session_of,
    split_halves,
)
from fxscanner.backtest.data import find_gaps, htf_for_segment, split_at_gaps
from fxscanner.backtest.engine import (
    CostModel,
    Trade,
    run_backtest,
    run_backtest_segmented,
    simulate_trade,
)
from fxscanner.backtest.experiments import count_variants, log_run, times_revealed
from fxscanner.backtest.report import compose_report, format_diagnostics
from fxscanner.config import BacktestConfig, ConfigError, StrategyConfig
from fxscanner.models import Candle, Side, Signal

DAY = 86400
H = 3600
CFG = StrategyConfig()
PIP = 0.0001


def candle(t: int) -> Candle:
    return Candle(t, 1.0, 1.1, 0.9, 1.0)


def make_trade(
    r: float,
    entry_time: int = 0,
    risk_pips: float = 30.0,
    trigger: str = "pin_bar",
    cost: float = 0.05,
) -> Trade:
    return Trade(
        "EURUSD", Side.BUY, trigger, entry_time, entry_time + H, 1.1, 1.1, 1.0, 1.2,
        r, "target" if r > 0 else "stop", 3, risk_pips, cost,
    )  # fmt: skip


# ---------- data gaps ----------


def test_weekend_is_not_a_gap_but_a_hole_is() -> None:
    series = [candle(0), candle(H), candle(H + 2 * DAY), candle(H + 12 * DAY)]
    assert find_gaps(series, 5 * DAY) == [(H + 2 * DAY, H + 12 * DAY)]
    assert find_gaps(series[:3], 5 * DAY) == []


def test_split_at_gaps_makes_contiguous_runs() -> None:
    series = [candle(0), candle(H), candle(20 * DAY), candle(20 * DAY + H)]
    runs = split_at_gaps(series, 5 * DAY)
    assert [len(r) for r in runs] == [2, 2]
    assert split_at_gaps([], 5 * DAY) == []


def test_htf_for_segment_ignores_data_before_a_hole() -> None:
    htf = [candle(0), candle(4 * H), candle(30 * DAY), candle(30 * DAY + 4 * H)]
    assert htf_for_segment(htf, 30 * DAY + 4 * H, 5 * DAY) == htf[2:]
    assert htf_for_segment(htf, 4 * H, 5 * DAY) == htf[:2]
    assert htf_for_segment(htf, -1, 5 * DAY) == []


def shifted(candles: list[Candle], seconds: int) -> list[Candle]:
    return [Candle(c.time + seconds, c.open, c.high, c.low, c.close) for c in candles]


def segment_data() -> tuple[list[Candle], list[Candle]]:
    follow = Candle(1_000_000 + 10800 + H, 1.098, 1.106, 1.0975, 1.104)
    ltf = bullish_engulfing_ltf() + [follow]
    return uptrend_htf(), ltf


def test_segmented_run_finds_the_setup_on_both_sides_of_a_hole() -> None:
    htf, ltf = segment_data()
    gap = 100 * DAY
    all_htf = htf + shifted(htf, gap)
    all_ltf = ltf + shifted(ltf, gap)
    trades = run_backtest_segmented("EURUSD", all_htf, all_ltf, CFG, PIP, CostModel())
    assert len(trades) == 2
    assert trades[0].entry_time + gap == trades[1].entry_time


def test_segmented_matches_a_plain_run_when_there_is_no_hole() -> None:
    htf, ltf = segment_data()
    plain = run_backtest("EURUSD", htf, ltf, CFG, PIP, CostModel())
    assert run_backtest_segmented("EURUSD", htf, ltf, CFG, PIP, CostModel()) == plain


def test_a_trade_never_runs_across_a_hole() -> None:
    htf, ltf = segment_data()
    entry_only = bullish_engulfing_ltf()  # no follow-up candle: trade must not borrow the next run
    later = shifted(ltf, 100 * DAY)
    trades = run_backtest_segmented(
        "EURUSD", htf + shifted(htf, 100 * DAY), entry_only + later, CFG, PIP, CostModel()
    )
    assert all(t.exit_time - t.entry_time < 10 * DAY for t in trades)


# ---------- cost accounting ----------


def test_cost_r_counts_spread_and_slippage() -> None:
    signal = Signal("EURUSD", Side.BUY, 1.1, 1.095, 1.11, 50.0, 2.0, "x", 0, 1.095, 1.096)
    costs = CostModel(spread=1 * PIP, slippage=0.5 * PIP)
    stopped = simulate_trade(signal, [Candle(1, 1.1, 1.101, 1.094, 1.095)], costs, 100)
    won = simulate_trade(signal, [Candle(1, 1.1, 1.1105, 1.1, 1.11)], costs, 100)
    assert stopped is not None and won is not None
    risk = 0.005 + 1.5 * PIP
    assert stopped.cost_r == pytest.approx(
        (1 * PIP + 2 * 0.5 * PIP) / risk
    )  # slips on entry and stop
    assert won.cost_r == pytest.approx((1 * PIP + 0.5 * PIP) / risk)
    assert stopped.risk_pips == 50.0


# ---------- analysis ----------


def test_bootstrap_is_deterministic_and_brackets_the_mean() -> None:
    results = [2.0, -1.0, -1.0, 2.0, -1.0, -1.0, 2.0, -1.0] * 10
    low, high = bootstrap_ci(results) or (0, 0)
    assert (low, high) == bootstrap_ci(results)
    mean = sum(results) / len(results)
    assert low < mean < high


def test_bootstrap_edge_cases() -> None:
    assert bootstrap_ci([1.0]) is None
    assert bootstrap_ci([0.5] * 20) == (0.5, 0.5)


def test_split_halves_uses_time_not_count() -> None:
    trades = [make_trade(1, 0), make_trade(1, 10), make_trade(1, 20), make_trade(1, 1000)]
    first, second = split_halves(trades)
    assert len(first) == 3 and len(second) == 1
    assert split_halves([]) == ([], [])


def test_holdout_partition() -> None:
    cutoff = holdout_cutoff(last_time=100 * DAY, months=1)
    assert cutoff == 100 * DAY - int(30.44 * DAY)
    trades = [make_trade(1, cutoff - 1), make_trade(1, cutoff)]
    dev, held = partition_holdout(trades, cutoff)
    assert (len(dev), len(held)) == (1, 1)


@pytest.mark.parametrize(
    ("hour", "name"),
    [(0, "Asia 00-07"), (6, "Asia 00-07"), (7, "London 07-12"), (12, "Overlap 12-16"),
     (16, "NY 16-21"), (23, "Late 21-24")],
)  # fmt: skip
def test_sessions(hour: int, name: str) -> None:
    assert session_of(5 * DAY + hour * H) == name


def test_risk_buckets_are_balanced_and_ordered() -> None:
    trades = [make_trade(1 if i % 2 else -1, risk_pips=10 + i * 5) for i in range(8)]
    groups = risk_buckets(trades)
    assert [g.stats.trades for g in groups] == [2, 2, 2, 2]
    assert groups[0].label == "10-15 pips" and groups[-1].label == "40-45 pips"
    assert risk_buckets(trades[:3]) == []


def test_group_by_keeps_requested_order_and_skips_empty() -> None:
    trades = [make_trade(1, trigger="engulfing"), make_trade(-1, trigger="pin_bar")]
    groups = group_by(trades, lambda t: t.trigger, ["pin_bar", "engulfing", "none"])
    assert [g.label for g in groups] == ["pin_bar", "engulfing"]
    assert average_cost_r(trades) == pytest.approx(0.05) and average_cost_r([]) == 0.0


def test_diagnostics_text_has_every_section() -> None:
    trades = [
        make_trade(2 if i % 3 == 0 else -1, entry_time=i * 7 * H, risk_pips=15 + i)
        for i in range(60)
    ]
    text = format_diagnostics(trades)
    for heading in ("Stability", "Confidence", "Costs", "By stop size", "By session", "By trigger"):
        assert heading in text
    assert "95% interval" in text and format_diagnostics([]) == "No trades to analyse."


# ---------- experiment log ----------


def test_variant_counting_ignores_costs_and_corrupt_lines(tmp_path: Path) -> None:
    path = tmp_path / "exp.jsonl"
    log_run(path, CFG, spread_pips=1.0, revealed_holdout=False)
    log_run(path, CFG, spread_pips=1.5, revealed_holdout=False)  # same rules, other costs
    assert count_variants(path) == 1
    log_run(path, StrategyConfig(rr=3.0), spread_pips=1.0, revealed_holdout=True)
    path.write_text(path.read_text() + "not json\n", encoding="utf-8")
    assert count_variants(path) == 2 and times_revealed(path) == 1
    assert count_variants(tmp_path / "missing.jsonl") == 0
    assert all("ts" in json.loads(line) for line in path.read_text().splitlines()[:3])


# ---------- full report ----------

TRADES = [make_trade(2 if i % 3 == 0 else -1, entry_time=i * 10 * DAY) for i in range(40)]
FIRST, LAST = 0, 400 * DAY


def report(**kw: object) -> str:
    args: dict[str, object] = dict(
        trades=TRADES, symbols=["EURUSD"], rr=2.0, first_time=FIRST, last_time=LAST,
        holdout_months=6.0, reveal_holdout=False, variants=1, reveals=0,
    )  # fmt: skip
    args.update(kw)
    return compose_report(**args)  # type: ignore[arg-type]


def test_holdout_is_locked_by_default() -> None:
    text = report()
    assert "HOLDOUT LOCKED" in text and "HOLDOUT (final" not in text
    dev_only = report(holdout_months=0.0)
    assert "LOCKED" not in dev_only
    # locked report counts only the development trades
    assert "ALL" in text and text != dev_only


def test_holdout_reveal_and_repeat_warning() -> None:
    assert "HOLDOUT (final out-of-sample test" in report(reveal_holdout=True, reveals=1)
    assert "no longer a clean test" in report(reveal_holdout=True, reveals=2)


def test_holdout_longer_than_history_is_an_error() -> None:
    with pytest.raises(ConfigError, match="longer than"):
        report(holdout_months=60.0)


def test_many_variants_trigger_the_fishing_warning() -> None:
    assert "by chance" not in report(variants=9)
    assert "by chance" in report(variants=10)


def test_backtest_config_new_fields_validated() -> None:
    assert BacktestConfig(holdout_months=12).holdout_months == 12
    with pytest.raises(ConfigError):
        BacktestConfig(holdout_months=-1)
    with pytest.raises(ConfigError):
        BacktestConfig(max_gap_days=0)
