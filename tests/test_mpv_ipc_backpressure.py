# SPDX-License-Identifier: GPL-3.0-only
"""Focused concurrency, circuit-breaker, socket-generation, and coalescing tests for mpv_ipc."""

from __future__ import annotations

import errno
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi import HTTPException

from relaytv_app import mpv_ipc, qt_control_ipc


def test_prolonged_read_outage_keeps_backoff_bounded():
    gen = mpv_ipc._EndpointGeneration(None)
    start = time.monotonic()
    for epoch in range(1100):
        gen.release_slot(is_readonly=True, is_probe=True, stall_epoch=epoch, ok=False, stalled=True)
    assert start + mpv_ipc._IPC_BREAKER_MAX_COOLDOWN_SEC <= gen.read_lane.open_until_mono
    assert gen.read_lane.open_until_mono <= time.monotonic() + mpv_ipc._IPC_BREAKER_MAX_COOLDOWN_SEC


class _SwitchableUnixIpcServer:
    """Real AF_UNIX listener that either stalls accepted sockets or replies to JSON IPC."""

    def __init__(self, sock_path: str, *, mode: str = "stall") -> None:
        self.sock_path = sock_path
        self._lock = threading.Lock()
        self._mode = mode
        self.accepted_count = 0
        self.first_accepted = threading.Event()
        self._stalled: list[socket.socket] = []
        self._stop = threading.Event()
        self.values: dict[str, Any] = {"pause": False, "time-pos": 42.5, "volume": 85.0}
        self.reply_delay_sec = 0.0
        self.on_command = None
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

    def _reply(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            buf = b""
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if not raw.strip():
                        continue
                    req = json.loads(raw.decode("utf-8", "replace"))
                    if self.reply_delay_sec > 0:
                        time.sleep(self.reply_delay_sec)
                    cmd = req.get("command") or []
                    if self.on_command:
                        error, data = self.on_command(cmd)
                    else:
                        error = "success"
                        data = self.values.get(str(cmd[1])) if cmd[:1] == ["get_property"] else "ok"
                    msg = {"request_id": req.get("request_id"), "error": error, "data": data}
                    conn.sendall((json.dumps(msg) + "\n").encode("utf-8"))
                if not buf:
                    return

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
                self.first_accepted.set()
                if self._mode == "stall":
                    self._stalled.append(conn)
                    continue
            threading.Thread(target=self._reply, args=(conn,), daemon=True).start()

    def close(self, *, unlink: bool = True) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)
        with self._lock:
            stalled, self._stalled = list(self._stalled), []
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


class _PropsHarness:
    def __init__(self, ipc_path: str) -> None:
        self.ipc_path = ipc_path
        self.cache = mpv_ipc.MpvPropertyCache()
        self.now = 1000.0
        self.host: dict[str, Any] = {}
        self.live: dict[str, Any] = {}
        self.batch_calls: list[list[str]] = []
        self.single_calls: list[str] = []
        self.lock = threading.Lock()
        self.on_batch: Callable[[int, list[str]], dict[str, Any] | None] | None = None

    def _ipc_many(self, payloads: list[dict], timeout: float = 0.5) -> list[dict]:
        props = [str(p["command"][1]) for p in payloads]
        with self.lock:
            self.batch_calls.append(props)
            n = len(self.batch_calls)
        override = self.on_batch(n, props) if self.on_batch is not None else None
        src = override if isinstance(override, dict) else self.live
        return [{"error": "success", "data": src.get(p)} for p in props]

    def _cmd_single(self, cmd: list) -> dict:
        prop = str(cmd[1])
        with self.lock:
            self.single_calls.append(prop)
        return {"error": "success", "data": self.live.get(prop)}

    def get_many(
        self,
        props: list[str],
        *,
        fresh: bool = False,
        prefer_host: bool = True,
        live_ipc_required: bool = True,
    ) -> dict[str, Any]:
        return mpv_ipc.get_properties_many(
            props,
            fresh=fresh,
            prefer_host=prefer_host,
            live_ipc_required=live_ipc_required,
            ipc_path=self.ipc_path,
            runtime_snapshot=lambda: {
                "mpv_runtime_initialized": True,
                "mpv_runtime_sample_detail": "subprocess_runtime",
            },
            host_properties=lambda names: {n: self.host.get(n) for n in names},
            runtime_supports_property=lambda _n: True,
            cache_ttl_sec=lambda: 0.5,
            cache_stale_sec=lambda: 1.5,
            poll_ipc_timeout_sec=lambda: 0.5,
            cache_get_many=lambda names, max_age_sec, project_playback=False: self.cache.get_many(
                names, max_age_sec=max_age_sec, project_playback=project_playback, now=self.now
            ),
            cache_update=lambda vals: self.cache.update(vals, now=self.now),
            get_cached_path=lambda: self.cache.get("path", max_age_sec=60.0, now=self.now),
            ipc_request_many=self._ipc_many,
            project_properties=lambda vals: dict(vals),
        )

    def get_one(self, prop: str, *, live_ipc_required: bool = True, ipc_path: str = "") -> Any:
        return mpv_ipc.get_property(
            prop,
            prefer_host=True,
            live_ipc_required=live_ipc_required,
            ipc_path=ipc_path,
            cache_ttl_sec=lambda: 0.5,
            cache_stale_sec=lambda: 1.5,
            cache_get=lambda name, max_age: self.cache.get(name, max_age, now=self.now),
            cache_update=lambda vals: self.cache.update(vals, now=self.now),
            host_property=lambda name: self.host.get(name),
            runtime_supports_property=lambda _n: True,
            command_fn=self._cmd_single,
            project_property=lambda _n, v: v,
        )


@pytest.fixture(autouse=True)
def _clean_ipc_backpressure_state() -> Any:
    mpv_ipc.reset_ipc_backpressure_state()
    yield
    mpv_ipc.reset_ipc_backpressure_state()


def _run_parallel(count: int, fn: Callable[[int], None]) -> list[float]:
    gate = threading.Barrier(count + 1)
    durations = [0.0] * count

    def _entry(idx: int) -> None:
        gate.wait(timeout=2.0)
        t0 = time.monotonic()
        try:
            fn(idx)
        finally:
            durations[idx] = time.monotonic() - t0

    threads = [threading.Thread(target=_entry, args=(i,), daemon=True) for i in range(count)]
    for t in threads:
        t.start()
    gate.wait(timeout=2.0)
    for t in threads:
        t.join(timeout=2.0)
        assert not t.is_alive()
    return durations


def test_stalled_unix_listener_bounds_connections_fails_fast_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mpv_ipc, "_IPC_SLOT_WAIT_SEC", 0.03)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_BASE_COOLDOWN_SEC", 0.12)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_MAX_COOLDOWN_SEC", 0.24)
    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-hung"))
    srv = _SwitchableUnixIpcServer(sock_path, mode="stall")
    try:
        statuses = [0] * 16

        def _wave1(idx: int) -> None:
            try:
                if idx % 3 == 0:
                    mpv_ipc.mpv_ipc_request_many(
                        sock_path,
                        [{"command": ["get_property", "time-pos"]}],
                        timeout=0.16,
                        attempts=2,
                        backoff=0.01,
                    )
                elif idx == 1:
                    mpv_ipc.mpv_ipc_request(
                        sock_path, {"command": ["set_property", "pause", True]}, timeout=0.16, attempts=2
                    )
                else:
                    mpv_ipc.mpv_ipc_request(
                        sock_path, {"command": ["get_property", "volume"]}, timeout=0.16, attempts=2
                    )
            except HTTPException as exc:
                statuses[idx] = exc.status_code

        durations = _run_parallel(16, _wave1)
        assert statuses == [409] * 16
        wave1_accepted = srv.accepted_count
        assert 1 <= wave1_accepted <= 2
        assert sum(1 for d in durations if d < 0.11) >= 14

        t_open = time.monotonic()
        for _ in range(8):
            with pytest.raises(HTTPException) as exc_info:
                mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "pause"]})
            assert exc_info.value.status_code == 409
        assert (time.monotonic() - t_open) < 0.05
        assert srv.accepted_count == wave1_accepted

        time.sleep(0.13)
        probe_codes = [0] * 6
        probe_durs = _run_parallel(
            6,
            lambda i: pytest.raises(
                HTTPException,
                mpv_ipc.mpv_ipc_request_many,
                sock_path,
                [{"command": ["get_property", "time-pos"]}],
                timeout=0.12,
            )
            and probe_codes.__setitem__(i, 409),
        )
        assert probe_codes == [409] * 6
        assert srv.accepted_count == wave1_accepted + 1
        assert sum(1 for d in probe_durs if d < 0.05) == 5

        srv.set_mode("healthy")
        time.sleep(0.25)
        assert mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "volume"]})["data"] == 85.0
        batches: list[list[dict]] = [[] for _ in range(6)]
        _run_parallel(
            6,
            lambda i: batches.__setitem__(
                i,
                mpv_ipc.mpv_ipc_request_many(
                    sock_path,
                    [{"command": ["get_property", "pause"]}, {"command": ["get_property", "time-pos"]}],
                ),
            ),
        )
        assert all([r["data"] for r in b] == [False, 42.5] for b in batches)
    finally:
        srv.close()


def test_new_socket_generation_recovers_immediately_and_isolates_retired_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_BASE_COOLDOWN_SEC", 5.0)
    monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_MAX_COOLDOWN_SEC", 5.0)
    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-gen"))
    gen1 = _SwitchableUnixIpcServer(sock_path, mode="stall")
    gen2: _SwitchableUnixIpcServer | None = None
    try:
        with pytest.raises(HTTPException):
            mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "pause"]}, timeout=0.06, attempts=1)
        assert gen1.accepted_count == 1

        gen1.close(unlink=True)
        gen_mid = _SwitchableUnixIpcServer(sock_path, mode="stall")
        late_done = threading.Event()

        def _old_reader() -> None:
            try:
                mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "pause"]}, timeout=0.18, attempts=1)
            except HTTPException:
                pass
            finally:
                late_done.set()

        threading.Thread(target=_old_reader, daemon=True).start()
        assert gen_mid.first_accepted.wait(timeout=1.0)

        os.unlink(sock_path)
        gen2 = _SwitchableUnixIpcServer(sock_path, mode="healthy")
        gen2.values["time-pos"] = 99.25

        t0 = time.monotonic()
        res = mpv_ipc.mpv_ipc_request_many(sock_path, [{"command": ["get_property", "time-pos"]}])
        assert (time.monotonic() - t0) < 0.2 and res[0]["data"] == 99.25

        assert late_done.wait(timeout=1.5)
        gen_mid.close(unlink=False)
        assert mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "time-pos"]})["data"] == 99.25
    finally:
        gen1.close(unlink=False)
        if gen2 is not None:
            gen2.close(unlink=True)


@pytest.mark.parametrize("is_batch", [False, True])
def test_mutating_commands_do_not_retry_post_send_while_startup_refused_remains_retryable(
    tmp_path: Path, is_batch: bool
) -> None:
    rst_sock = qt_control_ipc.control_socket_path(str(tmp_path / f"mpv-rst-{int(is_batch)}"))
    rst_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    rst_srv.bind(rst_sock)
    rst_srv.listen(4)
    applied: list[list[Any]] = []
    stop_rst = threading.Event()

    def _rst_after_peek() -> None:
        rst_srv.settimeout(0.05)
        while not stop_rst.is_set():
            try:
                conn, _ = rst_srv.accept()
            except OSError:
                continue
            with conn:
                peeked = conn.recv(4096, socket.MSG_PEEK)
                if len(peeked) > 1:
                    _ = conn.recv(len(peeked) - 1)
                for ln in peeked.decode("utf-8", "replace").splitlines():
                    if ln.strip():
                        applied.append(list(json.loads(ln).get("command") or []))

    t_rst = threading.Thread(target=_rst_after_peek, daemon=True)
    t_rst.start()
    try:
        with pytest.raises(HTTPException) as exc_info:
            if is_batch:
                mpv_ipc.mpv_ipc_request_many(
                    rst_sock,
                    [{"command": ["get_property", "pause"]}, {"command": ["seek", 10.0, "relative"]}],
                    timeout=0.4,
                    attempts=3,
                    backoff=0.01,
                )
            else:
                mpv_ipc.mpv_ipc_request(
                    rst_sock, {"command": ["playlist-next", "force"]}, timeout=0.4, attempts=3, backoff=0.01
                )
        assert exc_info.value.status_code == 409
        expected = [["get_property", "pause"], ["seek", 10.0, "relative"]] if is_batch else [["playlist-next", "force"]]
        assert applied == expected
    finally:
        stop_rst.set()
        rst_srv.close()
        t_rst.join(timeout=1.0)
        if os.path.exists(rst_sock):
            os.unlink(rst_sock)

    if not is_batch:
        race_sock = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-race"))
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(race_sock)
        dead.close()
        live_srv: list[_SwitchableUnixIpcServer] = []
        threading.Thread(
            target=lambda: (time.sleep(0.015), live_srv.append(_SwitchableUnixIpcServer(race_sock, mode="healthy"))),
            daemon=True,
        ).start()
        try:
            ack = mpv_ipc.mpv_ipc_request(
                race_sock, {"command": ["set_property", "pause", True]}, timeout=0.5, attempts=5, backoff=0.015
            )
            assert ack["error"] == "success"
        finally:
            for s in live_srv:
                s.close()
            if os.path.exists(race_sock):
                os.unlink(race_sock)


def test_coalescing_respects_endpoint_generation_fresh_barrier_and_avoids_wrong_media_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_a, sock_b = tmp_path / "mpv-a.sock", tmp_path / "mpv-b.sock"
    sock_a.write_text("", encoding="utf-8")
    sock_b.write_text("", encoding="utf-8")

    ha = _PropsHarness(str(sock_a))
    ha.host = {"pause": False, "path": "https://cdn.example/v1.mp4"}
    ha.live = {"pause": False, "path": "https://cdn.example/v1.mp4", "time-pos": 33.5, "duration": None}

    in_batch, release_batch = threading.Event(), threading.Event()
    ha.on_batch = lambda n, _p: (in_batch.set(), release_batch.wait(2.0), None)[2] if n == 1 else None

    full = ["pause", "path", "time-pos", "duration"]
    subset = ["pause", "time-pos", "duration"]
    results: list[Any] = [None] * 6
    t_lead = threading.Thread(target=lambda: results.__setitem__(0, ha.get_many(full)), daemon=True)
    t_lead.start()
    assert in_batch.wait(timeout=1.5)

    # Unrelated socket path OR omitted ipc_path MUST NOT join sock_a's in-flight batch.
    hb = _PropsHarness(str(sock_b))
    hb.live = {"time-pos": 999.0}
    assert hb.get_one("time-pos", ipc_path=str(sock_b)) == 999.0
    assert ha.get_one("time-pos", ipc_path="") == 33.5 and len(ha.single_calls) == 1

    # Same endpoint + generation exact/subset followers coalesce onto 1 IPC batch.
    gate = threading.Barrier(6)
    followers = [
        threading.Thread(
            target=lambda idx=i: (
                gate.wait(timeout=1.5),
                results.__setitem__(
                    idx,
                    ha.get_one("time-pos", ipc_path=str(sock_a))
                    if idx == 5
                    else ha.get_many(subset if idx % 2 else full),
                ),
            ),
            daemon=True,
        )
        for i in range(1, 6)
    ]
    for t in followers:
        t.start()
    gate.wait(timeout=1.5)
    time.sleep(0.015)
    release_batch.set()
    t_lead.join(timeout=1.5)
    for t in followers:
        t.join(timeout=1.5)

    assert len(ha.batch_calls) == 1 and len(ha.single_calls) == 1
    assert results[5] == 33.5 and all(results[i]["time-pos"] == 33.5 for i in range(5))

    # Stale read completing AFTER fresh=True OR socket rotation MUST NOT overwrite newer cache.
    for rotate_socket in (False, True):
        stale_in, stale_release = threading.Event(), threading.Event()
        hf = _PropsHarness(str(sock_a))
        hf.on_batch = lambda n, _p, si=stale_in, sr=stale_release: (
            (si.set(), sr.wait(2.0), {"time-pos": 10.0})[2] if n == 1 else {"time-pos": 77.5}
        )
        t_stale = threading.Thread(
            target=lambda h=hf: h.get_many(["time-pos"], prefer_host=False, live_ipc_required=False),
            daemon=True,
        )
        t_stale.start()
        assert stale_in.wait(timeout=1.5)
        if rotate_socket:
            sock_a.unlink()
            sock_a.write_text("gen2", encoding="utf-8")
            newer = hf.get_many(["time-pos"], fresh=False, prefer_host=False, live_ipc_required=False)
        else:
            newer = hf.get_many(["time-pos"], fresh=True, prefer_host=False, live_ipc_required=False)
        assert newer["time-pos"] == 77.5
        stale_release.set()
        t_stale.join(timeout=1.5)
        assert hf.cache.get("time-pos", max_age_sec=10.0, now=hf.now) == 77.5

    # Wrong-media & unverified-host-sample guardrails (even when "path" is not requested).
    hw = _PropsHarness(str(sock_a))
    hw.host = {"path": "https://cdn.example/v1.mp4", "pause": False, "time-pos": 120.0, "duration": 300.0}
    assert hw.get_many(["path", "pause", "time-pos", "duration"], live_ipc_required=False)["time-pos"] == 120.0
    hw.host = {"path": "https://cdn.example/v2.mp4", "pause": False, "time-pos": None, "duration": None}
    hw.live = {"pause": False, "time-pos": None, "duration": None}
    after_switch = hw.get_many(["time-pos", "duration", "pause"], live_ipc_required=False)
    assert after_switch["time-pos"] is None and after_switch["duration"] is None

    hl = _PropsHarness(str(sock_a))
    hl.host, hl.live = {"pause": False, "time-pos": 10.0}, {"pause": False, "time-pos": 55.0}
    assert hl.get_many(["pause", "time-pos"], live_ipc_required=False)["time-pos"] == 10.0
    hl.host = {"pause": False, "time-pos": None}
    assert hl.get_many(["pause", "time-pos"], live_ipc_required=True)["time-pos"] == 55.0
    assert hl.get_one("time-pos", live_ipc_required=True, ipc_path=str(sock_a)) == 55.0

    monkeypatch.setattr(mpv_ipc, "_IPC_MAX_ENDPOINTS", 8)
    for i in range(20):
        ep = tmp_path / f"cap-{i}.sock"
        ep.write_text("", encoding="utf-8")
        mpv_ipc._get_or_rotate_ipc_generation(str(ep), mpv_ipc._stat_ipc_signature(str(ep)))
    assert len(mpv_ipc._IPC_ENDPOINT_GATES) <= 8


def test_independent_cmd_lane_healthy_150ms_budgets_and_socket_ctor_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-lanes"))
    srv = _SwitchableUnixIpcServer(sock_path, mode="stall")
    try:
        # 1. socket.socket() creation failure after slot lease acquired wraps to 409 without leaking slot.
        real_socket_cls = mpv_ipc.socket.socket

        def _emfile_socket(*_a: Any, **_kw: Any) -> Any:
            raise OSError(errno.EMFILE, "Too many open files")

        monkeypatch.setattr(mpv_ipc.socket, "socket", _emfile_socket)
        for fn in (
            lambda: mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "pause"]}),
            lambda: mpv_ipc.mpv_ipc_request_many(
                sock_path, [{"command": ["get_property", "pause"]}]
            ),
            lambda: mpv_ipc.mpv_ipc_request(
                sock_path, {"command": ["set_property", "pause", True]}
            ),
        ):
            with pytest.raises(HTTPException) as em_exc:
                fn()
            assert em_exc.value.status_code == 409
        gen = next(iter(mpv_ipc._IPC_ENDPOINT_GATES.values()))
        assert gen.read_lane.in_flight == 0 and gen.cmd_lane.in_flight == 0
        monkeypatch.setattr(mpv_ipc.socket, "socket", real_socket_cls)

        # 2. Read cooldown does NOT block pause/seek writes; stalled writes stay bounded on cmd_lane.
        monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_BASE_COOLDOWN_SEC", 3.0)
        monkeypatch.setattr(mpv_ipc, "_IPC_BREAKER_MAX_COOLDOWN_SEC", 3.0)
        with pytest.raises(HTTPException):
            mpv_ipc.mpv_ipc_request(
                sock_path, {"command": ["get_property", "time-pos"]}, timeout=0.06, attempts=1
            )
        accepts_after_read_stall = srv.accepted_count
        # Confirm read lane is open (0 new sockets).
        with pytest.raises(HTTPException):
            mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "time-pos"]})
        assert srv.accepted_count == accepts_after_read_stall

        # Permit pause & seek writes while read lane is in cooldown.
        srv.set_mode("healthy")
        assert (
            mpv_ipc.mpv_ipc_request(sock_path, {"command": ["set_property", "pause", True]})[
                "error"
            ]
            == "success"
        )
        assert (
            mpv_ipc.mpv_ipc_request(sock_path, {"command": ["seek", 30.0, "absolute"]})["error"]
            == "success"
        )
        # Read lane is STILL in cooldown independently.
        with pytest.raises(HTTPException):
            mpv_ipc.mpv_ipc_request(sock_path, {"command": ["get_property", "time-pos"]})

        # If writes stall concurrently, cmd_lane serializes to 1 socket within timeout;
        # after a timed-out loadfile, queued and follow-up writes still run (no cmd breaker).
        srv.set_mode("stall")
        before_cmd_stall = srv.accepted_count
        cmd_codes = [0] * 6
        _run_parallel(
            6,
            lambda i: pytest.raises(
                HTTPException,
                mpv_ipc.mpv_ipc_request,
                sock_path,
                {"command": ["seek", float(i), "relative"]},
                timeout=0.07,
                attempts=2,
            )
            and cmd_codes.__setitem__(i, 409),
        )
        assert cmd_codes == [409] * 6
        assert srv.accepted_count == before_cmd_stall + 1

        # P8: slow loadfile times out (0.08s), but queued pause (0.6s) and immediate follow-up
        # pause are serialized rather than rejected by any command breaker.
        p8_out: dict[str, str] = {}

        def _p8_cmd(label: str, cmd: list[Any], to: float) -> None:
            try:
                mpv_ipc.mpv_ipc_request(sock_path, {"command": cmd}, timeout=to, attempts=1)
                p8_out[label] = "ok"
            except HTTPException as exc:
                p8_out[label] = f"409:{exc.detail}"

        t_lf = threading.Thread(
            target=_p8_cmd, args=("loadfile", ["loadfile", "x"], 0.08), daemon=True
        )
        t_lf.start()
        time.sleep(0.015)
        t_qp = threading.Thread(
            target=_p8_cmd, args=("queued_pause", ["set_property", "pause", True], 0.6), daemon=True
        )
        t_qp.start()
        time.sleep(0.03)
        srv.set_mode("healthy")  # Healthy once loadfile finishes timing out at 0.08s.
        t_lf.join(timeout=1.0)
        t_qp.join(timeout=1.0)
        _p8_cmd("pause_after_stall", ["set_property", "pause", False], 0.6)
        assert p8_out["loadfile"].startswith("409:")
        assert p8_out["queued_pause"] == "ok"
        assert p8_out["pause_after_stall"] == "ok"
    finally:
        srv.close()

    # 3. Healthy 150ms request (> 50ms _IPC_SLOT_WAIT_SEC) does NOT drop a second write,
    #    a fresh=True read, OR a post-write (new-epoch) read while an older poll is active (P5/P5b).
    slow_sock = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-150ms"))
    slow_srv = _SwitchableUnixIpcServer(slow_sock, mode="healthy")
    slow_srv.reply_delay_sec = 0.06
    try:
        # P5 & P5b: 2-prop poll takes ~120ms (> 50ms); write finishes on cmd_lane at ~60ms;
        # post-write get_property AND raw mpv_ipc_request read wait out older poll and see True.
        p5_poll_done = threading.Event()

        def _p5_poll() -> None:
            mpv_ipc.mpv_ipc_request_many(
                slow_sock,
                [
                    {"command": ["get_property", "pause"]},
                    {"command": ["get_property", "time-pos"]},
                ],
                timeout=1.0,
                attempts=1,
            )
            p5_poll_done.set()

        tp = threading.Thread(target=_p5_poll, daemon=True)
        tp.start()
        assert slow_srv.first_accepted.wait(timeout=1.0)
        time.sleep(0.01)
        mpv_ipc.mpv_ipc_request(
            slow_sock, {"command": ["set_property", "pause", True]}, timeout=1.0, attempts=1
        )
        slow_srv.values["pause"] = True
        p5_cache = mpv_ipc.MpvPropertyCache()
        p5_cache.update({"pause": False})
        p5_val = mpv_ipc.get_property(
            "pause",
            ipc_path=slow_sock,
            prefer_host=False,
            live_ipc_required=False,
            cache_ttl_sec=lambda: 0.0,
            cache_stale_sec=lambda: 5.0,
            cache_get=p5_cache.get,
            cache_update=p5_cache.update,
            host_property=lambda _n: None,
            runtime_supports_property=lambda _n: False,
            command_fn=lambda cmd: mpv_ipc.mpv_ipc_request(
                slow_sock, {"command": cmd}, timeout=1.0, attempts=1
            ),
            project_property=lambda _k, v: v,
        )
        assert p5_val is True
        tp.join(timeout=1.5)

        slow_srv.first_accepted.clear()
        slow_srv.values["pause"] = False
        tp2 = threading.Thread(target=_p5_poll, daemon=True)
        tp2.start()
        assert slow_srv.first_accepted.wait(timeout=1.0)
        time.sleep(0.01)
        mpv_ipc.mpv_ipc_request(
            slow_sock, {"command": ["set_property", "pause", True]}, timeout=1.0, attempts=1
        )
        slow_srv.values["pause"] = True
        p5b_raw = mpv_ipc.mpv_ipc_request(
            slow_sock, {"command": ["get_property", "pause"]}, timeout=1.0, attempts=1
        )
        assert p5b_raw["data"] is True
        tp2.join(timeout=1.5)

        slow_srv.first_accepted.clear()
        slow_srv.reply_delay_sec = 0.15
        write_acks: list[dict] = [{}, {}]
        _run_parallel(
            2,
            lambda i: write_acks.__setitem__(
                i,
                mpv_ipc.mpv_ipc_request(
                    slow_sock,
                    {"command": ["set_property", "pause", bool(i)]},
                    timeout=0.7,
                    attempts=1,
                ),
            ),
        )
        assert [a.get("error") for a in write_acks] == ["success", "success"]

        cache = mpv_ipc.MpvPropertyCache()
        read_outs: list[dict[str, Any]] = [{}, {}]

        def _live_many(fresh: bool) -> dict[str, Any]:
            return mpv_ipc.get_properties_many(
                ["time-pos"],
                fresh=fresh,
                prefer_host=False,
                live_ipc_required=False,
                ipc_path=slow_sock,
                runtime_snapshot=lambda: None,
                host_properties=lambda _n: {},
                runtime_supports_property=lambda _n: False,
                cache_ttl_sec=lambda: 0.0,
                cache_stale_sec=lambda: 0.0,
                poll_ipc_timeout_sec=lambda: 0.7,
                cache_get_many=lambda *_a, **_kw: {},
                cache_update=lambda vals: cache.update(vals),
                get_cached_path=lambda: None,
                ipc_request_many=lambda payloads, timeout=0.7: mpv_ipc.mpv_ipc_request_many(
                    slow_sock, payloads, timeout=timeout, attempts=1
                ),
                project_properties=lambda vals: dict(vals),
            )

        t_r1 = threading.Thread(
            target=lambda: read_outs.__setitem__(0, _live_many(False)), daemon=True
        )
        t_r1.start()
        time.sleep(0.02)
        read_outs[1] = _live_many(True)
        t_r1.join(timeout=1.5)
        assert read_outs[0]["time-pos"] == 42.5 and read_outs[1]["time-pos"] == 42.5
    finally:
        slow_srv.close()


def test_coalesced_220ms_budget_distinct_errors_write_overlap_and_cross_socket_fences(
    tmp_path: Path,
) -> None:
    sock_a, sock_b = tmp_path / "fence-a.sock", tmp_path / "fence-b.sock"
    sock_a.write_text("", encoding="utf-8")
    sock_b.write_text("", encoding="utf-8")

    # 1. Coalesced followers wait full 0.6s poll budget (succeeding on 220ms > 0.15s batch).
    h_slow = _PropsHarness(str(sock_a))
    h_slow.live = {"time-pos": 64.0}
    h_slow.on_batch = lambda _n, _p: (time.sleep(0.22), None)[1]
    slow_res: list[dict[str, Any]] = [{}] * 4
    _run_parallel(4, lambda i: slow_res.__setitem__(i, h_slow.get_many(["time-pos"])))
    assert len(h_slow.batch_calls) == 1
    assert all(r["time-pos"] == 64.0 for r in slow_res)

    # 2. Failed coalesced read raises distinct exception instances per thread (no shared __traceback__).
    err_in, err_go = threading.Event(), threading.Event()
    caught: list[BaseException] = [RuntimeError()] * 3

    def _run_err(idx: int) -> None:
        if idx > 0:
            assert err_in.wait(timeout=1.5)
        try:
            mpv_ipc._coalesced_read(
                str(sock_a),
                ("time-pos",),
                fresh=False,
                timeout_sec=0.6,
                cache_ok=[True],
                fetch_fn=lambda: (
                    err_in.set(),
                    err_go.wait(1.5),
                    (_ for _ in ()).throw(HTTPException(status_code=409, detail="ipc boom")),
                )[2],
            )
        except BaseException as exc:
            caught[idx] = exc

    ts = [threading.Thread(target=_run_err, args=(i,), daemon=True) for i in range(3)]
    for t in ts:
        t.start()
    assert err_in.wait(timeout=1.5)
    time.sleep(0.015)
    err_go.set()
    for t in ts:
        t.join(timeout=1.5)
    assert all(isinstance(e, HTTPException) and e.status_code == 409 for e in caught)
    assert len({id(e) for e in caught}) == 3

    # 3. Write/read overlap fence: in-flight read completing after a write MUST NOT clobber cache,
    #    and post-write live_ipc_required read MUST NOT coalesce onto pre-write flight or TTL cache.
    w_in, w_go = threading.Event(), threading.Event()
    hw = _PropsHarness(str(sock_a))
    hw.on_batch = (
        lambda n, _p: (w_in.set(), w_go.wait(1.5), {"pause": False})[2]
        if n == 1
        else {"pause": True}
    )
    t_rd = threading.Thread(target=lambda: hw.get_many(["pause"]), daemon=True)
    t_rd.start()
    assert w_in.wait(timeout=1.5)
    mpv_ipc.execute_mpv_command(
        ["set_property", "pause", True],
        runtime_accepts_commands=lambda: True,
        runtime_preferred=lambda: True,
        runtime_requires_live_ipc=lambda: False,
        seek_wait_sec=lambda: 0.5,
        pause_wait_sec=lambda: 0.5,
        submit_runtime_command=lambda _cmd, timeout_sec=None: {"error": "success"},
        ipc_request=lambda _p: {"error": "success"},
    )
    hw.cache.update({"pause": True}, now=hw.now)
    post_write = hw.get_many(["pause"], live_ipc_required=True)
    assert post_write["pause"] is True and len(hw.batch_calls) == 2
    w_go.set()
    t_rd.join(timeout=1.5)
    assert hw.cache.get("pause", max_age_sec=10.0, now=hw.now) is True

    # 4. Cross-socket cache publication fence: outgoing sock_a read cannot overwrite shared cache after sock_b.
    cs_in, cs_go = threading.Event(), threading.Event()
    shared_cache = mpv_ipc.MpvPropertyCache()
    ha = _PropsHarness(str(sock_a))
    hb = _PropsHarness(str(sock_b))
    ha.cache = hb.cache = shared_cache
    ha.on_batch = lambda _n, _p: (cs_in.set(), cs_go.wait(1.5), {"time-pos": 10.0})[2]
    hb.live = {"time-pos": 88.0}
    t_old_sock = threading.Thread(
        target=lambda: ha.get_many(["time-pos"], prefer_host=False, live_ipc_required=False),
        daemon=True,
    )
    t_old_sock.start()
    assert cs_in.wait(timeout=1.5)
    assert hb.get_many(["time-pos"], prefer_host=False, live_ipc_required=False)["time-pos"] == 88.0
    cs_go.set()
    t_old_sock.join(timeout=1.5)
    assert shared_cache.get("time-pos", max_age_sec=10.0, now=hb.now) == 88.0


@pytest.mark.parametrize("prop", ["duration", "eof-reached"])
def test_unavailable_property_poll_cache_preserves_live_and_fresh_reads(tmp_path, prop):
    h = _PropsHarness(str(tmp_path / "mpv.sock"))
    h.host = {"path": "media", prop: None, "volume": 20}
    h.live = {prop: None}
    assert h.get_many([prop, "volume"]) == {prop: None, "volume": 20}
    h.host["volume"] = 30
    assert h.get_many([prop, "volume"]) == {prop: None, "volume": 30}
    assert len(h.batch_calls) == 1
    h.now += 1
    assert h.get_many([prop])[prop] is None
    h.live[prop] = 1
    assert h.get_many([prop], fresh=True)[prop] == 1
    assert len(h.batch_calls) == 3


def test_complete_ipc_batch_skips_host_fallback(tmp_path):
    h = _PropsHarness(str(tmp_path / "mpv.sock"))

    class NoFallback(dict):
        def get(self, name):
            pytest.fail(f"unexpected host read for {name}")

    h.host = NoFallback()
    h.live = {"pause": False, "volume": 31}
    assert h.get_many(list(h.live), prefer_host=False) == h.live


@pytest.fixture
def playlist_ipc(tmp_path, monkeypatch):
    from relaytv_app import player

    server = _SwitchableUnixIpcServer(str(tmp_path / "playlist.sock"), mode="reply")
    snapshot = {"mpv_runtime_sample_detail": "subprocess_runtime_ipc",
                "mpv_runtime_initialized": True, "mpv_runtime_core_idle": True}
    commands = []
    monkeypatch.setattr(player, "IPC_PATH", server.sock_path)
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (snapshot, 0, None))
    monkeypatch.setattr(player, "_mpv_poll_cache_ttl_sec", lambda: 1)
    monkeypatch.setattr(player, "_MPV_PROP_CACHE", {})
    monkeypatch.setattr(player, "_MPV_PROP_KEY_TS", {})
    monkeypatch.setattr(player, "_MPV_PROP_CACHE_TS", 0)
    monkeypatch.setattr(player, "mpv_command", commands.append)
    try:
        yield player, server, snapshot, commands
    finally:
        server.close()


def test_playlist_handoff_does_not_reuse_idle_negative(playlist_ipc):
    player, server, snap, commands = playlist_ipc
    keys = ["playlist-pos", "playlist-count"]
    assert player.mpv_get_many(keys)["playlist-pos"] is None
    server.values.update({"playlist-pos": 1, "playlist-count": 2})
    snap.update(mpv_runtime_core_idle=False, mpv_runtime_playlist_count=2)
    player._clear_mpv_playlist_after_current()
    assert commands == []
    assert server.accepted_count == 2


def test_playlist_poll_bypasses_negative_cache(playlist_ipc):
    player, server, snap, _ = playlist_ipc
    assert player.mpv_get_many(["playlist-pos"])["playlist-pos"] is None
    server.values["playlist-pos"] = 1
    snap["mpv_runtime_core_idle"] = False
    assert player.mpv_get_many(["playlist-pos"])["playlist-pos"] == 1


@pytest.mark.parametrize("pos", [None, -1, False, "bad", 2])
def test_playlist_removal_requires_valid_live_index(playlist_ipc, pos):
    player, server, snap, commands = playlist_ipc
    server.values.update({"playlist-pos": pos, "playlist-count": 2})
    snap.update(mpv_runtime_playlist_pos=0, mpv_runtime_playlist_count=2)
    player._clear_mpv_playlist_after_current()
    player._clear_mpv_playlist_before_current()
    assert commands == []
    server.values["playlist-pos"] = 0
    player._clear_mpv_playlist_after_current()
    assert commands == [["playlist-remove", 1]]


def test_playlist_refusal_never_falls_back_to_heartbeat(playlist_ipc):
    player, server, snap, commands = playlist_ipc
    snap.update(mpv_runtime_playlist_pos=0, mpv_runtime_playlist_count=2)
    server.close()
    player._clear_mpv_playlist_after_current()
    assert commands == []


class _NativePlaylist:
    def __init__(self):
        self.items = ["https://media.test/A.mp4"]
        self.current = 0
        self.edits = []
        self.fail = ""
        self.reads = 0

    def reply(self, cmd):
        if cmd[0] == "get_property":
            if cmd[1] == "playlist-pos":
                self.reads += 1
                if self.fail == f"read-{self.reads}":
                    return "property unavailable", None
                return "success", self.current
            if cmd[1] == "playlist-count":
                return "success", len(self.items)
            return "property unavailable", None
        self.edits.append(cmd)
        if cmd[0] == "playlist-remove":
            if self.fail == f"remove-{len(self.edits)}" or cmd[1] == self.current:
                return "command failed", None
            self.items.pop(cmd[1])
            if cmd[1] < self.current:
                self.current -= 1
        elif cmd[0] == "loadfile":
            self.items.append(cmd[1])
            if self.fail == "append":
                return "command failed", None
        return "success", None


@pytest.fixture
def native_playlist(tmp_path, monkeypatch):
    from relaytv_app import player, state

    server = _SwitchableUnixIpcServer(str(tmp_path / "mpv.sock"), mode="reply")
    playlist = _NativePlaylist()
    server.on_command = playlist.reply
    monkeypatch.setattr(player, "IPC_PATH", server.sock_path)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: False)
    monkeypatch.setattr(player, "_mpv_poll_ipc_timeout_sec", lambda: 2)
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: ({
        "mpv_runtime_sample_detail": "subprocess_runtime_ipc",
        "mpv_runtime_initialized": True,
        "mpv_runtime_playlist_pos": playlist.current,
        "mpv_runtime_playlist_count": len(playlist.items),
    }, 0, "ok"))
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_MPV_PROCESS_START_OPTION_ACTIVE", False)
    for key in ("_MPV_UPNEXT_ARMED_ID", "_MPV_UPNEXT_ARMED_URL", "_MPV_UPNEXT_ARMED_AT",
                "_MPV_PROP_CACHE", "_MPV_PROP_KEY_TS", "_MPV_PROP_CACHE_TS"):
        monkeypatch.setattr(player, key, getattr(player, key))
    monkeypatch.setattr(player, "_MPV_UPNEXT_PENDING", False, raising=False)
    player._reset_mpv_up_next_state()
    monkeypatch.setattr(player, "prefetch_queue_item_stream", lambda item: None)
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue([]))
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    try:
        yield playlist
    finally:
        server.close()


@pytest.mark.parametrize("operation", ["transfer", "replace", "duplicate", "unplayable"])
@pytest.mark.parametrize("failure", ["read-1", "read-2", "remove-1", "remove-2"])
def test_failed_native_trim_reconciles_on_ordinary_prime(native_playlist, operation, failure):
    from relaytv_app import playback_service, player, state

    playlist = native_playlist
    a = playlist.items[0]
    b, c = "https://media.test/B.mp4", "https://media.test/C.mp4"
    old, other = {"url": b}, {"url": c}
    playback_service.queue_item(old)
    assert playlist.items == [a, b]
    playlist.reads = 0
    playlist.edits.clear()
    if failure == "remove-2":
        playlist.items.append("https://media.test/stale.mp4")
    playlist.fail = failure
    if operation == "duplicate":
        playback_service.queue_item(other)
    else:
        if operation == "replace":
            state.QUEUE.append(other)
        elif operation == "unplayable":
            state.QUEUE.append({"url": "rtsp://camera.test/live", "provider": "rtsp"})
        playback_service.remove_queue_items_by_id({state.queue_item_id(old)})
    assert not any(cmd[0] == "loadfile" for cmd in playlist.edits)
    assert playlist.items == [a, b]

    playlist.fail = ""
    for _ in range(3):
        player.prime_mpv_up_next_from_queue()
        assert playlist.items == {"transfer": [a], "replace": [a, c],
                                  "duplicate": [a, b], "unplayable": [a]}[operation]
    assert sum(cmd[0] == "loadfile" for cmd in playlist.edits) == int(
        operation in ("replace", "duplicate")
    )
    reads = playlist.reads
    player.prime_mpv_up_next_from_queue()
    assert playlist.reads == reads  # once repaired, ordinary ticks need no more live reads


def test_failed_native_append_may_have_landed_before_queue_removal(native_playlist):
    from relaytv_app import playback_service, player, state

    playlist = native_playlist
    old = {"url": "https://media.test/B.mp4"}
    playlist.fail = "append"
    playback_service.queue_item(old)
    assert len(playlist.items) == 2
    assert not player._MPV_UPNEXT_ARMED_ID
    playlist.fail = ""
    playback_service.remove_queue_items_by_id({state.queue_item_id(old)})
    player.prime_mpv_up_next_from_queue()
    assert playlist.items == ["https://media.test/A.mp4"]


def test_concurrent_native_primes_cannot_append_twice(native_playlist, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from relaytv_app import player, state

    b = "https://media.test/B.mp4"
    state.QUEUE.append({"url": b})
    entered, release, competing = threading.Event(), threading.Event(), threading.Event()
    command = player.mpv_command

    def block_first(cmd):
        if cmd[0] == "loadfile" and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return command(cmd)

    def second():
        competing.set()
        return player.prime_mpv_up_next_from_queue()

    monkeypatch.setattr(player, "mpv_command", block_first)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(player.prime_mpv_up_next_from_queue)
        try:
            assert entered.wait(2)
            other = pool.submit(second)
            assert competing.wait(2)
            with pytest.raises(TimeoutError):
                other.result(timeout=0.25)
        finally:
            release.set()
        assert first.result(timeout=2) and other.result(timeout=2)
    assert native_playlist.items == ["https://media.test/A.mp4", b]


def test_rejected_trim_before_current_stops_edits_until_next_prime(native_playlist):
    from relaytv_app import playback_service, player

    playlist = native_playlist
    a = playlist.items[0]
    b = "https://media.test/B.mp4"
    playlist.items.insert(0, "https://media.test/previous.mp4")
    playlist.current = 1
    playlist.fail = "remove-1"
    playback_service.queue_item({"url": b})
    assert playlist.edits == [["playlist-remove", 0]]
    playlist.fail = ""
    assert player.prime_mpv_up_next_from_queue()
    assert playlist.items == [a, b] and playlist.current == 0


@pytest.mark.parametrize("gap", ["idle", "disconnected"])
def test_pending_native_cleanup_survives_transient_gap(native_playlist, monkeypatch, gap):
    from relaytv_app import playback_service, player, state

    playlist = native_playlist
    a = playlist.items[0]
    old = {"url": "https://media.test/B.mp4"}
    playback_service.queue_item(old)
    with monkeypatch.context() as m:
        if gap == "idle":
            m.setattr(player, "_is_playing", lambda: False)
        else:
            m.setattr(player, "IPC_PATH", player.IPC_PATH + ".missing")
        playback_service.remove_queue_items_by_id({state.queue_item_id(old)})
        assert len(playlist.items) == 2
    player.prime_mpv_up_next_from_queue()
    assert playlist.items == [a]


def test_listener_reappears_between_missing_slot_and_retry(tmp_path, monkeypatch):
    path = str(tmp_path / "startup.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
        dead.bind(path)
    live = _SwitchableUnixIpcServer(str(tmp_path / "ready.sock"), mode="healthy")
    connect = socket.socket.connect
    retire = mpv_ipc._retire_ipc_endpoint
    refused = threading.Event()
    rebound = threading.Event()

    def observe_connect(client, address):
        try:
            return connect(client, address)
        except ConnectionRefusedError:
            if address == path:
                refused.set()
                os.unlink(path)
            raise

    def rebind_after_missing(address):
        retire(address)
        if address == path and refused.is_set():
            # Slot acquisition already observed the gap. The listener is
            # live again before the caller handles the missing socket.
            os.replace(live.sock_path, path)
            rebound.set()

    monkeypatch.setattr(socket.socket, "connect", observe_connect)
    monkeypatch.setattr(mpv_ipc, "_retire_ipc_endpoint", rebind_after_missing)
    try:
        result = mpv_ipc.mpv_ipc_request(
            path, {"command": ["playlist-next", "force"]}, timeout=1, attempts=3, backoff=0
        )
        assert refused.is_set() and rebound.is_set()
        assert result["error"] == "success" and live.accepted_count == 1
    finally:
        live.close()


def test_playlist_bounds_retired_during_socket_rebind(playlist_ipc):
    from concurrent.futures import ThreadPoolExecutor

    player, old, _, commands = playlist_ipc
    entered, release = threading.Event(), threading.Event()

    def hold_bounds(cmd):
        if cmd[1] == "playlist-count":
            entered.set()
            assert release.wait(3)
            return "success", 2
        return "success", 0

    old.on_command = hold_bounds
    with ThreadPoolExecutor(1) as pool:
        trim = pool.submit(player._clear_mpv_playlist_after_current)
        try:
            assert entered.wait(2)
            new = _SwitchableUnixIpcServer(old.sock_path, mode="reply")
        finally:
            release.set()
        try:
            new.values.update({"playlist-pos": 1, "playlist-count": 2})
            assert not trim.result(timeout=2)
            assert commands == []
            assert player._clear_mpv_playlist_after_current()
            assert commands == []
        finally:
            new.close()


@pytest.mark.parametrize("during_kill", [False, True])
def test_watchdog_preserves_rebound_listener(tmp_path, during_kill):
    from unittest.mock import Mock

    from relaytv_app.qt_shell_engine import SubprocessMpvEngine

    path = str(tmp_path / "watch.sock")
    old = _SwitchableUnixIpcServer(path, mode="reply")
    proc = Mock(pid=1)
    proc.poll.return_value = None
    now = 1000.0
    engine = SubprocessMpvEngine(ipc_path=path, proc=proc, clock=lambda: now)
    assert engine.get_props(["volume"])["volume"] == 85
    old.close(unlink=False)
    now += 2
    with pytest.raises(RuntimeError):
        engine.get_props(["volume"])
    for delay in (0, 1, 2, 4, 5):
        now += delay
        assert not engine.check_ipc_health()
    assert engine._hang_probe_fail_count >= 3

    # Keep the original inode allocated while a second server takes the path.
    new = _SwitchableUnixIpcServer(str(tmp_path / "new.sock"), mode="reply")
    new.values["volume"] = 17
    try:
        if during_kill:
            proc.terminate.side_effect = lambda: os.replace(new.sock_path, path)
        else:
            os.replace(new.sock_path, path)
        now += 3
        assert engine.check_ipc_health() is during_kill
        assert os.path.exists(path)
        if not during_kill:
            assert engine._hang_probe_fail_count == 0
            for _ in range(100):
                if not engine.ipc_suspect():
                    break
                time.sleep(0.01)
                assert not engine.check_ipc_health()
            assert not engine.ipc_suspect()
            assert engine.get_props(["volume"])["volume"] == 17
    finally:
        engine._close_props_socket()
        engine._hang_close_probe()
        new.close()


def test_playback_dispatch_after_ipc_slot_wait_rejects_replacement(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from relaytv_app import playback_service, player, state

    path = str(tmp_path / "control.sock")
    server = _SwitchableUnixIpcServer(path, mode="reply")
    received = []
    server.on_command = lambda cmd: (received.append(cmd) or "success", None)
    entered, release = threading.Event(), threading.Event()
    acquire = mpv_ipc._acquire_ipc_slot

    def wait_for_slot(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(mpv_ipc, "_acquire_ipc_slot", wait_for_slot)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda: None)
    monkeypatch.setattr(player, "IPC_PATH", path)
    monkeypatch.setattr(player, "MPV_PROC", SimpleNamespace(pid=os.getpid()))
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 100)
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "A"})
    token = playback_service.playback_generation()
    try:
        with ThreadPoolExecutor() as pool:
            future = pool.submit(playback_service.set_paused, True, expected_generation=token)
            try:
                assert entered.wait(3)
                player.claim_playback_intent()
                with player.MPV_LOCK:
                    state.update_session(now_playing={"url": "B"}, persist=False)
            finally:
                release.set()
            with pytest.raises(HTTPException) as exc:
                future.result(3)
        assert exc.value.status_code == 409 and server.first_accepted.wait(2)
        assert not received
    finally:
        server.close()
