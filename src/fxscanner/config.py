from __future__ import annotations

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from fxscanner.env import read_env

TIMEFRAMES = ("M5", "M15", "M30", "H1", "H4", "D1")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class StrategyConfig:
    htf: str = "H4"
    ltf: str = "H1"
    pivot_n: int = 2
    swings: int = 3
    ma_filter: bool = False
    ma_period: int = 50
    ma_slope_lookback: int = 5
    atr_period: int = 14
    zone_atr_mult: float = 0.5
    min_touches: int = 2
    max_zones: int = 3
    zone_lookback: int = 300
    stop_buffer_pips: float = 2.0
    rr: float = 2.0
    max_stop_pips: float = 80.0
    min_stop_pips: float = 0.0  # skip setups whose stop is smaller; costs are fixed in pips
    pin_wick_ratio: float = 2.0

    def __post_init__(self) -> None:
        for tf in (self.htf, self.ltf):
            if tf not in TIMEFRAMES:
                raise ConfigError(f"unknown timeframe {tf!r}; use one of {TIMEFRAMES}")
        if self.pivot_n < 1 or self.swings < 2 or self.min_touches < 1:
            raise ConfigError("pivot_n>=1, swings>=2, min_touches>=1 required")
        if self.rr <= 0 or self.zone_atr_mult <= 0 or self.max_stop_pips <= 0:
            raise ConfigError("rr, zone_atr_mult and max_stop_pips must be positive")
        if not 0 <= self.min_stop_pips < self.max_stop_pips:
            raise ConfigError("min_stop_pips must be >= 0 and below max_stop_pips")


@dataclass(frozen=True)
class RiskConfig:
    balance: float = 1000.0
    risk_pct: float = 1.0
    pip_value_per_lot: float = 10.0
    lot_step: float = 0.01
    min_lot: float = 0.01
    max_lot: float = 100.0


@dataclass(frozen=True)
class BrokerProfile:
    """Everything broker-specific lives here, never in code."""

    name: str
    server: str
    login_env: str = "FX_MT5_LOGIN"
    password_env: str = "FX_MT5_PASSWORD"
    terminal_path: str | None = None
    symbol_suffix: str = ""
    symbol_map: dict[str, str] = field(default_factory=dict)
    # "auto" detects the broker's server time zone from a live tick; the fallback is
    # used when detection is impossible (e.g. market closed at the weekend).
    server_utc_offset_hours: int | str = "auto"
    offset_fallback_hours: int = 0
    timeout_ms: int = 60000
    # attach = true: use the account the MT5 terminal is already logged in to; no password needed.
    attach: bool = False

    def __post_init__(self) -> None:
        value = self.server_utc_offset_hours
        if isinstance(value, str) and value != "auto":
            raise ConfigError('server_utc_offset_hours must be a whole number or "auto"')

    def broker_symbol(self, symbol: str) -> str:
        return self.symbol_map.get(symbol, symbol + self.symbol_suffix)

    def credentials(self) -> tuple[int, str]:
        login = read_env(self.login_env)
        password = read_env(self.password_env)
        if not login or not password:
            raise ConfigError(
                f"set {self.login_env} and {self.password_env} in .env or the environment "
                f"for broker {self.name!r}"
            )
        try:
            return int(login), password
        except ValueError as exc:
            raise ConfigError(f"{self.login_env} must be a number") from exc


@dataclass(frozen=True)
class HubConfig:
    """Where to deliver signals. The shared secret is read from the environment."""

    base_url: str
    secret_env: str = "FX_HUB_SECRET"
    source: str = "scanner"
    outbox_file: Path = Path("hub_outbox.json")

    def __post_init__(self) -> None:
        object.__setattr__(self, "outbox_file", Path(self.outbox_file))

    def secret(self) -> str:
        value = read_env(self.secret_env)
        if not value:
            raise ConfigError(
                f"set {self.secret_env} (hub shared secret) in .env or the environment"
            )
        return value


@dataclass(frozen=True)
class BacktestConfig:
    years: float = 2.0
    slippage_pips: float = 0.5
    spread_pips: float | None = None  # None = read the live spread from MT5
    default_spread_pips: float = 1.0  # used offline when spread_pips is not set
    max_hold_bars: int = 100
    data_dir: Path = Path("data")
    trades_file: Path = Path("backtest_trades.csv")
    experiments_file: Path = Path("experiments.jsonl")
    max_gap_days: float = 5.0  # a hole longer than this splits the data into separate runs
    holdout_months: float = 0.0  # newest N months are hidden until --reveal-holdout

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_dir", Path(self.data_dir))
        object.__setattr__(self, "trades_file", Path(self.trades_file))
        object.__setattr__(self, "experiments_file", Path(self.experiments_file))
        if self.years <= 0 or self.max_hold_bars < 1 or self.slippage_pips < 0:
            raise ConfigError("backtest: years>0, max_hold_bars>=1, slippage_pips>=0 required")
        if self.max_gap_days <= 0 or self.holdout_months < 0:
            raise ConfigError("backtest: max_gap_days>0 and holdout_months>=0 required")


@dataclass(frozen=True)
class AppConfig:
    symbols: tuple[str, ...]
    strategy: StrategyConfig
    risk: RiskConfig
    brokers: dict[str, BrokerProfile]
    state_file: Path
    hub: HubConfig | None = None
    backtest: BacktestConfig = field(default_factory=BacktestConfig)


TOP_LEVEL_KEYS = {"symbols", "state_file", "strategy", "risk", "brokers", "hub", "backtest"}
SECTION_HINT = "each setting must sit under the [section] header it belongs to"


def _build(cls: Any, section: str, data: dict[str, Any], **fixed: Any) -> Any:
    """Construct a settings dataclass, naming the section and key when one is wrong."""
    allowed = sorted({f.name for f in fields(cls)} - set(fixed))
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ConfigError(
            f"unknown setting {unknown[0]!r} in [{section}] ({SECTION_HINT}). "
            f"Valid settings here: {', '.join(allowed)}"
        )
    return cls(**fixed, **data)


def apply_overrides(strategy: StrategyConfig, pairs: Sequence[str]) -> StrategyConfig:
    """Apply ``key=value`` overrides (for example from ``--set``) to the strategy settings."""
    kinds = {f.name: str(f.type) for f in fields(StrategyConfig)}
    changes: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        key = key.strip()
        if not sep or key not in kinds:
            raise ConfigError(
                f"--set expects KEY=VALUE with a strategy setting; got {pair!r}. "
                f"Valid keys: {', '.join(sorted(kinds))}"
            )
        try:
            changes[key] = _coerce(kinds[key], value.strip())
        except ValueError as exc:
            raise ConfigError(f"--set {key}: cannot read {value!r} as {kinds[key]}") from exc
    return replace(strategy, **changes)


def _coerce(kind: str, text: str) -> Any:
    if kind == "bool":
        if text.lower() in {"true", "1", "yes"}:
            return True
        if text.lower() in {"false", "0", "no"}:
            return False
        raise ValueError(text)
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    return text


def load_config(path: Path) -> AppConfig:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    stray = sorted(set(raw) - TOP_LEVEL_KEYS)
    if stray:
        raise ConfigError(
            f"unknown top-level setting {stray[0]!r} in {path} ({SECTION_HINT}). "
            f"Valid top-level names: {', '.join(sorted(TOP_LEVEL_KEYS))}"
        )
    try:
        brokers = {
            name: _build(BrokerProfile, f"brokers.{name}", data, name=name)
            for name, data in raw.get("brokers", {}).items()
        }
        hub_raw = raw.get("hub")
        return AppConfig(
            symbols=tuple(raw["symbols"]),
            strategy=_build(StrategyConfig, "strategy", raw.get("strategy", {})),
            risk=_build(RiskConfig, "risk", raw.get("risk", {})),
            brokers=brokers,
            state_file=Path(raw.get("state_file", "seen_signals.json")),
            hub=_build(HubConfig, "hub", hub_raw) if hub_raw else None,
            backtest=_build(BacktestConfig, "backtest", raw.get("backtest", {})),
        )
    except (KeyError, TypeError) as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from exc
