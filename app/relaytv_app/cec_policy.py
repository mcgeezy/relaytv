# SPDX-License-Identifier: GPL-3.0-only
"""Decide which CEC commands an interactive playback action needs."""

from typing import Literal

TakeoverMode = Literal["wake_and_switch", "wake_only", "switch_only"]
OBSERVATION_TTL_SEC = 30.0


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
    on = (
        tv.get("tv_power_status") == "on"
        and power_age is not None
        and 0 <= power_age < OBSERVATION_TTL_SEC
    )
    selected = (
        bool(ours)
        and tv.get("active_source_phys_addr") == ours
        and source_age is not None
        and 0 <= source_age < OBSERVATION_TTL_SEC
    )
    if mode == "wake_only":
        return None if on else mode
    if mode == "switch_only":
        return None if selected else mode
    # Standby TVs can retain the selected input. Announce it again on wake.
    return None if on and selected else mode
