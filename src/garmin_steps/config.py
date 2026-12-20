"""Configuration: defaults < config.toml < environment variables."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ENV_PREFIX = "GARMIN_STEPS_"
DEFAULT_FLOOR, DEFAULT_GOAL = 50_000, 80_000
WEIGHT_UNITS = ("lb", "kg")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    db_path: Path
    tokens_dir: Path
    weekly_floor: int = DEFAULT_FLOOR  # `nudge` alerts when this is at risk
    weekly_goal: int = DEFAULT_GOAL  # stretch target, report only
    week_start: int = 0  # 0 = Monday ... 6 = Sunday (date.weekday() numbering)
    tz: ZoneInfo = ZoneInfo("America/Los_Angeles")
    stale_hours: float = 18.0
    sleep_target_hours: float = 8.0
    weight_unit: str = "lb"  # display only; weights are stored in grams
    active_window: tuple[time, time] = (time(8, 0), time(21, 30))  # `nudge` is silent outside it
    max_reasonable_daily: int = 15_000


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


def _parse_window(value: str) -> tuple[time, time]:
    try:
        start, end = (time.fromisoformat(x.strip()) for x in str(value).replace("–", "-").split("-"))
    except ValueError as e:
        raise ConfigError(f"active_window must look like 08:00-21:30, got {value!r}") from e
    if start >= end:
        raise ConfigError(f"active_window must start before it ends, got {value!r}")
    return start, end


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

    keys = ("db_path", "tokens_dir", "weekly_floor", "weekly_goal", "weekly_target", "week_start", "tz",
            "stale_hours", "sleep_target_hours", "weight_unit", "active_window", "max_reasonable_daily")
    unknown = set(raw) - set(keys)
    if unknown:
        raise ConfigError(f"unknown key(s) in {path}: {', '.join(sorted(unknown))}")
    # weekly_target is the pre-0.3 name of weekly_floor; the new name wins within each source.
    if "weekly_target" in raw:
        raw.setdefault("weekly_floor", raw["weekly_target"])
    if env.get(ENV_PREFIX + "WEEKLY_TARGET"):
        raw["weekly_floor"] = env[ENV_PREFIX + "WEEKLY_TARGET"]
    for key in keys:
        if env.get(ENV_PREFIX + key.upper()):
            raw[key] = env[ENV_PREFIX + key.upper()]

    floor = _parse_positive("weekly_floor", raw.get("weekly_floor", DEFAULT_FLOOR), int)
    # An old weekly_target above the default goal must keep working without a weekly_goal.
    goal = _parse_positive("weekly_goal", raw.get("weekly_goal", max(DEFAULT_GOAL, floor)), int)
    if goal < floor:
        raise ConfigError(f"weekly_goal ({goal}) must not be below weekly_floor ({floor})")

    config_dir = default_config_path().parent
    db_default = _xdg("XDG_DATA_HOME", ".local/share") / "garmin-steps" / "garmin-steps.db"
    return Config(
        db_path=Path(raw.get("db_path", db_default)).expanduser(),
        tokens_dir=Path(raw.get("tokens_dir", config_dir / "tokens")).expanduser(),
        weekly_floor=floor,
        weekly_goal=goal,
        week_start=parse_week_start(raw.get("week_start", "monday")),
        tz=_parse_tz(raw.get("tz", "America/Los_Angeles")),
        stale_hours=_parse_positive("stale_hours", raw.get("stale_hours", 18), float),
        sleep_target_hours=_parse_positive("sleep_target_hours", raw.get("sleep_target_hours", 8), float),
        weight_unit=_parse_weight_unit(raw.get("weight_unit", "lb")),
        active_window=_parse_window(raw.get("active_window", "08:00-21:30")),
        max_reasonable_daily=_parse_positive(
            "max_reasonable_daily", raw.get("max_reasonable_daily", 15_000), int),
    )
