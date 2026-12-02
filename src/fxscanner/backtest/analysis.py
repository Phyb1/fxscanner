from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from fxscanner.backtest.engine import Trade
from fxscanner.backtest.stats import Stats, compute_stats

SESSIONS = (
    ("Asia 00-07", 0, 7),
    ("London 07-12", 7, 12),
    ("Overlap 12-16", 12, 16),
    ("NY 16-21", 16, 21),
    ("Late 21-24", 21, 24),
)
SECONDS_PER_MONTH = 30.44 * 86400


@dataclass(frozen=True)
class Group:
    label: str
    stats: Stats
    avg_stop: float = 0.0  # mean stop distance in pips, to expose stop-size confounds


def bootstrap_ci(
    results: Sequence[float], n_boot: int = 2000, level: float = 0.95, seed: int = 1
) -> tuple[float, float] | None:
    """Interval for the mean R by resampling trades. Deterministic for a given seed."""
    k = len(results)
    if k < 2:
        return None
    rnd = random.Random(seed)
    means = sorted(sum(rnd.choices(results, k=k)) / k for _ in range(n_boot))
    low = means[int((1 - level) / 2 * n_boot)]
    high = means[int((1 + level) / 2 * n_boot) - 1]
    return low, high


def split_halves(trades: Sequence[Trade]) -> tuple[list[Trade], list[Trade]]:
    """Trades before and after the midpoint of the traded period (by time, not by count)."""
    if not trades:
        return [], []
    ordered = sorted(trades, key=lambda t: t.entry_time)
    midpoint = (ordered[0].entry_time + ordered[-1].entry_time) / 2
    return (
        [t for t in ordered if t.entry_time < midpoint],
        [t for t in ordered if t.entry_time >= midpoint],
    )


def holdout_cutoff(last_time: int, months: float) -> int:
    return last_time - int(months * SECONDS_PER_MONTH)


def partition_holdout(trades: Sequence[Trade], cutoff: int) -> tuple[list[Trade], list[Trade]]:
    """(development trades, locked holdout trades)."""
    return (
        [t for t in trades if t.entry_time < cutoff],
        [t for t in trades if t.entry_time >= cutoff],
    )


def session_of(epoch: int) -> str:
    hour = datetime.fromtimestamp(epoch, UTC).hour
    return next(name for name, low, high in SESSIONS if low <= hour < high)


def group_by(
    trades: Sequence[Trade], key: Callable[[Trade], str], order: Sequence[str]
) -> list[Group]:
    groups = []
    for label in order:
        part = [t for t in sorted(trades, key=lambda t: t.exit_time) if key(t) == label]
        if part:
            groups.append(Group(label, compute_stats([t.r for t in part]), mean_stop(part)))
    return groups


def risk_buckets(trades: Sequence[Trade], parts: int = 4) -> list[Group]:
    """Groups of roughly equal size, ordered by stop distance."""
    ordered = sorted(trades, key=lambda t: t.risk_pips)
    if len(ordered) < parts:
        return []
    size, extra = divmod(len(ordered), parts)
    groups, start = [], 0
    for i in range(parts):
        end = start + size + (1 if i < extra else 0)
        chunk = ordered[start:end]
        label = f"{chunk[0].risk_pips:.0f}-{chunk[-1].risk_pips:.0f} pips"
        groups.append(Group(label, compute_stats([t.r for t in chunk]), mean_stop(chunk)))
        start = end
    return groups


def mean_stop(trades: Sequence[Trade]) -> float:
    return sum(t.risk_pips for t in trades) / len(trades) if trades else 0.0


def average_cost_r(trades: Sequence[Trade]) -> float:
    return sum(t.cost_r for t in trades) / len(trades) if trades else 0.0
