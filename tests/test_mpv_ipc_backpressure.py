# SPDX-License-Identifier: GPL-3.0-only
"""Focused concurrency, circuit-breaker, socket-generation, and coalescing tests for mpv_ipc."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from relaytv_app import mpv_ipc, qt_control_ipc


class _SwitchableUnixIpcServer:
    """Real AF_UNIX listener that can stall accepted connections or answer JSON IPC."""

    def __init__(self, sock_path: str, *, mode: str = "stall") -> None:
        self.sock_path = sock_path
        self._lock = threading.Lock()
        self._mode = mode
        self.accepted_count = 0
        self.first_accepted = threading.Event()
        self._accept_events: list[threading.Event] = []
        self._stalled_conns: list[socket.socket] = []
        self._stop = threading.Event()
        self.values: dict[str, Any] = {
            "pause": False,
            "time-pos": 42.5,
            "duration": 180.0,
            "volume": 85.0,
        }
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(sock_path)
        self._srv.listen(64)
        self._srv.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode

    def wait_for_accepts(self, target_count: int, *, timeout: float = 1.5) -> bool:
        ev = threading.Event()
        with self._lock:
            if self.accepted_count >= target_count:
                return True
            while len(self._accept_events) < target_count:
                self._accept_events.append(threading.Event())
            ev = self._accept_events[target_count - 1]
        return ev.wait(timeout=timeout)

    def _handle_healthy_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            buf = b""
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line.strip()
                    if not line:
                        continue
                    req = json.loads(line.decode("utf-8", "replace"))
                    rid = req.get("request_id")
                    cmd = req.get("command") or []
                    cmd_name = str(cmd[0] if cmd else "")
                    prop = str(cmd[1] if len(cmd) > 1 else "")
                    data = self.values.get(prop) if cmd_name == "get_property" else "ok"
                    reply = {"request_id": rid, "error": "success", "data": data}
                    try:
                        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                    except OSError:
                        return
                # Client sends one request or one pre-encoded batch per connection.
                if not buf:
                    break

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self.accepted_count += 1
                idx = self.accepted_count - 1
                mode = self._mode
                self.first_accepted.set()
                if idx < len(self._accept_events):
                    self._accept_events[idx].set()
                if mode == "stall":
                    # Hold accepted socket open without reading/replying to reproduce
                    # a wedged mpv event loop whose kernel socket still accepts clients.
                    self._stalled_conns.append(conn)
                    continue
            threading.Thread(
                target=self._handle_healthy_conn, args=(conn,), daemon=True
            ).start()

    def close(self, *, unlink: bool = True) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)
        with self._lock:
            stalled = list(self._stalled_conns)
            self._stalled_conns.clear()
        for c in stalled:
            try:
                c.close()
            except OSError:
                pass
        if unlink and os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


@pytest.fixture(autouse=True)
def _clean_ipc_backpressure_state() -> Any:
    mpv_ipc.reset_ipc_backpressure_state()
    yield
    mpv_ipc.reset_ipc_backpressure_state()


def test_stalled_unix_listener_bounds_concurrent_connections_fails_fast_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mpv_ipc, "_IPC_SLOT_WAIT_SEC", 0.03)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_BASE_COOLDOWN_SEC", 0.12)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_MAX_COOLDOWN_SEC", 0.24)

    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-hung-backpressure"))
    srv = _SwitchableUnixIpcServer(sock_path, mode="stall")
    try:
        # Wave 1: 16 simultaneous callers (single reads, multi-property batches, and commands)
        # hit a real AF_UNIX listener that accepts connections and stalls.
        start_gate = threading.Barrier(17)
        durations: list[float] = [0.0] * 16
        statuses: list[int] = [0] * 16

        def _worker(idx: int) -> None:
            start_gate.wait(timeout=2.0)
            t0 = time.monotonic()
            try:
                if idx % 3 == 0:
                    mpv_ipc.mpv_ipc_request_many(
                        sock_path,
                        [
                            {"command": ["get_property", "time-pos"]},
                            {"command": ["get_property", "pause"]},
                        ],
                        timeout=0.16,
                        attempts=2,
                        backoff=0.01,
                    )
                elif idx == 1:
                    mpv_ipc.mpv_ipc_request(
                        sock_path,
                        {"command": ["set_property", "pause", True]},
                        timeout=0.16,
                        attempts=2,
                        backoff=0.01,
                    )
                else:
                    mpv_ipc.mpv_ipc_request(
                        sock_path,
                        {"command": ["get_property", "volume"]},
                        timeout=0.16,
                        attempts=2,
                        backoff=0.01,
                    )
            except HTTPException as exc:
                statuses[idx] = exc.status_code
            finally:
                durations[idx] = time.monotonic() - t0

        threads = [
            threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(16)
        ]
        for t in threads:
            t.start()
        start_gate.wait(timeout=2.0)
        assert srv.first_accepted.wait(timeout=1.0)
        for t in threads:
            t.join(timeout=2.0)
            assert not t.is_alive()

        assert statuses == [409] * 16
        # Without backpressure + no-timeout-retry, 16 threads * 2 attempts = 32 connections.
        # With 1 read slot + 1 command slot, strictly <= 2 connections reach accept().
        wave1_accepted = srv.accepted_count
        assert 1 <= wave1_accepted <= 2
        fast_failed = [d for d in durations if d < 0.11]
        assert len(fast_failed) >= 14

        # Wave 2: While short per-endpoint breaker is open, bursts fail fast with 0 sockets.
        t_open = time.monotonic()
        for i in range(10):
            with pytest.raises(HTTPException) as exc_info:
                if i % 2 == 0:
                    mpv_ipc.mpv_ipc_request_many(
                        sock_path,
                        [{"command": ["get_property", "pause"]}],
                        timeout=0.5,
                        attempts=2,
                    )
                else:
                    mpv_ipc.mpv_ipc_request(
                        sock_path,
                        {"command": ["get_property", "pause"]},
                        timeout=0.5,
                        attempts=2,
                    )
            assert exc_info.value.status_code == 409
        assert (time.monotonic() - t_open) < 0.05
        assert srv.accepted_count == wave1_accepted

        # Wave 3: Cooldown expires while still stalled -> controlled half-open allows
        # strictly 1 probe socket while concurrent callers fail fast immediately.
        time.sleep(0.13)
        probe_gate = threading.Barrier(7)
        probe_statuses: list[int] = [0] * 6
        probe_durations: list[float] = [0.0] * 6

        def _probe_worker(idx: int) -> None:
            probe_gate.wait(timeout=2.0)
            t0 = time.monotonic()
            try:
                mpv_ipc.mpv_ipc_request_many(
                    sock_path,
                    [{"command": ["get_property", "time-pos"]}],
                    timeout=0.12,
                    attempts=2,
                )
            except HTTPException as exc:
                probe_statuses[idx] = exc.status_code
            finally:
                probe_durations[idx] = time.monotonic() - t0

        p_threads = [
            threading.Thread(target=_probe_worker, args=(i,), daemon=True)
            for i in range(6)
        ]
        for t in p_threads:
            t.start()
        probe_gate.wait(timeout=2.0)
        for t in p_threads:
            t.join(timeout=2.0)
            assert not t.is_alive()

        assert probe_statuses == [409] * 6
        assert srv.accepted_count == wave1_accepted + 1
        assert sum(1 for d in probe_durations if d < 0.05) == 5

        # Wave 4: Endpoint recovers; after backed-off cooldown, half-open probe succeeds,
        # closes the breaker, and full concurrent traffic succeeds cleanly.
        srv.set_mode("healthy")
        time.sleep(0.25)

        rec_single = mpv_ipc.mpv_ipc_request(
            sock_path,
            {"command": ["get_property", "volume"]},
            timeout=1.0,
        )
        assert rec_single["error"] == "success"
        assert rec_single["data"] == 85.0

        healthy_results: list[list[dict]] = [[] for _ in range(6)]
        h_gate = threading.Barrier(7)

        def _healthy_worker(idx: int) -> None:
            h_gate.wait(timeout=2.0)
            healthy_results[idx] = mpv_ipc.mpv_ipc_request_many(
                sock_path,
                [
                    {"command": ["get_property", "pause"]},
                    {"command": ["get_property", "time-pos"]},
                ],
                timeout=1.0,
            )

        h_threads = [
            threading.Thread(target=_healthy_worker, args=(i,), daemon=True)
            for i in range(6)
        ]
        for t in h_threads:
            t.start()
        h_gate.wait(timeout=2.0)
        for t in h_threads:
            t.join(timeout=2.0)
            assert not t.is_alive()

        for batch in healthy_results:
            assert [entry["data"] for entry in batch] == [False, 42.5]
    finally:
        srv.close()


def test_new_socket_generation_recovers_immediately_and_isolates_late_timeout_from_retired_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Long cooldown proves recovery happens via new socket generation, NOT cooldown expiry.
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_BASE_COOLDOWN_SEC", 5.0)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_MAX_COOLDOWN_SEC", 5.0)

    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-gen-switch"))
    gen1 = _SwitchableUnixIpcServer(sock_path, mode="stall")
    gen2: _SwitchableUnixIpcServer | None = None
    try:
        # Trip breaker on generation 1.
        with pytest.raises(HTTPException) as exc1:
            mpv_ipc.mpv_ipc_request(
                sock_path,
                {"command": ["get_property", "pause"]},
                timeout=0.06,
                attempts=1,
            )
        assert exc1.value.status_code == 409
        assert gen1.accepted_count == 1

        # Confirm generation 1 breaker is actively blocking with 0 connections.
        with pytest.raises(HTTPException):
            mpv_ipc.mpv_ipc_request(
                sock_path,
                {"command": ["get_property", "pause"]},
                timeout=0.5,
            )
        assert gen1.accepted_count == 1

        # Also test an in-flight thread on an older socket finishing late AFTER socket rotation.
        gen1.close(unlink=True)
        gen_mid = _SwitchableUnixIpcServer(sock_path, mode="stall")
        late_done = threading.Event()

        def _slow_old_gen_call() -> None:
            try:
                mpv_ipc.mpv_ipc_request(
                    sock_path,
                    {"command": ["get_property", "pause"]},
                    timeout=0.18,
                    attempts=1,
                )
            except HTTPException:
                pass
            finally:
                late_done.set()

        slow_t = threading.Thread(target=_slow_old_gen_call, daemon=True)
        slow_t.start()
        assert gen_mid.first_accepted.wait(timeout=1.0)

        # While slow_t is still blocked in recv() on gen_mid's accepted fd, unlink and
        # bind generation 2 at the exact same path (leave gen_mid's accepted fd open).
        os.unlink(sock_path)
        gen2 = _SwitchableUnixIpcServer(sock_path, mode="healthy")
        gen2.values["time-pos"] = 99.25

        # Generation 2 must work immediately (0ms wait) despite gen1's 5s breaker AND
        # gen_mid's stalled thread still in flight.
        t0 = time.monotonic()
        res = mpv_ipc.mpv_ipc_request_many(
            sock_path,
            [{"command": ["get_property", "time-pos"]}],
            timeout=1.0,
        )
        assert (time.monotonic() - t0) < 0.2
        assert res[0]["data"] == 99.25

        # Let slow_t time out on gen_mid; its late timeout must NOT trip gen2's breaker.
        assert late_done.wait(timeout=1.5)
        slow_t.join(timeout=1.0)
        gen_mid.close(unlink=False)

        after_late = mpv_ipc.mpv_ipc_request(
            sock_path,
            {"command": ["get_property", "time-pos"]},
            timeout=1.0,
        )
        assert after_late["data"] == 99.25
    finally:
        gen1.close(unlink=False)
        if gen2 is not None:
            gen2.close(unlink=True)


def test_mutating_command_never_retries_post_send_while_startup_refused_and_readonly_reset_retry(
    tmp_path: Path,
) -> None:
    # 1. Mutating single and batch commands MUST NOT retry once bytes were sent,
    #    even if the peer resets/drops the connection before acknowledging.
    rst_sock = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-cmd-rst"))
    if os.path.exists(rst_sock):
        os.unlink(rst_sock)
    rst_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    rst_srv.bind(rst_sock)
    rst_srv.listen(8)
    applied_single: list[list[Any]] = []
    applied_batch: list[list[Any]] = []
    stop_rst = threading.Event()

    def _rst_after_reading_prefix() -> None:
        rst_srv.settimeout(0.1)
        while not stop_rst.is_set():
            try:
                conn, _ = rst_srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                # Peek full command so mpv "applied" it, leave 1 byte unread so kernel
                # raises ECONNRESET on client recv() when server closes the socket!
                peeked = conn.recv(4096, socket.MSG_PEEK)
                if len(peeked) > 1:
                    _ = conn.recv(len(peeked) - 1)
                for line in peeked.decode("utf-8", "replace").splitlines():
                    if line.strip():
                        cmd = list(json.loads(line).get("command") or [])
                        if cmd and cmd[0] == "playlist-next":
                            applied_single.append(cmd)
                        elif cmd:
                            applied_batch.append(cmd)

    rst_thread = threading.Thread(target=_rst_after_reading_prefix, daemon=True)
    rst_thread.start()
    try:
        with pytest.raises(HTTPException) as single_exc:
            mpv_ipc.mpv_ipc_request(
                rst_sock,
                {"command": ["playlist-next", "force"]},
                timeout=0.5,
                attempts=3,
                backoff=0.01,
            )
        assert single_exc.value.status_code == 409
        assert applied_single == [["playlist-next", "force"]]

        with pytest.raises(HTTPException) as batch_exc:
            mpv_ipc.mpv_ipc_request_many(
                rst_sock,
                [
                    {"command": ["get_property", "pause"]},
                    {"command": ["seek", 10.0, "relative"]},
                ],
                timeout=0.5,
                attempts=3,
                backoff=0.01,
            )
        assert batch_exc.value.status_code == 409
        assert applied_batch == [
            ["get_property", "pause"],
            ["seek", 10.0, "relative"],
        ]
    finally:
        stop_rst.set()
        rst_srv.close()
        rst_thread.join(timeout=1.0)
        if os.path.exists(rst_sock):
            os.unlink(rst_sock)

    # 2. Startup race: stale bound socket file returning ECONNREFUSED BEFORE sendall
    #    MUST still retry (even for a mutating command) and succeed once new mpv binds.
    race_sock = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-startup-race"))
    if os.path.exists(race_sock):
        os.unlink(race_sock)
    dead_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead_listener.bind(race_sock)
    dead_listener.close()  # Leaves socket inode on disk -> connect() raises ECONNREFUSED.

    live_srv: _SwitchableUnixIpcServer | None = None

    def _delayed_rebind() -> None:
        nonlocal live_srv
        time.sleep(0.015)
        live_srv = _SwitchableUnixIpcServer(race_sock, mode="healthy")

    rebind_t = threading.Thread(target=_delayed_rebind, daemon=True)
    rebind_t.start()
    try:
        ack = mpv_ipc.mpv_ipc_request(
            race_sock,
            {"command": ["set_property", "pause", True]},
            timeout=0.5,
            attempts=5,
            backoff=0.015,
        )
        assert ack["error"] == "success"
    finally:
        rebind_t.join(timeout=1.0)
        if live_srv is not None:
            live_srv.close()
        elif os.path.exists(race_sock):
            os.unlink(race_sock)

    # 3. Pathological retry counts against a permanently refused socket remain bounded.
    refused_sock = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-bounded-retries"))
    if os.path.exists(refused_sock):
        os.unlink(refused_sock)
    dead2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead2.bind(refused_sock)
    dead2.close()
    try:
        t0 = time.monotonic()
        with pytest.raises(HTTPException) as bound_exc:
            mpv_ipc.mpv_ipc_request(
                refused_sock,
                {"command": ["get_property", "pause"]},
                timeout=0.08,
                attempts=100,
                backoff=0.05,
            )
        assert bound_exc.value.status_code == 409
        assert (time.monotonic() - t0) < 0.8
    finally:
        if os.path.exists(refused_sock):
            os.unlink(refused_sock)


def test_concurrent_missing_host_snapshot_reads_coalesce_and_reuse_fresh_ipc_safely(
    tmp_path: Path,
) -> None:
    sock_path = str(tmp_path / "coalesce-mpv.sock")
    Path(sock_path).write_text("", encoding="utf-8")

    cache = mpv_ipc.MpvPropertyCache()
    now_box = [1000.0]
    host_state: dict[str, Any] = {
        "pause": False,
        "path": "https://cdn.example/live.m3u8",
        "time-pos": None,
        "duration": None,
        "demuxer-cache-state": None,
    }
    live_ipc_values: dict[str, Any] = {
        "pause": False,
        "path": "https://cdn.example/live.m3u8",
        "time-pos": 33.5,
        "duration": None,  # Live stream legitimately has None duration.
        "demuxer-cache-state": {"cache-duration": 12.0},
    }

    in_ipc = threading.Event()
    release_ipc = threading.Event()
    ipc_calls: list[list[str]] = []
    ipc_lock = threading.Lock()

    def _ipc_many(payloads: list[dict], timeout: float = 0.5) -> list[dict]:
        props = [str(p["command"][1]) for p in payloads]
        with ipc_lock:
            ipc_calls.append(props)
            call_num = len(ipc_calls)
        if call_num == 1:
            in_ipc.set()
            assert release_ipc.wait(timeout=2.0)
        return [
            {"error": "success", "data": live_ipc_values.get(name)}
            for name in props
        ]

    def _call_get_many(
        props: list[str],
        *,
        fresh: bool = False,
        live_ipc_required: bool = True,
    ) -> dict[str, Any]:
        return mpv_ipc.get_properties_many(
            props,
            fresh=fresh,
            prefer_host=True,
            live_ipc_required=live_ipc_required,
            ipc_path=sock_path,
            runtime_snapshot=lambda: {
                "mpv_runtime_initialized": True,
                "mpv_runtime_sample_detail": "subprocess_runtime",
            },
            host_properties=lambda names: {n: host_state.get(n) for n in names},
            runtime_supports_property=lambda _n: True,
            cache_ttl_sec=lambda: 0.25,
            cache_stale_sec=lambda: 1.5,
            poll_ipc_timeout_sec=lambda: 0.6,
            cache_get_many=lambda names, max_age_sec, project_playback=False: cache.get_many(
                names,
                max_age_sec=max_age_sec,
                project_playback=project_playback,
                now=now_box[0],
            ),
            cache_update=lambda vals: cache.update(vals, now=now_box[0]),
            get_cached_path=lambda: cache.get("path", max_age_sec=60.0, now=now_box[0]),
            ipc_request_many=_ipc_many,
            project_properties=lambda vals: dict(vals),
        )

    single_cmd_calls = {"n": 0}

    def _call_get_single(prop: str) -> Any:
        def _cmd(cmd_list: list) -> dict:
            single_cmd_calls["n"] += 1
            name = str(cmd_list[1])
            return {"error": "success", "data": live_ipc_values.get(name)}

        return mpv_ipc.get_property(
            prop,
            prefer_host=True,
            live_ipc_required=True,
            cache_ttl_sec=lambda: 0.25,
            cache_stale_sec=lambda: 1.5,
            cache_get=lambda name, max_age: cache.get(name, max_age, now=now_box[0]),
            cache_update=lambda vals: cache.update(vals, now=now_box[0]),
            host_property=lambda name: host_state.get(name),
            runtime_supports_property=lambda _n: True,
            command_fn=_cmd,
            project_property=lambda _n, v: v,
        )

    full_props = ["pause", "path", "time-pos", "duration", "demuxer-cache-state"]
    subset_props = ["pause", "time-pos", "duration"]
    results: list[Any] = [None] * 9

    def _leader() -> None:
        results[0] = _call_get_many(full_props)

    t0 = threading.Thread(target=_leader, daemon=True)
    t0.start()
    assert in_ipc.wait(timeout=1.5)

    followers_entered = threading.Barrier(9)

    def _follower(idx: int) -> None:
        followers_entered.wait(timeout=1.5)
        if idx % 3 == 0:
            results[idx] = _call_get_single("time-pos")
        elif idx % 2 == 0:
            results[idx] = _call_get_many(subset_props)
        else:
            results[idx] = _call_get_many(full_props)

    f_threads = [
        threading.Thread(target=_follower, args=(i,), daemon=True)
        for i in range(1, 9)
    ]
    for t in f_threads:
        t.start()
    followers_entered.wait(timeout=1.5)
    # Give followers a brief scheduling slice so they genuinely join the in-flight batch.
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        with mpv_ipc._INFLIGHT_READS_LOCK:
            if sock_path in mpv_ipc._INFLIGHT_BATCH_READS or len(mpv_ipc._INFLIGHT_BATCH_READS) == 1:
                break
        time.sleep(0.002)
    time.sleep(0.01)

    release_ipc.set()
    t0.join(timeout=1.5)
    for t in f_threads:
        t.join(timeout=1.5)
        assert not t.is_alive()

    # All 9 concurrent missing-host-snapshot readers coalesced onto 1 IPC batch call!
    assert len(ipc_calls) == 1
    assert single_cmd_calls["n"] == 0
    assert results[0]["time-pos"] == 33.5
    assert results[0]["duration"] is None
    assert results[0]["demuxer-cache-state"] == {"cache-duration": 12.0}
    for i in range(1, 9):
        if i % 3 == 0:
            assert results[i] == 33.5
        else:
            assert results[i]["time-pos"] == 33.5
            assert results[i]["duration"] is None

    # Sequential missing-host-snapshot reads within cache_ttl reuse fresh IPC results
    # (including duration=None sampled from live IPC), while overlaying live host changes.
    host_state["pause"] = True
    reused = _call_get_many(full_props, fresh=False, live_ipc_required=True)
    reused_qt = _call_get_many(full_props, fresh=False, live_ipc_required=False)
    reused_single = _call_get_single("time-pos")
    assert len(ipc_calls) == 1
    assert single_cmd_calls["n"] == 0
    assert reused["pause"] is True
    assert reused["time-pos"] == 33.5
    assert reused["duration"] is None
    assert reused_qt["demuxer-cache-state"] == {"cache-duration": 12.0}
    assert reused_single == 33.5

    # fresh=True MUST bypass cached values and fetch live IPC immediately.
    live_ipc_values["time-pos"] = 48.0
    fresh_read = _call_get_many(subset_props, fresh=True, live_ipc_required=True)
    assert len(ipc_calls) == 2
    assert fresh_read["time-pos"] == 48.0

    # Cross-item host path switch invalidates cached media reuse immediately.
    host_state["path"] = "https://cdn.example/next-video.mp4"
    live_ipc_values["path"] = "https://cdn.example/next-video.mp4"
    live_ipc_values["time-pos"] = 0.5
    switched = _call_get_many(subset_props + ["path"], fresh=False, live_ipc_required=True)
    assert len(ipc_calls) == 3
    assert switched["path"] == "https://cdn.example/next-video.mp4"
    assert switched["time-pos"] == 0.5


def test_endpoint_gate_and_fresh_sample_state_stay_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mpv_ipc, "_IPC_MAX_ENDPOINTS", 8)
    for i in range(25):
        p = tmp_path / f"ep-{i}.sock"
        p.write_text("", encoding="utf-8")
        sig = mpv_ipc._stat_ipc_signature(str(p))
        assert sig is not None
        mpv_ipc._get_or_rotate_ipc_generation(str(p), sig)
        mpv_ipc._record_fresh_ipc_sampled_keys(
            str(p), [f"prop-{k}" for k in range(80)]
        )

    assert len(mpv_ipc._IPC_ENDPOINT_GATES) <= 8
    assert len(mpv_ipc._FRESH_IPC_SAMPLED_TS) <= 8
    for _sig, key_map in mpv_ipc._FRESH_IPC_SAMPLED_TS.values():
        assert len(key_map) <= mpv_ipc._IPC_MAX_SAMPLED_KEYS_PER_ENDPOINT
    assert len(mpv_ipc._INFLIGHT_BATCH_READS) == 0
    assert len(mpv_ipc._INFLIGHT_SINGLE_READS) == 0


def test_fresh_true_does_not_join_preexisting_inflight_read_and_single_gets_coalesce(
    tmp_path: Path,
) -> None:
    sock_path = str(tmp_path / "fresh-barrier.sock")
    Path(sock_path).write_text("", encoding="utf-8")
    cache = mpv_ipc.MpvPropertyCache()

    first_in_ipc = threading.Event()
    release_first = threading.Event()
    ipc_values = [10.0, 77.5]
    call_idx = {"n": 0}
    call_lock = threading.Lock()

    def _ipc_many(payloads: list[dict], timeout: float = 0.5) -> list[dict]:
        with call_lock:
            idx = call_idx["n"]
            call_idx["n"] += 1
        if idx == 0:
            first_in_ipc.set()
            assert release_first.wait(timeout=2.0)
        val = ipc_values[min(idx, len(ipc_values) - 1)]
        return [{"error": "success", "data": val} for _ in payloads]

    def _run_many(*, fresh: bool) -> dict[str, Any]:
        return mpv_ipc.get_properties_many(
            ["time-pos"],
            fresh=fresh,
            prefer_host=False,
            live_ipc_required=False,
            ipc_path=sock_path,
            runtime_snapshot=lambda: None,
            host_properties=lambda _n: {},
            runtime_supports_property=lambda _n: False,
            cache_ttl_sec=lambda: 0.5,
            cache_stale_sec=lambda: 1.5,
            poll_ipc_timeout_sec=lambda: 0.5,
            cache_get_many=lambda names, max_age_sec, project_playback=False: cache.get_many(
                names, max_age_sec=max_age_sec, project_playback=project_playback
            ),
            cache_update=lambda vals: cache.update(vals),
            get_cached_path=lambda: None,
            ipc_request_many=_ipc_many,
            project_properties=lambda vals: dict(vals),
        )

    bg_out: dict[str, Any] = {}
    t_bg = threading.Thread(
        target=lambda: bg_out.update(_run_many(fresh=False)), daemon=True
    )
    t_bg.start()
    assert first_in_ipc.wait(timeout=1.5)

    # fresh=True issued AFTER t_bg started must NOT reuse t_bg's pre-barrier sample (10.0).
    fresh_out: dict[str, Any] = {}
    t_fresh = threading.Thread(
        target=lambda: fresh_out.update(_run_many(fresh=True)), daemon=True
    )
    t_fresh.start()
    release_first.set()
    t_bg.join(timeout=1.5)
    t_fresh.join(timeout=1.5)

    assert call_idx["n"] == 2
    assert bg_out["time-pos"] == 10.0
    assert fresh_out["time-pos"] == 77.5

    # Concurrent standalone get_property calls for an uncached key coalesce into 1 command_fn call.
    single_cache = mpv_ipc.MpvPropertyCache()
    single_entered = threading.Event()
    single_release = threading.Event()
    single_calls = {"n": 0}

    def _slow_cmd(cmd: list) -> dict:
        with call_lock:
            single_calls["n"] += 1
            num = single_calls["n"]
        if num == 1:
            single_entered.set()
            assert single_release.wait(timeout=2.0)
        return {"error": "success", "data": 88.0}

    def _get_vol() -> Any:
        return mpv_ipc.get_property(
            "volume",
            prefer_host=True,
            live_ipc_required=True,
            cache_ttl_sec=lambda: 0.2,
            cache_stale_sec=lambda: 1.0,
            cache_get=lambda name, max_age: single_cache.get(name, max_age),
            cache_update=lambda vals: single_cache.update(vals),
            host_property=lambda _n: None,
            runtime_supports_property=lambda _n: True,
            command_fn=_slow_cmd,
            project_property=lambda _n, v: v,
        )

    vol_results: list[Any] = [None] * 6
    t_lead = threading.Thread(
        target=lambda: vol_results.__setitem__(0, _get_vol()), daemon=True
    )
    t_lead.start()
    assert single_entered.wait(timeout=1.5)

    gate = threading.Barrier(6)
    f_vols = [
        threading.Thread(
            target=lambda idx=i: (
                gate.wait(timeout=1.5),
                vol_results.__setitem__(idx, _get_vol()),
            ),
            daemon=True,
        )
        for i in range(1, 6)
    ]
    for t in f_vols:
        t.start()
    gate.wait(timeout=1.5)
    time.sleep(0.015)
    single_release.set()
    t_lead.join(timeout=1.5)
    for t in f_vols:
        t.join(timeout=1.5)

    assert single_calls["n"] == 1
    assert vol_results == [88.0] * 6
