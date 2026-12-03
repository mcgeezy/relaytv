# SPDX-License-Identifier: GPL-3.0-only
"""HDMI-CEC controller, physical address, TV standby/source transitions, and active-source policy."""

import pytest
from relaytv_app.config import runtime_config
from relaytv_app import player
from relaytv_app import routes
from relaytv_app import state

pytestmark = pytest.mark.native


def test_cec_send_uses_running_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[str] = []

    class FakeStdin:
        def write(self, value: str) -> None:
            writes.append(value)

        def flush(self) -> None:
            writes.append("<flush>")

    class FakeProc:
        pid = 1234
        stdin = FakeStdin()

        def poll(self):
            return None

    def fail_run(*args, **kwargs):
        raise AssertionError("one-shot cec-client should not run when controller is alive")

    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", FakeProc())
    monkeypatch.setattr(player, "cec_probe_status", lambda force=False: {"available": True})
    monkeypatch.setattr(player.subprocess, "run", fail_run)

    player.cec_send("on 0\nas\n")

    assert writes == ["on 0\nas\n", "<flush>"]
    status = player.cec_controller_status()
    assert status["last_command"] == "on 0\nas"
    assert status["last_command_ok"] is True
    assert status["last_command_state"] == "sent"
    assert status["availability"]["available"] is True


def test_cec_monitor_log_level_includes_traffic_and_notice() -> None:
    # ERROR(1) | NOTICE(4) | TRAFFIC(8): the monitor parses ">>" traffic lines
    # and learns our physical address from the NOTICE registration line.
    level = int(player.CEC_MONITOR_LOG_LEVEL)
    assert level & 8, "TRAFFIC bit required to see standby/source events"
    assert level & 4, "NOTICE bit required to auto-detect physical address"


def test_cec_parse_traffic_extracts_opcode_and_operands() -> None:
    line = "TRAFFIC: [  123]\t>> 0f:82:10:00"
    assert player._parse_cec_traffic(line) == ("82", ["10", "00"])
    assert player._parse_cec_traffic("TRAFFIC: [ 5]\t<< 10:36") is None


def test_cec_phys_addr_normalization_matches_traffic_operands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert player._normalize_phys_addr("10", "00") == "1000"

    for env_form in ("1000", "1.0.0.0", "10:00"):
        monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", env_form)
        assert player._our_phys_addr() == "1000"

    monkeypatch.delenv("RELAYTV_CEC_PHYS_ADDR", raising=False)
    monkeypatch.setitem(player._CEC_CONTROLLER_STATUS, "phys_addr", "2000")
    assert player._our_phys_addr() == "2000"


def test_cec_phys_addr_detected_from_registration_line() -> None:
    line = (
        "NOTICE:  [   424]\tCEC client registered: libCEC version = 6.0.2, "
        "client version = 6.0.2, firmware version = 4, "
        "logical address(es) = Playback 1 (4) , physical address: 1.0.0.0"
    )
    assert player._detect_phys_addr_line(line) == "1000"
    assert player._detect_phys_addr_line("TRAFFIC: [ 1]\t>> 0f:82:10:00") is None


def test_cec_source_switch_pauses_away_and_resumes_on_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mpv_sets: list[tuple[str, object]] = []

    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda name: 12.5)
    monkeypatch.setattr(player, "mpv_set", lambda name, value: mpv_sets.append((name, value)))
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"tv_pause_on_input_change": "1", "tv_auto_resume_on_return": "1"},
    )

    player._handle_tv_source_switch("2000", event="active_source")
    assert mpv_sets == [("pause", True)]
    assert state.get_pause_reason() == "input_changed"

    player._handle_tv_source_switch("1000", event="set_stream_path")
    assert mpv_sets == [("pause", True), ("pause", False)]
    assert state.get_pause_reason() is None


def test_cec_source_return_resumes_after_tv_standby_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    mpv_sets: list[tuple[str, object]] = []

    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_set", lambda name, value: mpv_sets.append((name, value)))
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"tv_auto_resume_on_return": "1"},
    )
    state.set_pause_reason("tv_standby")

    player._handle_tv_source_switch("1000", event="set_stream_path")

    assert mpv_sets == [("pause", False)]
    assert state.get_pause_reason() is None


def test_cec_send_falls_back_to_one_shot_without_controller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        return Result()

    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    monkeypatch.setattr(player.subprocess, "run", fake_run)
    monkeypatch.setattr(player, "cec_probe_status", lambda force=False: {"available": False})

    player.cec_send("pow 0\n")

    assert calls
    assert calls[0]["args"] == ["cec-client", "-s", "-d", "1"]
    assert calls[0]["input"] == "pow 0\n"
    status = player.cec_controller_status()
    assert status["last_command_state"] == "completed"


def test_share_requests_cec_takeover_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setattr(routes, "_smart_item_from_url", lambda url: {"url": url})

    def fake_play_item(item, use_resolver, cec, clear_queue, mode, start_pos=None):
        observed.update(
            {
                "item": item,
                "use_resolver": use_resolver,
                "cec": cec,
                "clear_queue": clear_queue,
                "mode": mode,
                "start_pos": start_pos,
            }
        )
        return {"url": item["url"]}

    monkeypatch.setattr(routes.player, "play_item", fake_play_item)

    response = routes.share(routes.ShareReq(url="https://example.test/video"))

    assert response["status"] == "playing"
    assert observed["cec"] is True


def test_cec_request_flag_does_not_bypass_disabled_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_CEC", raising=False)
    monkeypatch.delenv("RELAYTV_CEC_ENABLED", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.delenv("RELAYTV_CEC_ALLOW_REQUEST_OVERRIDE", raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"cec_enabled": "0"})

    assert player.cec_enabled(True) is False
    assert player.cec_auto_on_switch(True) is False

    monkeypatch.setenv("RELAYTV_CEC_ALLOW_REQUEST_OVERRIDE", "1")

    assert player.cec_enabled(True) is True
    assert player.cec_auto_on_switch(True) is True


def test_cec_env_controls_runtime_policy_over_stale_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player.state, "get_settings", lambda: {"cec_enabled": "0"})

    assert player.cec_enabled(False) is True
    assert player.cec_monitor_enabled() is True

    monkeypatch.setenv("RELAYTV_CEC", "0")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player.state, "get_settings", lambda: {"cec_enabled": "1"})

    assert player.cec_enabled(False) is False
    assert player.cec_monitor_enabled() is False


def test_cec_setting_controls_runtime_policy_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_CEC", raising=False)
    monkeypatch.delenv("RELAYTV_CEC_ENABLED", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player.state, "get_settings", lambda: {"cec_enabled": "0"})

    assert player.cec_enabled(False) is False
    assert player.cec_monitor_enabled() is False

    monkeypatch.setattr(player.state, "get_settings", lambda: {"cec_enabled": "1"})

    assert player.cec_enabled(False) is True
    assert player.cec_monitor_enabled() is True


def test_cec_legacy_enabled_env_is_runtime_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_CEC", raising=False)
    monkeypatch.setenv("RELAYTV_CEC_ENABLED", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player.state, "get_settings", lambda: {})

    assert player.cec_enabled(False) is True


def test_cec_controller_status_includes_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    availability = {
        "available": False,
        "cec_client_available": True,
        "devices": ["/dev/cec0"],
        "adapters_reported": [],
        "permission_ok": False,
    }
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    monkeypatch.setattr(player, "cec_probe_status", lambda force=False: availability)

    status = player.cec_controller_status()

    assert status["availability"] == availability


def test_update_settings_syncs_cec_env_and_stops_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list[bool] = []

    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(routes.state, "get_settings", lambda: {"cec_enabled": "1"})
    monkeypatch.setattr(
        routes.state, "update_settings", lambda patch: {**{"cec_enabled": "1"}, **patch}
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "stop_cec_monitor", lambda: stopped.append(True))
    monkeypatch.setattr(routes.player, "start_cec_monitor", lambda: None)

    response = routes.update_settings(routes.SettingsReq(cec_enabled="0"))

    assert runtime_config.snapshot().raw("RELAYTV_CEC") == "0"
    assert runtime_config.snapshot().raw("RELAYTV_CEC_ENABLED") == "0"
    assert stopped == [True]
    assert "cec_enabled" in response["live_applied"]


def test_play_item_attempts_cec_takeover_without_probe_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    takeover_calls: list[bool] = []
    session_updates: list[dict[str, object]] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: True)
    monkeypatch.setattr(player, "cec_available", lambda: False)
    monkeypatch.setattr(player, "tv_on_and_switch", lambda: takeover_calls.append(True))
    monkeypatch.setattr(player, "validate_user_url", lambda url: url)
    monkeypatch.setattr(player, "provider_from_url", lambda url: "generic")
    monkeypatch.setattr(
        player,
        "_env_bool",
        lambda name, default=False: False if name == "RELAYTV_MPV_YTDL" else default,
    )
    monkeypatch.setattr(player, "_providers_forced_to_resolve", lambda: set())
    monkeypatch.setattr(player, "_fresh_prefetched_stream", lambda item: None)
    monkeypatch.setattr(player, "_normalize_start_pos", lambda value: value)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **k: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "start_mpv", lambda *a, **k: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {"active_source_phys_addr": "2000"})
    monkeypatch.setattr(player, "_our_phys_addr", lambda: "1000")
    monkeypatch.setattr(player.state, "persist_queue", lambda: None)
    monkeypatch.setattr(
        player.state, "update_session", lambda **values: session_updates.append(values) or True
    )

    result = player.play_item(
        {"url": "https://example.test/video", "title": "Example"},
        use_resolver=False,
        cec=True,
        clear_queue=False,
        mode="share",
    )

    assert takeover_calls == [True]
    assert result["url"] == "https://example.test/video"
    assert session_updates == [
        {
            "now_playing": result,
            "session_state": "playing",
            "pause_reason": None,
            "session_position": 0.0,
        }
    ]
