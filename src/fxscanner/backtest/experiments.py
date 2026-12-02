from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fxscanner.config import StrategyConfig


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def log_run(path: Path, strategy: StrategyConfig, **details: Any) -> None:
    """Append one line per backtest so the number of variants you have tried is never lost."""
    entry = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "strategy": asdict(strategy)}
    entry.update(details)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def count_variants(path: Path) -> int:
    """Distinct strategy settings tried. Cost or symbol changes are not new variants."""
    return len({json.dumps(e.get("strategy"), sort_keys=True) for e in _read(path)})


def times_revealed(path: Path) -> int:
    return sum(1 for e in _read(path) if e.get("revealed_holdout") is True)
