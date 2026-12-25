# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the user-facing takeover policy without physical CEC hardware."""

from io import StringIO
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from relaytv_app import cec_controller, playback_service, player, routes, state
from relaytv_app.cec_policy import OBSERVATION_TTL_SEC
from relaytv_app.config import runtime_config

pytestmark = pytest.mark.native


@pytest.fixture
def tv(monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC", "1")
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    monkeypatch.setenv("RELAYTV_CEC_AUTO_ON_SWITCH", "1")
    monkeypatch.delenv("RELAYTV_CEC_ADAPTER", raising=False)
    monkeypatch.delenv("RELAYTV_CEC_PHYS_ADDR", raising=False)
    runtime_config.refresh_from_env()
    proc = SimpleNamespace(pid=123, stdin=StringIO(), poll=lambda: None)
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", proc)
    status = cec_controller.default_controller_status()
    status.update(logical_addr="4", phys_addr="2000")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_STATUS", status)
    monkeypatch.setattr(player, "CEC_TV_ADDR", "0")
    monkeypatch.setattr(player, "cec_probe_status", lambda **kw: {"available": True})
    monkeypatch.setattr(state, "TV_STATE", {"confidence": {}})
    monkeypatch.setattr(state, "SETTINGS", {"tv_takeover_enabled": "1"})
    state.update_tv_state(tv_power_status="standby", active_source_phys_addr="1000")
    return proc.stdin


@pytest.mark.parametrize(
    "mode,commands",
    [
        ("wake_and_switch", "tx 40:04\ntx 4f:82:20:00\n"),
        ("wake_only", "tx 40:04\n"),
        ("switch_only", "tx 4f:82:20:00\n"),
    ],
)
def test_resume_uses_selected_mode_outside_playback_lock(tv, monkeypatch, mode, commands):
    monkeypatch.setitem(state.SETTINGS, "tv_takeover_mode", mode)
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.test/clip"})
    monkeypatch.setattr(state, "SESSION_STATE", "paused")
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", "user")
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a: True)
    monkeypatch.setattr(player, "mpv_set_result", lambda *a: {"error": "success"})
    original = cec_controller.tv_on_and_switch

    def check_lock(*args, **kwargs):
        assert not player.MPV_LOCK.locked()
        return original(*args, **kwargs)

    monkeypatch.setattr(cec_controller, "tv_on_and_switch", check_lock)
    assert routes.resume()["ok"]
    assert tv.getvalue() == commands
    assert routes.tv_status()["cec_controller"]["last_decision"] == mode
    assert routes.pause()["paused"]
    assert tv.getvalue() == commands


@pytest.mark.parametrize("refresh", ["tv_power_status", "active_source_phys_addr"])
def test_each_observation_expires_independently(tv, monkeypatch, refresh):
    clock = [50.0]
    monkeypatch.setattr(
        state, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 500)
    )
    observed = dict(tv_power_status="on", active_source_phys_addr="2000")
    state.update_tv_state(**observed)
    intent = player.current_playback_intent()
    player.maybe_take_over_tv(True, intent=intent)
    assert tv.getvalue() == ""
    assert routes.tv_status()["cec_controller"]["last_decision"] == "already_satisfied"
    clock[0] += OBSERVATION_TTL_SEC
    state.update_tv_state(**{refresh: observed[refresh]}, last_event="power_or_source")
    info = routes.tv_status()
    assert sorted([info["tv_power_age_sec"], info["active_source_age_sec"]]) == [
        0,
        OBSERVATION_TTL_SEC,
    ]
    player.maybe_take_over_tv(True, intent=intent)
    assert tv.getvalue() == "tx 40:04\ntx 4f:82:20:00\n"
    state.update_tv_state(tv_power_status="unknown", active_source_phys_addr="")
    info = routes.tv_status()
    assert info["active_source_age_sec"] is info["tv_power_age_sec"] is None
    assert not any(info["confidence"].values())


def test_superseded_intent_cannot_wake(tv, monkeypatch):
    intent = player.current_playback_intent()

    def replace():
        player.claim_playback_intent()
        return "2000"

    monkeypatch.setattr(player, "_our_phys_addr", replace)
    player.maybe_take_over_tv(True, intent=intent)
    assert not player.playback_intent_current(intent)
    assert tv.getvalue() == ""


def test_resume_pending_or_failed_never_wakes(tv, monkeypatch):
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.test/clip"})
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a: True)
    for result in ({"error": "failed"}, {"error": "success", "ack_observed": False}):
        monkeypatch.setattr(player, "mpv_set_result", lambda *a: result)
        assert playback_service.set_paused(False)[0] == result
        assert tv.getvalue() == ""


def test_takeover_mode_is_live_and_does_not_override_master_switch(tv, monkeypatch, tmp_path):
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    with pytest.raises(ValidationError):
        routes.SettingsReq(tv_takeover_mode="bad")
    result = routes.update_settings(
        routes.SettingsReq(tv_takeover_mode="wake_only", tv_takeover_enabled="0")
    )
    assert "tv_takeover_mode" in result["live_applied"]
    assert state.get_settings()["tv_takeover_mode"] == "wake_only"
    player.maybe_take_over_tv(True, intent=player.current_playback_intent())
    assert routes.tv_status()["cec_controller"]["last_decision"] == "disabled"
    assert tv.getvalue() == ""
