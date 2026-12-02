from __future__ import annotations

import csv
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from fxscanner.backtest.analysis import (
    SESSIONS,
    Group,
    average_cost_r,
    bootstrap_ci,
    group_by,
    holdout_cutoff,
    mean_stop,
    partition_holdout,
    risk_buckets,
    session_of,
    split_halves,
)
from fxscanner.backtest.engine import Trade
from fxscanner.backtest.stats import Stats, compute_stats
from fxscanner.config import ConfigError
from fxscanner.models import Side

MIN_TRADES = 50


def _utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M")


def _row(label: str, s: Stats) -> str:
    pf = "n/a" if s.profit_factor is None else f"{s.profit_factor:.2f}"
    return (
        f"{label:<10}{s.trades:>7}{s.win_rate * 100:>8.0f}%{s.expectancy_r:>+10.2f}R"
        f"{s.total_r:>+9.1f}R{pf:>8}{s.max_drawdown_r:>9.1f}R"
    )


def breakeven_win_rate(rr: float) -> float:
    return 1 / (1 + rr)


def format_report(trades: Sequence[Trade], symbols: Sequence[str], rr: float, months: float) -> str:
    ordered = sorted(trades, key=lambda t: t.exit_time)
    lines = [
        f"{'':<10}{'trades':>7}{'win%':>9}{'expect.':>11}{'total':>10}{'PF':>8}{'max DD':>10}",
        "-" * 65,
    ]
    for symbol in symbols:
        lines.append(_row(symbol, compute_stats([t.r for t in ordered if t.symbol == symbol])))
    total = compute_stats([t.r for t in ordered])
    lines += ["-" * 65, _row("ALL", total), ""]
    for side in Side:
        part = [t.r for t in ordered if t.side is side]
        lines.append(f"{side.value:<5}: " + _row("", compute_stats(part)).strip())
    outcomes = {o: sum(1 for t in ordered if t.outcome == o) for o in ("target", "stop", "timeout")}
    lines.append("exits: " + ", ".join(f"{n} {o}" for o, n in outcomes.items()))
    per_month = total.trades / months if months > 0 else 0.0
    lines.append(f"frequency: {per_month:.1f} trades per month across {len(symbols)} pair(s)")
    lines.append(f"break-even win rate at {rr:g}R is {breakeven_win_rate(rr) * 100:.0f}%")
    if total.trades < MIN_TRADES:
        lines.append(
            f"WARNING: only {total.trades} trades. Fewer than {MIN_TRADES} says almost nothing "
            "about whether the method works; treat these numbers as noise."
        )
    return "\n".join(lines)


def save_trades(path: Path, trades: Sequence[Trade]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["symbol", "side", "trigger", "entry_time_utc", "exit_time_utc", "entry", "exit",
             "stop", "target", "r", "outcome", "bars", "risk_pips", "cost_r"]
        )  # fmt: skip
        for t in sorted(trades, key=lambda x: x.exit_time):
            writer.writerow(
                [t.symbol, t.side.value, t.trigger, _utc(t.entry_time), _utc(t.exit_time),
                 f"{t.entry:.5f}", f"{t.exit:.5f}", f"{t.stop:.5f}", f"{t.target:.5f}",
                 f"{t.r:.3f}", t.outcome, t.bars, f"{t.risk_pips:.1f}", f"{t.cost_r:.3f}"]
            )  # fmt: skip


def _group_row(group: Group) -> str:
    s = group.stats
    flag = "*" if s.trades < 30 else " "
    return (
        f"  {group.label:<18}{s.trades:>5}{s.win_rate * 100:>7.0f}%{s.expectancy_r:>+9.2f}R"
        f"  avg stop {group.avg_stop:>3.0f}p {flag}"
    )


def _group_block(title: str, groups: Sequence[Group]) -> list[str]:
    return [title, *(_group_row(g) for g in groups)] if groups else []


def _date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d")


def format_diagnostics(trades: Sequence[Trade]) -> str:
    """Where the results come from. For forming hypotheses, not for picking winners."""
    if not trades:
        return "No trades to analyse."
    lines = ["", "DIAGNOSTICS (every cut you act on is another variant tested)", ""]
    results = [t.r for t in sorted(trades, key=lambda t: t.exit_time)]
    mean = sum(results) / len(results)

    first, second = split_halves(trades)
    halves = []
    for label, part in (("first half", first), ("second half", second)):
        if part:
            span = f"{label} ({_date(part[0].entry_time)} on)"
            halves.append(Group(span, compute_stats([t.r for t in part]), mean_stop(part)))
    lines += _group_block("Stability (does it hold in both halves?)", halves)

    interval = bootstrap_ci(results)
    if interval is not None:
        low, high = interval
        verdict = (
            "negative even allowing for noise" if high < 0
            else "positive even allowing for noise" if low > 0
            else "includes zero: no demonstrated edge, and no demonstrated loss"
        )  # fmt: skip
        lines += [
            "",
            "Confidence",
            f"  expectancy {mean:+.2f}R, 95% interval {low:+.2f}R to {high:+.2f}R ({verdict})",
        ]

    cost = average_cost_r(trades)
    lines += [
        "",
        "Costs",
        f"  paid {cost:.3f}R per trade on average; expectancy before costs is about "
        f"{mean + cost:+.2f}R",
    ]

    for title, groups in (
        ("By stop size (small stops pay more cost per R)", risk_buckets(trades)),
        (
            "By session of the trigger candle (UTC)",
            group_by(trades, lambda t: session_of(t.entry_time), [name for name, _, _ in SESSIONS]),
        ),
        ("By trigger", group_by(trades, lambda t: t.trigger, ["pin_bar", "engulfing"])),
    ):
        block = _group_block(title, groups)
        if block:
            lines += ["", *block]
    lines += ["", "* fewer than 30 trades: treat as noise"]
    return "\n".join(lines)


def compose_report(
    trades: Sequence[Trade],
    symbols: Sequence[str],
    rr: float,
    first_time: int,
    last_time: int,
    holdout_months: float,
    reveal_holdout: bool,
    variants: int,
    reveals: int,
) -> str:
    """Full console report: development results, diagnostics, and the holdout lock."""
    cutoff = holdout_cutoff(last_time, holdout_months) if holdout_months > 0 else None
    if cutoff is not None and cutoff <= first_time:
        raise ConfigError("holdout_months is longer than the available history")
    held: list[Trade] = []
    if cutoff is None:
        dev = list(trades)
        dev_end = last_time
    else:
        dev, held = partition_holdout(trades, cutoff)
        dev_end = cutoff
    months = (dev_end - first_time) / 86400 / 30.44
    parts = [format_report(dev, symbols, rr, months), format_diagnostics(dev)]
    if cutoff is not None:
        when = _date(cutoff)
        if reveal_holdout:
            parts += [
                "",
                f"=== HOLDOUT (final out-of-sample test, from {when}) ===",
                format_report(held, symbols, rr, holdout_months),
            ]
            if reveals > 1:
                parts.append(
                    f"WARNING: the holdout has been revealed {reveals} times. "
                    "It is no longer a clean test."
                )
        else:
            parts += [
                "",
                f"HOLDOUT LOCKED: {len(held)} trades from {when} onward are hidden. Settle on "
                "your final rules using the results above, then run once with --reveal-holdout.",
            ]
    note = f"strategy variants tried so far: {variants}"
    if variants >= 10:
        note += (
            ". With this many, some will look good by chance alone; "
            "trust only what survives the holdout."
        )
    parts += ["", note]
    return "\n".join(parts)
