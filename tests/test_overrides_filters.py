from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from helpers import bullish_engulfing_ltf, uptrend_htf
from test_research import make_trade
from test_symmetry import random_market

from fxscanner.backtest.analysis import group_by, risk_buckets
from fxscanner.backtest.data import save_candles
from fxscanner.cli import main
from fxscanner.config import ConfigError, StrategyConfig, apply_overrides, load_config
from fxscanner.core.rules import evaluate

PIP = 0.0001


# ---------- min_stop_pips ----------


def test_minimum_stop_filter_rejects_small_stops_with_a_reason() -> None:
    cfg = replace(StrategyConfig(), min_stop_pips=40.0)  # the fixture's stop is 35 pips
    ev = evaluate("EURUSD", uptrend_htf(), bullish_engulfing_ltf(), cfg, PIP)
    assert ev.signal is None and "too small" in ev.note and "minimum 40" in ev.note


def test_minimum_stop_filter_passes_larger_stops() -> None:
    cfg = replace(StrategyConfig(), min_stop_pips=30.0)
    assert evaluate("EURUSD", uptrend_htf(), bullish_engulfing_ltf(), cfg, PIP).signal is not None
    assert evaluate("EURUSD", uptrend_htf(), bullish_engulfing_ltf(), StrategyConfig(), PIP).signal


@pytest.mark.parametrize("bad", [-1.0, 80.0, 90.0])
def test_minimum_stop_validation(bad: float) -> None:
    with pytest.raises(ConfigError):
        StrategyConfig(min_stop_pips=bad)


# ---------- --set overrides ----------


def test_overrides_are_coerced_by_field_type() -> None:
    out = apply_overrides(
        StrategyConfig(), ["min_stop_pips=15", "ma_filter=true", "swings=2", "htf=D1"]
    )
    assert (out.min_stop_pips, out.ma_filter, out.swings, out.htf) == (15.0, True, 2, "D1")
    assert apply_overrides(StrategyConfig(), []) == StrategyConfig()


@pytest.mark.parametrize("bad", ["nonsense=1", "min_stop_pips", "swings=two", "ma_filter=maybe"])
def test_bad_overrides_are_clear_errors(bad: str) -> None:
    with pytest.raises(ConfigError):
        apply_overrides(StrategyConfig(), [bad])


def test_override_is_still_validated() -> None:
    with pytest.raises(ConfigError):
        apply_overrides(StrategyConfig(), ["rr=0"])


# ---------- friendly config errors ----------


def write_config(text: str) -> Path:
    path = Path("c.toml")
    path.write_text(text, encoding="utf-8")
    return path


def test_misplaced_key_names_the_section_and_the_key() -> None:
    path = write_config('symbols=["EURUSD"]\n[brokers.justtrade]\nserver="s"\nmax_gap_days = 5\n')
    with pytest.raises(ConfigError) as err:
        load_config(path)
    message = str(err.value)
    assert "'max_gap_days'" in message and "[brokers.justtrade]" in message
    assert "server" in message  # lists what is valid there


def test_unknown_strategy_key_and_top_level_key() -> None:
    with pytest.raises(ConfigError, match=r"\[strategy\]"):
        load_config(write_config('symbols=["EURUSD"]\n[strategy]\nrr_typo = 2\n'))
    with pytest.raises(ConfigError, match="top-level"):
        load_config(write_config('symbols=["EURUSD"]\nholdout_months = 12\n'))


def test_example_config_still_loads_with_new_checks() -> None:
    root = Path(__file__).resolve().parent.parent
    cfg = load_config(root / "config.example.toml")
    assert cfg.backtest.holdout_months == 12 and cfg.strategy.min_stop_pips == 0.0


# ---------- diagnostics expose stop size ----------


def test_groups_carry_average_stop() -> None:
    trades = [
        make_trade(1, risk_pips=10, trigger="engulfing"),
        make_trade(-1, risk_pips=30, trigger="pin_bar"),
        make_trade(-1, risk_pips=20, trigger="pin_bar"),
    ]
    groups = group_by(trades, lambda t: t.trigger, ["pin_bar", "engulfing"])
    assert [round(g.avg_stop) for g in groups] == [25, 10]
    assert [
        g.avg_stop for g in risk_buckets([make_trade(1, risk_pips=10 + i) for i in range(4)], 2)
    ] == [10.5, 12.5]


# ---------- whole command, end to end, offline ----------


def seed_cache(symbol: str = "EURUSD") -> None:
    h4, h1 = random_market(3, 4000)
    save_candles(Path("data") / f"{symbol}_H4.csv", h4)
    save_candles(Path("data") / f"{symbol}_H1.csv", h1)


CONFIG = """symbols = ["EURUSD"]
[strategy]
[backtest]
holdout_months = 3
"""


def test_backtest_command_runs_and_counts_variants(capsys: pytest.CaptureFixture[str]) -> None:
    seed_cache()
    config = str(write_config(CONFIG))
    base = ["backtest", "--offline", "--config", config, "--spread", "1.0"]
    assert main(base) == 0
    first = capsys.readouterr().out
    assert "DIAGNOSTICS" in first and "avg stop" in first and "HOLDOUT LOCKED" in first
    assert "variants tried so far: 1" in first
    assert main([*base, "--set", "min_stop_pips=15"]) == 0
    assert "variants tried so far: 2" in capsys.readouterr().out
    assert main([*base, "--spread", "1.5"]) == 0  # same rules, other costs: not a new variant
    assert "variants tried so far: 2" in capsys.readouterr().out


def test_backtest_command_reveals_holdout_only_on_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_cache()
    config = str(write_config(CONFIG))
    args = ["backtest", "--offline", "--config", config, "--spread", "1.0"]
    main(args)
    assert "HOLDOUT (final" not in capsys.readouterr().out
    main([*args, "--reveal-holdout"])
    assert "HOLDOUT (final out-of-sample" in capsys.readouterr().out


def test_backtest_command_reports_bad_override_cleanly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_cache()
    config = str(write_config(CONFIG))
    code = main(["backtest", "--offline", "--config", config, "--set", "bogus=1"])
    assert code == 1 and "Valid keys" in capsys.readouterr().err
