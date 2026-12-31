# SPDX-License-Identifier: GPL-3.0-only
"""HDMI-CEC controller, physical address, TV standby/source transitions, and active-source policy."""

from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace
import threading

import pytest
from relaytv_app import cec_controller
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
    # ERROR(1) | WARNING(2) | NOTICE(4) | TRAFFIC(8): the monitor parses ">>" traffic lines
    # and learns our physical address from the NOTICE registration line.
    level = int(player.CEC_MONITOR_LOG_LEVEL)
    assert level & 1 and level & 2, "ERROR and WARNING required for diagnostics"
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


@pytest.mark.parametrize("standby", [False, True])
def test_cec_source_return_resumes_only_an_owned_pause(monkeypatch, standby):
    commands = []
    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "Movie"})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player, "mpv_get_many",
        lambda keys, *, fresh: {"pause": bool(commands), "time-pos": 12.5},
    )
    monkeypatch.setattr(
        player, "mpv_set_result", lambda *args: commands.append(args) or {"error": "success"}
    )
    monkeypatch.setattr(state, "get_settings", lambda: {"tv_auto_resume_on_return": "1"})

    if standby:
        player._pause_for_tv_standby()
    else:
        player._handle_tv_source_switch("2000", event="active_source")
    player._handle_tv_source_switch("2000", event="active_source")
    assert commands == [("pause", True)]
    assert state.get_pause_reason() == ("tv_standby" if standby else "input_changed")
    state.update_session(now_playing=dict(state.NOW_PLAYING, resume_pos=12.6), persist=False)
    player._handle_tv_source_switch("1000", event="set_stream_path")
    assert commands == [("pause", True), ("pause", False)]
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


@pytest.mark.parametrize(
    "ours,active,power,enabled,expected",
    [
        ("1000", "2000", "on", "1", True),
        ("1000", "1000", "standby", "1", True),
        ("1000", "1000", None, "1", True),
        ("1000", "1000", "unknown", "1", True),
        ("1000", "1000", "in_transition_on_to_standby", "1", True),
        ("1000", "1000", "in_transition_standby_to_on", "1", True),
        ("1000", "1000", "on", "1", False),
        (None, None, "on", "1", True),
        ("1000", "1000", "standby", "0", False),
        ("1000", "2000", None, "0", False),
    ],
)
def test_play_item_attempts_cec_takeover_without_probe_gate(
    monkeypatch: pytest.MonkeyPatch,
    ours,
    active,
    power,
    enabled,
    expected,
) -> None:
    takeover_calls: list[bool] = []
    session_updates: list[dict[str, object]] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: True)
    monkeypatch.setattr(player, "cec_available", lambda: False)
    monkeypatch.setattr(player, "tv_on_and_switch", lambda **kw: takeover_calls.append(True))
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
    monkeypatch.setattr(
        state,
        "get_tv_state",
        lambda: {
            "active_source_phys_addr": active,
            "tv_power_status": power,
            "tv_power_age_sec": 1.0,
            "active_source_age_sec": 1.0,
        },
    )
    monkeypatch.setattr(state, "get_settings", lambda: {"tv_takeover_enabled": enabled})
    monkeypatch.setattr(player, "_our_phys_addr", lambda: ours)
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

    assert takeover_calls == ([True] if expected else [])
    assert result["url"] == "https://example.test/video"
    assert session_updates == [
        {
            "persist": False,
            "now_playing": result,
            "session_state": "playing",
            "new_control": True,
            "pause_reason": None,
            "session_position": 0.0,
        }
    ]


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC", "1")
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player, "CEC_TV_ADDR", "0")
    monkeypatch.setattr(
        player, "_CEC_CONTROLLER_STATUS", cec_controller.default_controller_status()
    )
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    monkeypatch.setattr(player, "_CEC_MONITOR_THREAD", None)
    monkeypatch.setattr(player, "_CEC_LAST_STANDBY", 0.0)
    monkeypatch.setattr(state, "TV_STATE", state.get_tv_state())
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "cec_probe_status", lambda force=False: {"available": True})
    proc = SimpleNamespace(pid=42, stdin=StringIO(), poll=lambda: None)
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", proc)
    return player._cec_bindings()


def _registration(device):
    return (
        "NOTICE: [ 424] CEC client registered: libCEC version = 7.0.0, "
        f"logical address(es) = {device} , base device: TV (0), physical address: 1.0.0.0"
    )


@pytest.mark.parametrize(
    "device,tv,expected",
    [
        ("Recording Device 1 (1)", "0", "tx 10:04"),
        ("Recording Device 1 (1)", "5", "on 5"),
        ("Playback 1 (4)", " 0xA ", "on a"),
        ("Playback 3 (B) Tuner 1 (3)", "0", "tx b0:04"),
        ("Free use (E)", "F", "on f"),
        ("TV (0)", "4", "on 4"),
        ("Unregistered (F)", "0", "on 0"),
        ("Invalid (10)", "0", "on 0"),
        ("Unknown", "B", "on b"),
        ("Playback 1 (4)", "10", "on 0"),
        ("Playback 1 (4)", "0\nstandby 0", "on 0"),
        (None, "0", "on 0"),
    ],
)
def test_registered_wake_commands(controller, monkeypatch, device, tv, expected):
    monkeypatch.setattr(player, "CEC_TV_ADDR", tv)
    if device:
        cec_controller._handle_monitor_line(controller, _registration(device))
    player.tv_on_and_switch()
    if expected.startswith("tx "):
        expected += f"\ntx {expected[3]}f:82:10:00"
    else:
        expected += "\nas"
    assert controller.get_proc().stdin.getvalue() == f"{expected}\n"
    assert player.cec_controller_status()["last_command"] == expected


@pytest.mark.parametrize("failure", ["disabled", "broken_pipe"])
def test_wake_never_opens_second_client_while_controller_owns_adapter(controller, monkeypatch, failure):
    cec_controller._handle_monitor_line(controller, _registration("Recorder (1)"))
    if failure == "disabled":
        monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
    else:
        controller.get_proc().stdin.close()
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs["input"]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(player.subprocess, "run", run)
    player.tv_on_and_switch()
    assert calls == []
    assert controller.controller_status["last_command_ok"] is False
    assert controller.controller_status["last_command_state"] == (
        "skipped" if failure == "disabled" else "failed"
    )


def test_monitor_registration_lifetime(controller):
    controller.controller_status.update(logical_addr="e", phys_addr="2000")
    state.update_tv_state(tv_power_status="on", active_source_phys_addr="1000")
    snapshots = []
    lines = iter(
        [
            _registration("Recorder (1)"),
            "TRAFFIC: [2] >> 0f:86:10:00",
            "TRAFFIC: [3] >> 01:90:00",
            "NOTICE: [5] unregistering client: logical address(es) = Recorder (1), physical address: 1.0.0.0",
            _registration("Playback 1 (4)"),
            _registration("Unregistered (F)"),
            _registration("Recorder (1)"),
            "TRAFFIC: [6] >> 01:90:00",
            "TRAFFIC: [7] >> 0f:86:10:00",
        ]
    )

    def read():
        status = routes.tv_status()
        cec = status["cec_controller"]
        snapshots.append(
            (
                cec["logical_addr"],
                cec["phys_addr"],
                status["tv_power_state"],
                status["active_source_phys_addr"],
            )
        )
        line = next(lines, "")
        if not line:
            controller.monitor_stop.set()
        return line

    proc = SimpleNamespace(pid=7, stdout=SimpleNamespace(readline=read), poll=lambda: 0)
    controller.popen_subprocess = lambda *a, **kw: nullcontext(proc)
    cec_controller.monitor_loop(controller)
    assert snapshots == [
        ("", "", "unknown", ""),
        ("1", "1000", "unknown", ""),
        ("1", "1000", "unknown", "1000"),
        ("1", "1000", "on", "1000"),
        ("", "", "unknown", ""),
        ("4", "1000", "unknown", ""),
        ("", "1000", "unknown", ""),
        ("1", "1000", "unknown", ""),
        ("1", "1000", "on", ""),  # fresh On cannot revive the old input
        ("1", "1000", "on", "1000"),
    ]
    assert controller.get_proc() is None
    assert routes.tv_status()["tv_power_state"] == "unknown"
    assert routes.tv_status()["active_source_phys_addr"] == ""
    assert controller.controller_status["logical_addr"] == ""
    assert controller.controller_status["phys_addr"] == ""


def test_monitor_diagnostics_survive_followup_traffic(controller, caplog):
    for line in (
        "TRAFFIC: [5] << 10:04",
        "TRAFFIC: [6] >> 01:00:04:00",
        "TRAFFIC: [7] << 1F:82:10:00",
        "ERROR:   [8] failed to transmit",
        "WARNING: [9] received standby timeout",
    ):
        cec_controller._handle_monitor_line(controller, line)
    player.tv_on_and_switch()
    status = routes.tv_status()["cec_controller"]
    assert status["last_tx"] == "1f:82:10:00"
    assert status["last_wake_tx"] == "10:04"
    assert status["last_feature_abort"] == "01:00:04:00"
    assert status["last_event"] == "00"
    assert 0 < status["last_wake_tx_ts"] <= status["last_feature_abort_ts"] <= status["last_tx_ts"]
    assert "failed to transmit" in status["last_error"]
    assert "cec_client_error" in caplog.text and "failed to transmit" in caplog.text
    assert "cec_client_warning" in caplog.text and "received standby timeout" in caplog.text
    assert "cec_feature_abort" in caplog.text and "01:00:04:00" in caplog.text


def test_idle_standby_and_source_events_preserve_power_independently(controller):
    def receive(frame):
        cec_controller._handle_monitor_line(controller, f"TRAFFIC: [5] >> {frame}")
        return routes.tv_status()["tv_power_state"]

    assert receive("01:90:00") == "on"
    assert receive("0f:36") == "standby"
    assert receive("0f:86:10:00") == "standby"
    assert receive("1f:82:10:00") == "standby"
    assert routes.tv_status()["active_source_phys_addr"] == "1000"
    assert receive("51:90:00") == "standby"  # audio system, not TV
    assert receive("01:90:00") == "on"
    assert receive("0f:36") == "standby"  # even during the pause debounce
    assert receive("01:90:02") == "in_transition_standby_to_on"
    assert receive("01:90:03") == "in_transition_on_to_standby"
    assert receive("01:90:01") == "standby"
    assert receive("01:90:ff") == "unknown"


def test_queued_wake_uses_replacement_controllers_address(controller):
    old = controller.get_proc()
    cec_controller._handle_monitor_line(controller, _registration("Recorder (1)"))
    waiting = threading.Event()
    lock = controller.write_lock

    class ObservedLock:
        def __enter__(self):
            waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    controller.write_lock = ObservedLock()
    new = SimpleNamespace(pid=43, stdin=StringIO(), poll=lambda: None)
    with lock:
        worker = threading.Thread(target=cec_controller.tv_on_and_switch, args=(controller,))
        worker.start()
        assert waiting.wait(2)
        with controller.controller_lock:
            controller.set_proc(new)
            cec_controller._handle_monitor_line(controller, _registration("Playback 1 (4)"))
    worker.join(2)
    assert not worker.is_alive()
    assert old.stdin.getvalue() == ""
    assert new.stdin.getvalue() == "tx 40:04\ntx 4f:82:10:00\n"


def test_explicit_stop_drops_controller_addresses_and_observations(controller):
    cec_controller._handle_monitor_line(controller, _registration("Recorder (1)"))
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [1] >> 0f:86:10:00")
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [2] >> 01:90:00")
    assert routes.tv_status()["tv_power_state"] == "on"
    assert routes.tv_status()["active_source_phys_addr"] == "1000"
    controller.get_proc().poll = lambda: 0
    cec_controller.stop_cec_monitor(controller)
    assert controller.get_proc() is None
    assert routes.tv_status()["tv_power_state"] == "unknown"
    assert routes.tv_status()["active_source_phys_addr"] == ""
    assert controller.controller_status["logical_addr"] == ""
    assert controller.controller_status["phys_addr"] == ""


@pytest.mark.parametrize("late_line", ["", "TRAFFIC: [10] >> 0f:36"])
def test_obsolete_monitor_cannot_overwrite_replacement(controller, late_line):
    reading = threading.Event()
    release = threading.Event()

    def read():
        if reading.is_set():
            return ""
        reading.set()
        assert release.wait(3)
        return late_line

    old = SimpleNamespace(pid=7, stdout=SimpleNamespace(readline=read), poll=lambda: 0)
    controller.popen_subprocess = lambda *a, **kw: nullcontext(old)
    worker = threading.Thread(target=cec_controller.monitor_loop, args=(controller,))
    worker.start()
    new = SimpleNamespace(pid=8, poll=lambda: None)
    try:
        assert reading.wait(2)
        with controller.controller_lock:
            controller.set_proc(new)
            controller.controller_status.update(running=True, pid=new.pid)
            cec_controller._handle_monitor_line(controller, _registration("Playback 1 (4)"))
            cec_controller._handle_monitor_line(controller, "TRAFFIC: [8] >> 0f:86:20:00")
            cec_controller._handle_monitor_line(controller, "TRAFFIC: [9] >> 04:90:00")
    finally:
        release.set()
        worker.join(2)
        if worker.is_alive():
            controller.monitor_stop.set()
            worker.join(2)
            pytest.fail("obsolete monitor tried to restart")
    assert not worker.is_alive()
    assert controller.get_proc() is new
    assert controller.controller_status["running"] is True
    assert controller.controller_status["pid"] == new.pid
    assert controller.controller_status["logical_addr"] == "4"
    assert controller.controller_status["phys_addr"] == "1000"
    assert routes.tv_status()["tv_power_state"] == "on"
    assert routes.tv_status()["active_source_phys_addr"] == "2000"


@pytest.mark.parametrize(
    "line,power,pause",
    [
        ("TRAFFIC: [2] >> 0f:36", "standby", True),
        ("TRAFFIC: [2] >> 51:36", "on", True),  # audio system to us
        ("TRAFFIC: [2] >> 01:36", "on", True),  # TV to us
        ("TRAFFIC: [2] >> 04:36", "on", False),
        ("TRAFFIC: [2] >> 54:36", "on", False),
        ("TRAFFIC: [2] >> 5f:36", "on", False),
        ("TRAFFIC: [2] >> 01:90:01", "standby", False),
        ("NOTICE: [2] received standby broadcast", "on", False),
    ],
)
def test_standby_power_and_pause_are_independent(controller, monkeypatch, line, power, pause):
    commands = []
    controller.on_playback_event = commands.append
    cec_controller._handle_monitor_line(controller, _registration("Recorder (1)"))
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [1] >> 01:90:00")
    cec_controller._handle_monitor_line(controller, line)
    assert routes.tv_status()["tv_power_state"] == power
    assert commands == (["tv_standby"] if pause else [])


def test_custom_wake_destination_does_not_identify_tv(controller, monkeypatch):
    monkeypatch.setattr(player, "CEC_TV_ADDR", "5")
    state.update_tv_state(tv_power_status="unknown")
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [1] >> 01:90:00")
    assert routes.tv_status()["tv_power_state"] == "on"
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [2] >> 51:90:01")
    assert routes.tv_status()["tv_power_state"] == "on"
    cec_controller._handle_monitor_line(controller, "TRAFFIC: [3] >> 0f:36")
    assert routes.tv_status()["tv_power_state"] == "standby"
