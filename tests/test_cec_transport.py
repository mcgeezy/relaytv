# SPDX-License-Identifier: GPL-3.0-only
"""CEC outbound command delivery, adapter ownership and shared probe."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import StringIO
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from relaytv_app import cec_controller as cec, devices, player, routes, state
from relaytv_app.config import runtime_config
from relaytv_app.routes.devices import get_devices

pytestmark = pytest.mark.native


@pytest.fixture
def bus(monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC", "1")
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    monkeypatch.delenv("RELAYTV_CEC_ADAPTER", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(player, "CEC_TV_ADDR", "0")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    monkeypatch.setattr(player, "_CEC_MONITOR_THREAD", None)
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    monkeypatch.setattr(player, "_CEC_CONTROLLER_STATUS", cec.default_controller_status())
    monkeypatch.setattr(player, "_CEC_AVAILABILITY_STATUS", cec.default_availability_status())
    bindings = player._cec_bindings()
    bindings.start_monitor = lambda: None
    bindings.run_subprocess = lambda *a, **kw: pytest.fail("unexpected fallback")
    bindings.popen_subprocess = lambda *a, **kw: pytest.fail("unexpected monitor")
    bindings.on_tv_state = lambda **kw: None
    bindings.reset_playback_events = lambda: None
    bindings.controller_status.update(logical_addr="4", phys_addr="2130")
    return bindings


def _connect(bus):
    pipe = StringIO()
    bus.set_proc(SimpleNamespace(pid=12, stdin=pipe, poll=lambda: None))
    return pipe


@pytest.mark.parametrize(
    "wake,switch,expected",
    [
        (True, True, "tx 40:04\ntx 4f:82:21:30\n"),
        (True, False, "tx 40:04\n"),
        (False, True, "tx 4f:82:21:30\n"),
        (False, False, ""),
    ],
)
def test_controller_command_modes(bus, wake, switch, expected):
    pipe = _connect(bus)
    cec.tv_on_and_switch(bus, wake=wake, switch=switch)
    assert pipe.getvalue() == expected


@pytest.mark.parametrize(
    "logical,phys",
    [
        ("", "1000"),
        ("f", "1000"),
        ("1\nas", "1000"),
        ("1", ""),
        ("1", "ffff"),
        ("1", "0000"),
        ("1", "1020"),
        ("1", "1000\nas"),
    ],
)
def test_switch_only_requires_registered_source(bus, logical, phys):
    pipe = _connect(bus)
    bus.controller_status.update(logical_addr=logical, phys_addr=phys)
    cec.tv_on_and_switch(bus, wake=False)
    assert pipe.getvalue() == ""
    assert bus.controller_status["last_command_state"] == "skipped"
    assert bus.controller_status["last_error"] == "cec_source_address_unavailable"


def test_switch_only_never_starts_or_wakes(bus, monkeypatch):
    bus.start_monitor = lambda: pytest.fail("must use an existing registration")
    cec.tv_on_and_switch(bus, wake=False)
    assert bus.controller_status["last_error"] == "cec_controller_unavailable"
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
    pipe = _connect(bus)
    cec.tv_on_and_switch(bus, wake=False)
    assert pipe.getvalue() == ""
    assert bus.controller_status["last_error"] == "cec_monitor_disabled"


@pytest.mark.parametrize(
    "target,switch,expected",
    [
        ("0", True, ["on 0", "as", "q"]),
        ("5", False, ["on 5"]),
        ("0\nstandby 0", True, ["on 0", "as", "q"]),
    ],
)
def test_fallback_child_consumes_commands(bus, target, switch, expected):
    # Match cec-client's single-command exit, and record only consumed lines.
    child = """
import sys
for line in sys.stdin:
    print(line.strip())
    if '-s' in sys.argv or line.strip() == 'q':
        break
"""
    consumed = []

    def run(cmd, **kwargs):
        assert cmd[0] == "cec-client"
        assert 0 < kwargs["timeout"] <= 6
        result = subprocess.run([sys.executable, "-c", child, *cmd[1:]], **kwargs)
        consumed.extend(result.stdout.splitlines())
        return result

    bus.get_tv_addr = lambda: target
    bus.run_subprocess = run
    cec.tv_on_and_switch(bus, switch=switch)
    assert consumed == expected
    assert bus.controller_status["last_command_state"] == "completed"
    assert bus.controller_status["last_command"] == ("on 0\nas" if switch else "on 5")


@pytest.fixture
def ports(monkeypatch):
    calls = []

    def run(args, **kw):
        assert args == ["cec-client", "-l"]
        calls.append(args)
        return SimpleNamespace(
            stdout="adapter: Kernel\ncom port: /dev/cec8\ncom port: /dev/ttyACM0\ncom port: -s",
            stderr="",
            returncode=0,
        )

    monkeypatch.setattr(devices, "list_cec_devices", lambda: ["/dev/cec8", "/dev/cec9"])
    monkeypatch.setattr(devices.os, "access", lambda path, mode: path != "/dev/cec9")
    monkeypatch.setattr(devices.subprocess, "run", run)
    return calls


def test_shared_probe_for_devices_and_tv_status(bus, ports, monkeypatch):
    monkeypatch.setattr(devices, "_discover_uncached", lambda **kw: {})
    monkeypatch.setattr(devices, "_discover_cache_key", lambda: ("test-cec",))
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/ttyACM0")
    info = get_devices()
    status = routes.tv_status()["cec_controller"]["availability"]
    assert len(ports) == 1
    assert info["cec_devices"] == status["devices"] == ["/dev/cec8", "/dev/cec9", "/dev/ttyACM0"]
    assert info["cec_adapters_reported"] == status["adapters_reported"]
    assert info["cec_selected_adapter"] == status["selected_adapter"] == "/dev/ttyACM0"
    assert status["available"] is True
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec8")
    assert routes.tv_status()["cec_controller"]["availability"]["selected_adapter"] == "/dev/cec8"
    assert get_devices()["cec_selected_adapter"] == "/dev/cec8"
    assert len(ports) == 2
    get_devices(refresh=True)
    routes.tv_status()
    assert len(ports) == 3


def test_shared_device_nodes_have_no_index_cutoff(monkeypatch):
    monkeypatch.setattr(devices.os, "listdir", lambda _: ["cec20", "cec6", "cec1", "cec-test"])
    assert (
        cec.cec_device_nodes()
        == devices.list_cec_devices()
        == ["/dev/cec1", "/dev/cec6", "/dev/cec20"]
    )


def _monitor_once(bus, commands):
    def read():
        bus.monitor_stop.set()
        return ""

    def popen(cmd, **kw):
        commands.append(cmd)
        return nullcontext(
            SimpleNamespace(pid=1, stdout=SimpleNamespace(readline=read), poll=lambda: 0)
        )

    bus.popen_subprocess = popen
    cec.monitor_loop(bus)


def test_selected_port_is_applied_to_all_clients(bus, ports, monkeypatch):
    commands = []
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/ttyACM0")
    bus.run_subprocess = lambda cmd, **kw: commands.append(cmd) or SimpleNamespace(returncode=0)
    cec.tv_on_and_switch(bus)
    cec.tv_on_and_switch(bus, switch=False)
    _monitor_once(bus, commands)
    assert commands == [
        ["cec-client", "-d", "1", "/dev/ttyACM0"],
        ["cec-client", "-s", "-d", "1", "/dev/ttyACM0"],
        ["cec-client", "-d", bus.get_monitor_log_level(), "/dev/ttyACM0"],
    ]
    assert len(ports) == 1


@pytest.mark.parametrize("port", ["/dev/cec0", "/dev/cec9", "-s", "/dev/cec8\nas", "Kernel", "Linux"])
def test_invalid_port_never_falls_back_to_auto(bus, ports, monkeypatch, port):
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", port)
    status = cec.cec_probe_status(bus)
    assert status["available"] is False
    assert status["last_error"] == (
        "cec_adapter_permission_denied" if port == "/dev/cec9" else "cec_adapter_not_found"
    )
    cec.tv_on_and_switch(bus)
    assert bus.controller_status["last_command_state"] == "skipped"
    monkeypatch.setattr(bus.monitor_stop, "wait", lambda delay: True)
    cec.monitor_loop(bus)
    assert bus.controller_status["last_error"] == status["last_error"]


def test_port_change_does_not_reuse_another_adapter(bus, monkeypatch):
    pipe = _connect(bus)
    bus.get_proc().args = ["cec-client", "-d", "15", "/dev/cec8"]
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec8")
    cec.tv_on_and_switch(bus)
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec9")
    cec.tv_on_and_switch(bus)
    assert pipe.getvalue() == "tx 40:04\ntx 4f:82:21:30\n"
    assert bus.controller_status["last_error"] == "cec_adapter_mismatch"


def test_monitor_start_waits_for_fallback_without_blocking_status(bus):
    running = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    order = []
    lock = bus.write_lock

    class ObservedLock:
        def __enter__(self):
            if running.is_set():
                waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    def run(*a, **kw):
        running.set()
        assert release.wait(3)
        order.append("fallback exit")
        return SimpleNamespace(returncode=0)

    bus.write_lock = ObservedLock()
    bus.run_subprocess = run
    fallback = threading.Thread(target=cec.send_one_shot, args=(bus, "on 0\nas\n"))
    monitor = threading.Thread(target=_monitor_once, args=(bus, order))
    fallback.start()
    try:
        assert running.wait(2)
        assert bus.controller_lock.acquire(timeout=1)
        bus.controller_lock.release()
        bus.set_monitor_thread(monitor)
        monitor.start()
        assert waiting.wait(2)
    finally:
        release.set()
        fallback.join(3)
        if monitor.ident is not None:
            monitor.join(3)
    assert not monitor.is_alive() and not fallback.is_alive()
    assert order == ["fallback exit", ["cec-client", "-d", bus.get_monitor_log_level()]]


def test_monitor_starting_precludes_second_owner(bus):
    bus.set_monitor_thread(threading.current_thread())
    cec.send_one_shot(bus, "on 0\nas\n")
    assert bus.controller_status["last_error"] == "cec_controller_busy"


@pytest.fixture
def paused(bus, monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC_AUTO_ON_SWITCH", "1")
    monkeypatch.setattr(state, "SETTINGS", {"tv_takeover_enabled": "1"})
    monkeypatch.setattr(state, "TV_STATE", {"confidence": {}})
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.test/clip"})
    monkeypatch.setattr(state, "SESSION_STATE", "paused")
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", "user")
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a: True)
    monkeypatch.setattr(player, "mpv_set_result", lambda *a: {"error": "success"})
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a: None)
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 42)
    monkeypatch.setattr(player, "start_cec_monitor", lambda: None)
    return bus


@pytest.mark.parametrize("mode", ["wake_and_switch", "wake_only", "switch_only", "fallback"])
def test_retired_resume_waiting_for_writer_cannot_control_tv(paused, monkeypatch, mode):
    calls = []
    if mode == "fallback":
        pipe = StringIO()
        monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
        monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec8")
        monkeypatch.setattr(
            player,
            "cec_probe_status",
            lambda **kw: (
                calls.append("probe") or {"available": True, "selected_adapter": "/dev/cec8"}
            ),
        )
    else:
        pipe = _connect(paused)
        monkeypatch.setitem(state.SETTINGS, "tv_takeover_mode", mode)
    monkeypatch.setattr(
        player.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0),
    )
    waiting = threading.Event()
    lock = paused.write_lock

    class ObservedLock:
        def __enter__(self):
            waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(player, "_CEC_CONTROLLER_WRITE_LOCK", ObservedLock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        with lock:
            resume = pool.submit(routes.resume)
            assert waiting.wait(2)
            assert not player.MPV_LOCK.locked()
            pool.submit(player.retire_playback_intents, "stop").result(timeout=2)
        assert resume.result(timeout=2)["ok"]
    assert pipe.getvalue() == ""
    assert calls == []
    assert paused.controller_status["last_error"] == "cec_intent_superseded"


def test_retired_resume_during_adapter_probe_cannot_launch_fallback(paused, monkeypatch):
    port = "/dev/cec8"
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", port)
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
    probing = threading.Event()
    release = threading.Event()
    launches = []

    def probe(**kwargs):
        probing.set()
        assert release.wait(3)
        return {"available": True, "selected_adapter": port}

    monkeypatch.setattr(player, "cec_probe_status", probe)
    monkeypatch.setattr(
        player.subprocess,
        "run",
        lambda cmd, **kw: launches.append(cmd) or SimpleNamespace(returncode=0),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        resume = pool.submit(routes.resume)
        try:
            assert probing.wait(2)
            pool.submit(player.claim_playback_intent).result(timeout=2)
        finally:
            release.set()
        assert resume.result(timeout=2)["ok"]
    assert launches == []
    assert paused.controller_status["last_error"] == "cec_intent_superseded"


def test_disconnect_retries_missing_pinned_adapter_and_recovers(bus, monkeypatch):
    port = "/dev/cec8"
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", port)
    commands = []
    delays = []
    probes = iter(
        [
            {"available": True, "selected_adapter": port},
            {"available": False, "last_error": "cec_adapter_not_found"},
            {"available": True, "selected_adapter": port},
        ]
    )

    def probe(*, force):
        assert force == bool(delays)
        return next(probes)

    bus.probe_status = probe

    def wait(delay):
        delays.append(delay)
        assert len(delays) <= 2
        if len(delays) == 1:
            monkeypatch.delenv("RELAYTV_CEC_ADAPTER")
        return False

    def popen(cmd, **kw):
        commands.append(cmd)
        if len(commands) == 2:
            bus.monitor_stop.set()
        return nullcontext(SimpleNamespace(pid=len(commands), stdout=StringIO(), poll=lambda: 0))

    monkeypatch.setattr(bus.monitor_stop, "wait", wait)
    bus.popen_subprocess = popen
    cec.monitor_loop(bus)
    assert commands == [["cec-client", "-d", bus.get_monitor_log_level(), port]] * 2
    assert len(delays) == 2 and 0 < delays[0] < delays[1] <= 30
    assert bus.controller_status["restart_count"] == 2


def test_retired_resume_leaves_controller_wait_without_queueing(paused, monkeypatch):
    waiting = threading.Event()
    release = threading.Event()

    # Block inside the real controller startup poll until a controller arrives.
    def sleep(_delay):
        waiting.set()
        assert release.wait(3)

    monkeypatch.setattr(cec, "time", SimpleNamespace(time=cec.time.time, sleep=sleep))
    paused.set_monitor_thread(threading.current_thread())
    with ThreadPoolExecutor(max_workers=2) as pool:
        with paused.write_lock:
            resume = pool.submit(routes.resume)
            try:
                assert waiting.wait(2)
                pool.submit(player.retire_playback_intents, "stop").result(timeout=2)
                pipe = _connect(paused)
            finally:
                release.set()
            # A stale command must not wait behind an unrelated writer.
            assert resume.result(timeout=1)["ok"]
    assert pipe.getvalue() == ""
    assert paused.controller_status["last_error"] == "cec_intent_superseded"


def test_stop_interrupts_missing_adapter_backoff(bus, monkeypatch):
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec8")
    bus.probe_status = lambda **kw: {"available": False, "last_error": "cec_adapter_not_found"}
    waiting = threading.Event()
    wait = bus.monitor_stop.wait

    def observe_wait(delay):
        waiting.set()
        return wait(delay)

    monkeypatch.setattr(bus.monitor_stop, "wait", observe_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        monitor = pool.submit(cec.monitor_loop, bus)
        try:
            assert waiting.wait(2)
        finally:
            cec.stop_cec_monitor(bus)
        monitor.result(timeout=1)
    assert bus.controller_status["last_error"] == "cec_adapter_not_found"


@pytest.mark.parametrize("fallback", [False, True])
def test_inflight_cec_io_does_not_hold_playback_locks(paused, monkeypatch, fallback):
    entered = threading.Event()
    release = threading.Event()

    def blocked(*a, **kw):
        entered.set()
        assert release.wait(3)
        return SimpleNamespace(returncode=0)

    if fallback:
        monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
        monkeypatch.setattr(player.subprocess, "run", blocked)
    else:
        _connect(paused)
        paused.get_proc().stdin = SimpleNamespace(write=blocked, flush=lambda: None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        resume = pool.submit(routes.resume)
        try:
            assert entered.wait(2)
            assert not player.MPV_LOCK.locked()
            pool.submit(player.retire_playback_intents, "stop").result(timeout=1)
        finally:
            release.set()
        assert resume.result(timeout=2)["ok"]
    assert paused.controller_status["last_command_ok"] is True


def test_linux_virtual_port_preserves_pinned_device_and_rejects_second_node(bus, monkeypatch):
    monkeypatch.setattr(devices, "list_cec_devices", lambda: ["/dev/cec0", "/dev/cec1"])
    monkeypatch.setattr(devices.os, "access", lambda path, mode: True)
    monkeypatch.setattr(
        devices.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            stdout="device: 1\ncom port: Linux\n", stderr="", returncode=0
        ),
    )
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec0")
    info = cec.cec_probe_status(bus)
    assert info["selected_adapter"] == "/dev/cec0" and info["available"]
    assert "Linux" not in info["devices"]
    commands = []
    bus.run_subprocess = lambda cmd, **kw: commands.append(cmd) or SimpleNamespace(returncode=0)
    cec.tv_on_and_switch(bus)
    _monitor_once(bus, commands)
    assert [cmd[-1] for cmd in commands] == ["Linux", "Linux"]
    pipe = _connect(bus)
    bus.get_proc().args = commands[-1]
    bus.controller_status.update(logical_addr="1", phys_addr="1000")
    cec.tv_on_and_switch(bus)
    assert pipe.getvalue() == "tx 10:04\ntx 1f:82:10:00\n"

    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec1")
    assert cec.cec_probe_status(bus)["last_error"] == "cec_adapter_unsupported"
    cec.tv_on_and_switch(bus)
    assert bus.controller_status["last_error"] == "cec_adapter_mismatch"
    bus.set_proc(None)
    cec.tv_on_and_switch(bus)
    assert len(commands) == 2


@pytest.mark.parametrize("retire", ["unregister", "exit", "stop", "adapter"])
def test_tv_status_reuses_only_live_monitor_probe(bus, ports, monkeypatch, retire):
    _connect(bus)
    cec._handle_monitor_line(bus, "NOTICE: CEC client registered: Playback 1 (4)")
    first = routes.tv_status()["cec_controller"]["availability"]
    assert first["available"] and len(ports) == 1
    first["devices"].clear()
    # Expire the shared device cache as it would after ten seconds.
    devices._CEC_CACHE.invalidate()
    current = routes.tv_status()["cec_controller"]["availability"]
    assert "/dev/cec8" in current["devices"]
    current["devices"].clear()
    assert "/dev/cec8" in routes.tv_status()["cec_controller"]["availability"]["devices"]
    assert len(ports) == 1

    if retire == "unregister":
        cec._handle_monitor_line(bus, "NOTICE: unregistering client: Playback 1 (4)")
    elif retire == "exit":
        bus.get_proc().poll = lambda: 1
    elif retire == "stop":
        bus.monitor_stop.set()
    else:
        bus.get_proc().args = ["cec-client", "-d", "15", "/dev/cec9"]
        monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec9")
    status = routes.tv_status()["cec_controller"]["availability"]
    assert len(ports) == 2
    if retire == "adapter":
        assert status["last_error"] == "cec_adapter_permission_denied"


def test_tv_status_retries_failed_probe_and_honors_adapter_change(bus, ports, monkeypatch):
    _connect(bus)
    cec._handle_monitor_line(bus, "NOTICE: CEC client registered: Playback 1 (4)")
    monkeypatch.setattr(devices.os, "access", lambda path, mode: False)
    assert not routes.tv_status()["cec_controller"]["availability"]["available"]
    monkeypatch.setattr(devices.os, "access", lambda path, mode: True)
    devices._CEC_CACHE.invalidate()
    assert routes.tv_status()["cec_controller"]["availability"]["available"]
    assert len(ports) == 2

    # A forced inventory refresh for a different port cannot authorize reuse
    # while the old process still owns the original port.
    monkeypatch.setenv("RELAYTV_CEC_ADAPTER", "/dev/cec8")
    assert player.cec_probe_status(force=True)["selected_adapter"] == "/dev/cec8"
    devices._CEC_CACHE.invalidate()
    routes.tv_status()
    assert len(ports) == 4


def test_auto_monitor_restart_refreshes_inventory(bus, ports, monkeypatch):
    assert player.cec_available()
    snapshots = []

    def popen(cmd, **kwargs):
        lines = iter(["NOTICE: CEC client registered: Playback 1 (4)"])
        proc = SimpleNamespace(pid=9, args=cmd, poll=lambda: None)

        def read():
            line = next(lines, "")
            if not line:
                snapshots.append(routes.tv_status()["cec_controller"]["availability"])
                if len(snapshots) == 2:
                    bus.monitor_stop.set()
                proc.poll = lambda: 0
            return line

        proc.stdout = SimpleNamespace(readline=read)
        return nullcontext(proc)

    bus.popen_subprocess = popen
    monkeypatch.setattr(bus.monitor_stop, "wait", lambda delay: False)
    cec.monitor_loop(bus)
    assert len(snapshots) == len(ports) == 2
    assert all(snapshot["available"] for snapshot in snapshots)
