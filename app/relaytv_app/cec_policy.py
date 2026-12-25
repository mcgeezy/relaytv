# SPDX-License-Identifier: GPL-3.0-only
"""Pure CEC policy and persisted TV control settings."""

from typing import Literal

TakeoverMode = Literal["wake_and_switch", "wake_only", "switch_only"]
OBSERVATION_TTL_SEC = 30.0
REMOTE_DEFAULT_MAPPING = {
    "play": "play",
    "pause": "pause",
    "play_pause": "toggle",
    "stop": "stop",
    "rewind": "seek_back",
    "fast_forward": "seek_forward",
}
REMOTE_ACTIONS = (*REMOTE_DEFAULT_MAPPING.values(), "none")


def normalize_remote_mapping(value: object) -> dict[str, str]:
    supplied = value if isinstance(value, dict) else {}
    return {
        key: supplied[key] if supplied.get(key) in REMOTE_ACTIONS else default
        for key, default in REMOTE_DEFAULT_MAPPING.items()
    }


def poll_seconds(value: object) -> int:
    return value if type(value) is int and 10 <= value <= 300 else 0


def standby_minutes(value: object) -> int:
    return value if type(value) is int and 1 <= value <= 240 else 0


def fresh(age: float | None) -> bool:
    return age is not None and 0 <= age < OBSERVATION_TTL_SEC


def normalize_takeover_mode(value: object) -> TakeoverMode:
    if value == "wake_only":
        return "wake_only"
    if value == "switch_only":
        return "switch_only"
    return "wake_and_switch"


def takeover_action(mode: TakeoverMode, tv: dict, ours: str | None) -> TakeoverMode | None:
    """Return None only when recent evidence satisfies the requested action."""
    power_age = tv.get("tv_power_age_sec")
    source_age = tv.get("active_source_age_sec")
    on = tv.get("tv_power_status") == "on" and fresh(power_age)
    selected = bool(ours) and tv.get("active_source_phys_addr") == ours and fresh(source_age)
    if mode == "wake_only":
        return None if on else mode
    if mode == "switch_only":
        return None if selected else mode
    # Standby TVs can retain the selected input. Announce it again on wake.
    return None if on and selected else mode
