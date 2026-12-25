# SPDX-License-Identifier: GPL-3.0-only
"""TV controls exercised through the registered controller and the HTTP boundary."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from relaytv_app import cec_automation, cec_controller, player, state
from relaytv_app.config import runtime_config
from relaytv_app.main import create_app

pytestmark = pytest.mark.native
QUERY = "tx 10:8f\ntx 1f:85\n"
OFF = "tx 10:36\n"


@pytest.fixture
def tv(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAYTV_CEC", "1")
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    for name in ("RELAYTV_CEC_PHYS_ADDR", "RELAYTV_CEC_ADAPTER", "RELAYTV_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    runtime_config.refresh_from_env()
    proc = SimpleNamespace(stdin=StringIO(), pid=150, poll=lambda: None)
    status = cec_controller.default_controller_status()
    status.update(logical_addr="1", phys_addr="1000")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", proc)
    monkeypatch.setattr(player, "_CEC_CONTROLLER_STATUS", status)
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    monkeypatch.setattr(player, "cec_probe_status", lambda **kw: {"available": True})
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_PLAYBACK_ACTIVE_INTENTS", set())
    monkeypatch.setattr(player, "_PLAYBACK_INFLIGHT_LOAD_INTENT", 0)
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 123)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(state, "TV_STATE", {"confidence": {}})
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "SETTINGS", dict(state._default_settings(), cec_enabled="1"))
    worker = cec_automation.TvAutomation()
    monkeypatch.setattr(cec_automation, "worker", worker)
    clock = SimpleNamespace(t=10.0)
    timer = SimpleNamespace(monotonic=lambda: clock.t, time=lambda: 500)
    monkeypatch.setattr(cec_automation, "time", timer)
    monkeypatch.setattr(state, "time", timer)
    yield SimpleNamespace(worker=worker, pipe=proc.stdin, clock=clock)
    worker.stop()


def observe(source="1000", power="on"):
    state.update_tv_state(active_source_phys_addr=source, tv_power_status=power)


def test_controls_and_private_history_require_bearer(tv, monkeypatch):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "test-only")
    runtime_config.refresh_from_env()
    client = TestClient(create_app(testing=True))
    cec_controller._handle_monitor_line(player._cec_bindings(), "TRAFFIC: [123] >> 01:90:00")
    assert client.post("/tv/command", json={"action": "standby"}).status_code == 401
    assert client.get("/tv/traffic").status_code == 401
    assert not tv.pipe.getvalue()
    public = client.get("/tv/status").json()
    assert public["tv_power_fresh"] and not public["active_source_fresh"]
    assert "_traffic" not in public["cec_controller"]
    client.headers["Authorization"] = "Bearer test-only"
    response = client.get("/tv/traffic")
    assert response.headers["cache-control"] == "no-store"
    assert [f["frame"] for f in response.json()["frames"]] == ["01:90:00"]
    assert client.post("/tv/command", json={"action": "standby"}).json()["ok"]
    assert tv.pipe.getvalue() == OFF
    assert state.get_tv_state()["tv_power_status"] == "on"


def test_explicit_commands_do_not_mutate_playback_or_invent_tv_state(tv):
    client = TestClient(create_app(testing=True))
    for action, address, expected in [
        ("wake", None, "tx 10:04\n"),
        ("refresh", None, QUERY),
        ("select_input", "1000", "tx 1f:82:10:00\n"),
        ("select_input", "2A00", "tx 1f:86:2a:00\n"),
        ("volume_up", None, "tx 10:44:41\ntx 10:45\n"),
        ("volume_down", None, "tx 10:44:42\ntx 10:45\n"),
        ("mute", None, "tx 10:44:43\ntx 10:45\n"),
    ]:
        before = tv.pipe.tell()
        response = client.post("/tv/command", json={"action": action, "physical_address": address})
        assert response.json() == {"ok": True, "action": action}
        assert tv.pipe.getvalue()[before:] == expected
    assert state.SESSION_STATE == "idle" and not state.get_tv_state().get("tv_power_status")


def test_unsafe_commands_rejected_and_controller_loss_reported(tv, monkeypatch):
    client = TestClient(create_app(testing=True))
    for payload in [
        {"action": "tx 10:36"},
        {"action": "select_input"},
        {"action": "wake", "physical_address": "1000"},
        {"action": "volume_up", "cmd": "q"},
        *[
            {"action": "select_input", "physical_address": addr}
            for addr in ["1000\nq", "10:00", "0000", "ffff", "1020", "10000", 2000]
        ],
    ]:
        assert client.post("/tv/command", json=payload).status_code == 422
    assert not tv.pipe.getvalue()
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    assert client.post("/tv/command", json={"action": "wake"}).status_code == 503


def test_settings_opt_in_live_and_validated(tv):
    client = TestClient(create_app(testing=True))
    keys = dict(
        tv_idle_standby_min=15,
        tv_poll_interval_sec=20,
        tv_remote_enabled="1",
        tv_remote_mapping={"play": "toggle", "stop": "none"},
    )
    initial = client.get("/settings").json()
    assert initial["tv_remote_enabled"] == "0"
    assert initial["tv_poll_interval_sec"] == initial["tv_idle_standby_min"] == 0
    response = client.post("/settings", json=keys)
    assert set(keys) <= set(response.json()["live_applied"])
    assert client.post("/settings", json={"tv_remote_mapping": {"pause": "none"}}).is_success
    saved = client.get("/settings").json()
    assert saved["tv_remote_mapping"]["stop"] == saved["tv_remote_mapping"]["pause"] == "none"
    assert saved["tv_remote_mapping"]["play"] == "toggle"
    assert saved["tv_poll_interval_sec"] == 20 and saved["tv_idle_standby_min"] == 15
    for key, value in [
        ("tv_remote_mapping", {"pause": "tx"}),
        ("tv_remote_mapping", {"power": "stop"}),
        ("tv_poll_interval_sec", 9),
        ("tv_poll_interval_sec", 301),
        ("tv_idle_standby_min", True),
        ("tv_idle_standby_min", 241),
        ("tv_remote_enabled", "2"),
    ]:
        assert client.post("/settings", json={key: value}).status_code == 422


def test_poll_cadence_and_immediate_disable(tv):
    tv.worker.tick()
    assert tv.pipe.getvalue() == ""
    state.SETTINGS["tv_poll_interval_sec"] = 20
    tv.worker.tick()
    tv.clock.t += 19
    tv.worker.tick()
    assert tv.pipe.getvalue() == QUERY
    tv.clock.t += 1
    tv.worker.tick()
    assert tv.pipe.getvalue() == QUERY * 2
    state.SETTINGS["tv_poll_interval_sec"] = 0
    tv.clock.t += 20
    tv.worker.tick()
    assert tv.pipe.getvalue() == QUERY * 2


def arm(tv):
    state.SETTINGS["tv_idle_standby_min"] = 1
    for elapsed in (0, 20, 40, 59):
        tv.clock.t = 10 + elapsed
        observe()
        tv.worker.tick()
        assert tv.worker.remaining() == 60 - elapsed
        assert OFF not in tv.pipe.getvalue()
    tv.clock.t = 70


def test_idle_standby_one_shot_and_no_duplicate_polls(tv):
    state.SETTINGS["tv_poll_interval_sec"] = 20
    arm(tv)
    tv.worker.tick()
    tv.worker.tick()
    assert tv.worker.remaining() is None
    assert tv.pipe.getvalue() == QUERY * 4 + OFF


@pytest.mark.parametrize(
    "change",
    [
        "playing",
        "paused",
        "queue",
        "transition",
        "active",
        "closed_with_open_item",
        "stale_power",
        "stale_source",
        "other_input",
        "power_unknown",
        "power_off",
        "mpv",
    ],
)
def test_idle_countdown_never_guesses(tv, monkeypatch, change):
    arm(tv)
    if change in ("playing", "paused"):
        state.SESSION_STATE = change
    elif change == "queue":
        state.QUEUE.append({"url": "test"})
    elif change == "closed_with_open_item":
        state.SESSION_STATE = "closed"
        state.NOW_PLAYING = {"url": "test"}
    elif change == "transition":
        monkeypatch.setattr(player, "playback_transitioning", lambda: True)
    elif change == "active":
        player._PLAYBACK_ACTIVE_INTENTS.add(123)
    elif change == "mpv":
        monkeypatch.setattr(player, "is_playing", lambda: True)
    elif change.startswith("stale"):
        state.TV_STATE[change[6:] + "_observed_mono"] = 40
    elif change == "other_input":
        observe("2000")
    else:
        observe(power="unknown" if change == "power_unknown" else "standby")
    tv.worker.tick()
    if change in ("queue", "playing", "paused", "closed_with_open_item", "transition", "active"):
        # The final write guard also refuses standby. Make sure the earlier
        # eligibility check stopped the idle-only polling itself.
        assert tv.pipe.getvalue() == QUERY * 3
    assert tv.worker.remaining() is None
    assert OFF not in tv.pipe.getvalue()


@pytest.mark.parametrize("change", ["play", "disable", "disconnect", "input", "stop", "manual"])
def test_idle_standby_loses_authority_while_waiting_to_write(tv, monkeypatch, change):
    arm(tv)
    waiting, release = threading.Event(), threading.Event()
    lock = player._CEC_CONTROLLER_WRITE_LOCK

    class GatedWriter:
        def __enter__(self):
            lock.acquire()
            if tv.pipe.getvalue().count(QUERY) == 4:
                waiting.set()
                assert release.wait(3)

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(player, "_CEC_CONTROLLER_WRITE_LOCK", GatedWriter())
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(tv.worker.tick)
        try:
            assert waiting.wait(2)
            if change == "play":
                player.claim_playback_intent()
            elif change == "disable":
                state.SETTINGS["tv_idle_standby_min"] = 0
            elif change == "disconnect":
                player._reset_cec_connection()
            elif change == "input":
                observe("3000")
            elif change == "manual":
                tv.worker.manual_control()
            else:
                tv.worker.stop()
        finally:
            release.set()
        result.result(timeout=3)
    assert OFF not in tv.pipe.getvalue()


def test_volume_step_postpones_standby_without_flooding_bus(tv):
    arm(tv)
    client = TestClient(create_app(testing=True))
    for _ in range(3):
        assert client.post("/tv/command", json={"action": "volume_up"}).is_success
        tv.worker.tick()
        tv.clock.t += 1
    assert tv.pipe.getvalue().count(QUERY) == 4
    assert OFF not in tv.pipe.getvalue()
    assert tv.worker.remaining() == 59


@pytest.mark.parametrize(
    "frame",
    [
        "0f:80:10:00:20:00",  # TV routing from HDMI 1 to HDMI 2
        "5f:81:23:00",  # routing information from receiver
        "10:9d:10:00",  # inactive source
    ],
)
def test_routing_invalidates_input_before_idle_standby(tv, frame):
    arm(tv)
    cec_controller._handle_monitor_line(player._cec_bindings(), f"TRAFFIC: [12] >> {frame}")
    tv.worker.tick()
    assert OFF not in tv.pipe.getvalue()
    assert tv.worker.remaining() is None
    report = state.get_tv_state()
    assert report["active_source_age_sec"] is None
    assert report["tv_power_status"] == "on"


def test_registration_requires_its_own_tv_reports(tv):
    arm(tv)
    cec_controller._handle_monitor_line(
        player._cec_bindings(),
        "NOTICE: CEC client registered: logical address(es) = Recorder (1), physical address: 1.0.0.0",
    )
    tv.worker.tick()
    assert tv.worker.remaining() is None
    report = state.get_tv_state()
    assert report["active_source_age_sec"] is report["tv_power_age_sec"] is None


@pytest.mark.parametrize("change", ["intent", "playing", "paused", "queue"])
def test_standby_rechecks_playback_after_last_tv_read(tv, monkeypatch, change):
    arm(tv)
    entered, release = threading.Event(), threading.Event()
    read = state.get_tv_state

    def slow_read(*, blocking=True):
        snapshot = read(blocking=blocking)
        if blocking and player._CEC_CONTROLLER_WRITE_LOCK.locked():
            entered.set()
            assert release.wait(3)
        return snapshot

    monkeypatch.setattr(state, "get_tv_state", slow_read)
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(tv.worker.tick)
        try:
            assert entered.wait(2)
            if change == "queue":
                state.QUEUE.append({"url": "next"})
            else:
                player.claim_playback_intent()
                if change != "intent":
                    state.SESSION_STATE = change
        finally:
            release.set()
        result.result(timeout=3)
    assert OFF not in tv.pipe.getvalue()


@pytest.mark.parametrize(
    "frame",
    [
        ">> 1f:86:10:00",
        ">> 0f:86:10:00",
        ">> 01:82:10:00",
        ">> 18:82:10:00",
        ">> ff:82:10:00",
        ">> 1f:82:10:00:20",
        ">> 0f:82:10:00",
        "NOTICE: embedded >> 1f:82:10:00",
    ],
)
def test_request_or_invalid_source_cannot_authorize_standby(tv, frame):
    arm(tv)
    binding = player._cec_bindings()
    binding.on_playback_event = lambda event: None
    cec_controller._handle_monitor_line(binding, "TRAFFIC: [10] >> 8f:82:20:00")
    cec_controller._handle_monitor_line(binding, frame)
    tv.worker.tick()
    assert OFF not in tv.pipe.getvalue()


@pytest.mark.parametrize("frame", [">> 01:90:00:00", ">> 00:90:00", "NOTICE: text >> 01:90:00"])
def test_invalid_power_cannot_authorize_standby(tv, frame):
    arm(tv)
    observe(power="standby")
    cec_controller._handle_monitor_line(player._cec_bindings(), frame)
    tv.worker.tick()
    assert OFF not in tv.pipe.getvalue()


def test_idle_waits_for_fresh_inbound_confirmation_across_silent_source_period(tv):
    state.SETTINGS["tv_idle_standby_min"] = 1
    binding = player._cec_bindings()
    binding.on_playback_event = lambda event: None

    def receive(frame):
        cec_controller._handle_monitor_line(binding, "TRAFFIC: [1] " + frame)

    receive(">> 0f:81:10:00")
    for elapsed in (0, 20, 40, 60):
        tv.clock.t = 10 + elapsed
        receive(">> 01:90:00")
        receive("<< 1f:82:10:00")
        tv.worker.tick()
        assert OFF not in tv.pipe.getvalue()
    assert tv.worker.remaining() is None
    receive(">> 0f:81:10:00")
    tv.worker.tick()
    assert tv.pipe.getvalue().endswith(OFF)


@pytest.mark.parametrize("change", ["play", "input", "stale", "standby"])
def test_standby_fences_changes_after_controller_registration_wait(tv, monkeypatch, change):
    arm(tv)
    tv.worker._cycle.next_query = 90
    binding = player._cec_bindings()
    entered, release = threading.Event(), threading.Event()
    original = binding.controller_lock

    class GatedRegistration:
        def __enter__(self):
            original.acquire()
            if binding.write_lock.locked():
                entered.set()
                assert release.wait(3)

        def __exit__(self, *args):
            original.release()

    # Use an explicit physical address so checking the input needs no controller lock.
    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_LOCK", GatedRegistration())
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(tv.worker.tick)
        try:
            assert entered.wait(2)
            if change == "play":
                player.claim_playback_intent()
            elif change == "input":
                observe("2000")
            elif change == "standby":
                observe(power="standby")
            else:
                tv.clock.t += 30
        finally:
            release.set()
        result.result(timeout=3)
    assert OFF not in tv.pipe.getvalue()


def test_late_confirmation_cannot_trigger_long_expired_standby(tv):
    arm(tv)
    tv.clock.t += 31
    observe()
    tv.worker.tick()
    assert OFF not in tv.pipe.getvalue()
    assert tv.worker.remaining() == 60


def test_unconfirmed_tv_request_is_a_playback_hint_only(tv):
    binding = player._cec_bindings()
    events = []
    binding.on_playback_event = events.append
    cec_controller._handle_monitor_line(binding, "TRAFFIC: [2] >> 1f:86:10:00")
    assert not events
    cec_controller._handle_monitor_line(binding, "TRAFFIC: [3] >> 0f:86:10:00")
    assert events == ["returned"]
    report = TestClient(create_app(testing=True)).get("/tv/status").json()
    assert report["active_source_phys_addr"] == "1000"
    assert not report["active_source_fresh"]
    assert report["active_source_age_sec"] is None


@pytest.mark.parametrize("phase", ["refresh", "standby"])
def test_slow_writer_cannot_extend_idle_confirmation_window(tv, monkeypatch, phase):
    arm(tv)
    tv.clock.t += 20
    observe()
    entered, release = threading.Event(), threading.Event()
    lock = player._CEC_CONTROLLER_WRITE_LOCK

    class DelayedWrite:
        def __enter__(self):
            lock.acquire()
            if tv.pipe.getvalue().count(QUERY) == (3 if phase == "refresh" else 4):
                entered.set()
                assert release.wait(3)

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(player, "_CEC_CONTROLLER_WRITE_LOCK", DelayedWrite())
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(tv.worker.tick)
        try:
            assert entered.wait(2)
            tv.clock.t += 80
            observe()
        finally:
            release.set()
        result.result(timeout=3)
    assert OFF not in tv.pipe.getvalue()
    if phase == "refresh":
        assert tv.worker.remaining() == 60
