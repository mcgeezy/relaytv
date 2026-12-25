# SPDX-License-Identifier: GPL-3.0-only
"""Registered-client TV commands, diagnostic history, and TV remote ingress."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import StringIO
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from relaytv_app import cec_controller as cec, player
from relaytv_app.config import runtime_config

pytestmark = pytest.mark.native

REGISTER = (
    "NOTICE: [ 123] CEC client registered: logical address(es) = Playback 3 (B), "
    "base device: TV (0), physical address: 2.1.0.0"
)
DISCONNECT = "NOTICE: [ 124] unregistering client: Playback 3 (B)"


def _proc():
    return SimpleNamespace(pid=43, poll=lambda: None, stdin=StringIO())


@pytest.fixture
def bus(monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC", "1")
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    monkeypatch.delenv("RELAYTV_CEC_ADAPTER", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player, "CEC_TV_ADDR", "5")  # legacy wake override is not the TV
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", _proc())
    monkeypatch.setattr(player, "_CEC_CONTROLLER_STATUS", cec.default_controller_status())
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    monkeypatch.setattr(player, "_CEC_MONITOR_THREAD", None)
    bus = player._cec_bindings()
    bus.on_tv_state = lambda **kw: None
    bus.on_playback_event = lambda action: None
    bus.reset_playback_events = lambda: None
    bus.on_remote_key = None
    bus.probe_status = lambda **kw: {}
    bus.start_monitor = lambda: pytest.fail("unexpected monitor startup")
    bus.popen_subprocess = bus.run_subprocess = lambda *a, **kw: pytest.fail("second client")
    cec._handle_monitor_line(bus, REGISTER)
    return bus


def test_commands_on_one_real_client_pipe(bus):
    # Consume exactly what cec-client would see. No bus observations are produced.
    child = "import sys; sys.stdout.writelines(sys.stdin)"
    with subprocess.Popen(
        [sys.executable, "-c", child], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as proc:
        bus.set_proc(proc)
        cec._handle_monitor_line(bus, REGISTER)
        for action, address in (
            ("wake", None),
            ("standby", None),
            ("volume_up", None),
            ("volume_down", None),
            ("mute", None),
            ("refresh", None),
            ("select_input", "1000"),
            ("select_input", "21:00"),
            ("select_input", "3.A.0.0"),
        ):
            assert cec.send_tv_command(bus, action, physical_address=address) == {"ok": True}
        assert cec.recent_traffic(bus) == []
        assert bus.controller_status["last_tx"] == ""
        stdout, _ = proc.communicate(timeout=3)
    assert stdout.splitlines() == [
        "tx b0:04",
        "tx b0:36",
        "tx b0:44:41",
        "tx b0:45",
        "tx b0:44:42",
        "tx b0:45",
        "tx b0:44:43",
        "tx b0:45",
        "tx b0:8f",
        "tx bf:85",
        "tx bf:86:10:00",
        "tx bf:82:21:00",
        "tx bf:86:3a:00",
    ]


@pytest.mark.parametrize(
    "address",
    [
        None,
        1000,
        "",
        "0000",
        "FFFF",
        "1020",
        "AB01",
        "3",
        "12345",
        "1..000",
        "３000",
        "g000",
        "1000\n",
        "10:00\ntx 0f:36",
    ],
)
def test_invalid_hdmi_input_never_reaches_pipe(bus, address):
    assert cec.send_tv_command(bus, "select_input", physical_address=address) == {
        "ok": False,
        "reason": "cec_invalid_physical_address",
    }
    assert bus.get_proc().stdin.getvalue() == ""


@pytest.mark.parametrize("action", ["tx b0:04", "wake\nq", "as", "", None, {}])
def test_no_raw_commands(bus, action):
    assert cec.send_tv_command(bus, action) == {"ok": False, "reason": "cec_invalid_action"}
    assert not bus.get_proc().stdin.getvalue()


@pytest.mark.parametrize("logical", ["", "0", "f", "10", "1\ntx 0f:36\n"])
def test_registered_non_tv_source_required(bus, logical):
    bus.controller_status["logical_addr"] = logical
    assert cec.send_tv_command(bus, "wake") == {
        "ok": False,
        "reason": "cec_source_address_unavailable",
    }
    assert not bus.get_proc().stdin.getvalue()


def test_no_fallback_on_missing_controller_or_pipe_failure(bus):
    proc = bus.get_proc()
    bus.set_proc(None)
    assert cec.send_tv_command(bus, "refresh") == {
        "ok": False,
        "reason": "cec_controller_unavailable",
    }
    bus.set_proc(proc)
    proc.stdin.close()
    assert cec.send_tv_command(bus, "standby") == {"ok": False, "reason": "cec_write_failed"}
    assert bus.controller_status["last_error"] == "cec_write_failed"


@pytest.mark.parametrize(
    "change,reason",
    [
        ("intent", "cec_intent_superseded"),
        ("disabled", "cec_monitor_disabled"),
        ("monitor", "cec_monitor_disabled"),
        ("port", "cec_adapter_mismatch"),
        ("stop", "cec_controller_changed"),
        ("process", "cec_controller_changed"),
        ("registration", "cec_controller_changed"),
        ("exit", "cec_controller_unavailable"),
    ],
)
def test_queued_standby_cannot_follow_a_changed_controller(bus, monkeypatch, change, reason):
    old = bus.get_proc()
    waiting = threading.Event()
    current = threading.Event()
    current.set()
    bus.intent_current = current.is_set
    lock = bus.write_lock

    class Writer:
        def __enter__(self):
            waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    bus.write_lock = Writer()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with lock:
            result = pool.submit(cec.send_tv_command, bus, "standby")
            assert waiting.wait(2)
            with bus.controller_lock:
                if change == "intent":
                    current.clear()
                elif change == "disabled":
                    monkeypatch.setenv("RELAYTV_CEC", "0")
                    runtime_config.refresh_from_env()
                elif change == "monitor":
                    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
                elif change == "port":
                    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec1")
                elif change == "stop":
                    bus.monitor_stop.set()
                elif change == "process":
                    bus.set_proc(_proc())  # same PID
                elif change == "registration":
                    cec._handle_monitor_line(bus, DISCONNECT)
                    cec._handle_monitor_line(bus, REGISTER)  # same process and addresses
                elif change == "exit":
                    old.poll = lambda: 1
        assert result.result(timeout=2) == {"ok": False, "reason": reason}
    assert old.stdin.getvalue() == bus.get_proc().stdin.getvalue() == ""


def test_inflight_write_does_not_block_monitor_or_publish_to_replacement(bus):
    writing = threading.Event()
    release = threading.Event()

    def write(data):
        writing.set()
        assert release.wait(3)

    bus.get_proc().stdin = SimpleNamespace(write=write, flush=lambda: None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(cec.send_tv_command, bus, "standby")
        try:
            assert writing.wait(2)
            assert bus.controller_lock.acquire(timeout=1)
            try:
                bus.set_proc(_proc())
                cec._handle_monitor_line(bus, REGISTER)
                cec._handle_monitor_line(bus, "TRAFFIC: [4] >> 0b:90:01")
            finally:
                bus.controller_lock.release()
        finally:
            release.set()
        assert result.result(timeout=2) == {"ok": False, "reason": "cec_controller_changed"}
    assert bus.controller_status["last_command_ok"] is None
    assert cec.recent_traffic(bus)[0]["frame"] == "0b:90:01"


def test_history_is_only_observed_safe_frames_and_copied_across_bindings(bus):
    start = time.time()
    for line in (
        "TRAFFIC: [ 4]\t<< BF:82:21:00",
        "TRAFFIC: [5] >> 0B:90:01",
        "TRAFFIC: [6] >> 0b:89:aa:bb",
        "TRAFFIC: [7] << bf:a0:00:11:22:ff",
        "TRAFFIC: [8] >> 0b:47:41:42",
        "TRAFFIC: [9] >> 0b:44:23",
        "TRAFFIC: [10] >> 0b:90:01:ff",
        "TRAFFIC: [11] >> 0b:90:00 text",
        "NOTICE: [12] private log >> 0b:90:00",
    ):
        cec._handle_monitor_line(bus, line)
    history = cec.recent_traffic(player._cec_bindings())
    assert len(history) == 2
    assert start <= history[0]["ts"] <= history[1]["ts"] <= time.time()
    assert history == [
        {"ts": history[0]["ts"], "direction": "tx", "frame": "bf:82:21:00"},
        {"ts": history[1]["ts"], "direction": "rx", "frame": "0b:90:01"},
    ]
    history[0]["frame"] = ""
    assert cec.recent_traffic(bus)[0]["frame"] == "bf:82:21:00"
    assert set(cec.cec_controller_status(bus)) == set(cec.default_controller_status()) | {
        "availability"
    }


def test_bounded_history_and_disconnect(bus):
    for n in range(123):
        cec._handle_monitor_line(bus, f"TRAFFIC: [{n}] >> 0b:90:0{n % 4}")
    history = cec.recent_traffic(bus)
    assert [item["frame"] for item in history] == [f"0b:90:0{n % 4}" for n in range(23, 123)]
    cec._handle_monitor_line(bus, DISCONNECT)
    assert cec.recent_traffic(bus) == []


def test_remote_keys_and_eof_through_reader(bus):
    keys = []
    bus.on_remote_key = keys.append
    lines = iter(
        [
            "TRAFFIC: [1] >> 0b:44:01",
            REGISTER,
            "TRAFFIC: [2] << 0b:44:01",
            "TRAFFIC: [3] >> 5b:44:02",
            "TRAFFIC: [4] >> 0f:44:03",
            "TRAFFIC: [5] >> 04:44:04",
            "TRAFFIC: [6] >> 0b:44",
            "TRAFFIC: [7] >> 0b:44:00:01",
            "TRAFFIC: [8] >> 0B:44:00",
            "TRAFFIC: [9] >> 0b:45:01",
            "TRAFFIC: [10] >> 5b:45",
            "TRAFFIC: [11] >> 0b:45",
            "NOTICE: [12] ignored >> 0b:44:01",
            DISCONNECT,
            "TRAFFIC: [13] >> 0b:45",
            REGISTER,
            "TRAFFIC: [14] >> 0b:44:4A",
        ]
    )

    history = []

    def read():
        line = next(lines, "")
        if not line:
            history.extend(cec.recent_traffic(bus))
            bus.monitor_stop.set()
        return line

    proc = _proc()
    proc.stdout = SimpleNamespace(readline=read)
    proc.poll = lambda: 0
    bus.popen_subprocess = lambda *a, **kw: nullcontext(proc)
    cec.monitor_loop(bus)
    assert keys == [0, None, 0x4A]
    assert [item["frame"] for item in history] == ["0b:44:4a"]
    assert cec.recent_traffic(bus) == []


def test_eof_retires_registration_before_slow_shutdown(bus):
    terminating = threading.Event()
    release = threading.Event()
    proc = _proc()
    proc.stdout = StringIO(f"{REGISTER}\nTRAFFIC: [1] >> 0b:90:01\n")

    def terminate():
        terminating.set()
        release.wait(3)
        proc.poll = lambda: 0

    proc.terminate = terminate
    bus.popen_subprocess = lambda *a, **kw: nullcontext(proc)
    with ThreadPoolExecutor(max_workers=1) as pool:
        monitor = pool.submit(cec.monitor_loop, bus)
        try:
            assert terminating.wait(2)
            assert cec.send_tv_command(bus, "standby") == {
                "ok": False,
                "reason": "cec_source_address_unavailable",
            }
            assert cec.recent_traffic(bus) == []
            assert proc.stdin.getvalue() == ""
        finally:
            bus.monitor_stop.set()
            release.set()
        monitor.result(timeout=2)


@pytest.mark.parametrize(
    "change,reason",
    [("process", "cec_controller_changed"), ("disabled", "cec_monitor_disabled")],
)
def test_transport_rechecked_after_slow_intent_check(bus, monkeypatch, change, reason):
    checking = threading.Event()
    release = threading.Event()
    old = bus.get_proc()

    def current():
        if (change == "process") == bus.write_lock.locked():
            checking.set()
            assert release.wait(3)
        return True

    bus.intent_current = current
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(cec.send_tv_command, bus, "standby")
        try:
            assert checking.wait(2)
            if change == "process":
                with bus.controller_lock:
                    bus.set_proc(_proc())
                    cec._handle_monitor_line(bus, REGISTER)
            else:
                monkeypatch.setenv("RELAYTV_CEC", "0")
                runtime_config.refresh_from_env()
        finally:
            release.set()
        assert result.result(timeout=2) == {"ok": False, "reason": reason}
    assert old.stdin.getvalue() == bus.get_proc().stdin.getvalue() == ""


def test_already_retired_command_never_queues_behind_a_blocked_writer(bus):
    bus.intent_current = lambda: False
    with ThreadPoolExecutor(max_workers=1) as pool:
        with bus.write_lock:
            result = pool.submit(cec.send_tv_command, bus, "standby")
            assert result.result(timeout=1) == {"ok": False, "reason": "cec_intent_superseded"}
    assert not bus.get_proc().stdin.getvalue()
