"""Configuration: defaults < config.toml < environment variables."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ENV_PREFIX = "GARMIN_STEPS_"
WEIGHT_UNITS = ("lb", "kg")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    db_path: Path
    tokens_dir: Path
    weekly_target: int = 50_000
    week_start: int = 0  # 0 = Monday ... 6 = Sunday (date.weekday() numbering)
    tz: ZoneInfo = ZoneInfo("America/Los_Angeles")
    stale_hours: float = 18.0
    sleep_target_hours: float = 8.0
    weight_unit: str = "lb"  # display only; weights are stored in grams


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


def default_config_path() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "garmin-steps" / "config.toml"


def parse_week_start(value: str | int) -> int:
    if isinstance(value, int) and 0 <= value <= 6:
        return value
    text = str(value).strip().lower()
    for i, name in enumerate(WEEKDAYS):
        if len(text) >= 3 and name.startswith(text):
            return i
    raise ConfigError(f"week_start must be a weekday name (e.g. monday), got {value!r}")


def _parse_tz(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(value))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"unknown timezone {value!r}") from e


def _parse_weight_unit(value: str) -> str:
    unit = str(value).strip().lower()
    if unit not in WEIGHT_UNITS:
        raise ConfigError(f"weight_unit must be one of {', '.join(WEIGHT_UNITS)}, got {value!r}")
    return unit


def _parse_positive(key: str, value, cast):
    try:
        number = cast(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{key} must be a number, got {value!r}") from e
    if number <= 0:
        raise ConfigError(f"{key} must be positive, got {value!r}")
    return number


def load_config(path: Path | None = None, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    if path is None:
        path = Path(env[ENV_PREFIX + "CONFIG"]) if env.get(ENV_PREFIX + "CONFIG") else default_config_path()

    raw: dict = {}
    if path.exists():
        try:
            raw = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"invalid TOML in {path}: {e}") from e

    keys = ("db_path", "tokens_dir", "weekly_target", "week_start", "tz", "stale_hours",
            "sleep_target_hours", "weight_unit")
    unknown = set(raw) - set(keys)
    if unknown:
        raise ConfigError(f"unknown key(s) in {path}: {', '.join(sorted(unknown))}")
    for key in keys:
        if env.get(ENV_PREFIX + key.upper()):
            raw[key] = env[ENV_PREFIX + key.upper()]

    config_dir = default_config_path().parent
    db_default = _xdg("XDG_DATA_HOME", ".local/share") / "garmin-steps" / "garmin-steps.db"
    return Config(
        db_path=Path(raw.get("db_path", db_default)).expanduser(),
        tokens_dir=Path(raw.get("tokens_dir", config_dir / "tokens")).expanduser(),
        weekly_target=_parse_positive("weekly_target", raw.get("weekly_target", 50_000), int),
        week_start=parse_week_start(raw.get("week_start", "monday")),
        tz=_parse_tz(raw.get("tz", "America/Los_Angeles")),
        stale_hours=_parse_positive("stale_hours", raw.get("stale_hours", 18), float),
        sleep_target_hours=_parse_positive("sleep_target_hours", raw.get("sleep_target_hours", 8), float),
        weight_unit=_parse_weight_unit(raw.get("weight_unit", "lb")),
    )
