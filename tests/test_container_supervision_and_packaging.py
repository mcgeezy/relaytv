# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for container supervision, non-blocking startup, worker shutdown, and packaging."""

from __future__ import annotations

import os
from pathlib import Path
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import tomllib
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from relaytv_app import (
    container_entrypoint,
    discovery_mdns,
    main,
    state,
    thumb_cache,
    upload_store,
    ytdlp_update,
)
from relaytv_app.config import runtime_config


ROOT_DIR = Path(__file__).resolve().parents[1]


def _proc_state(pid: int) -> str | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    rparen = text.rfind(")")
    if rparen < 0:
        return None
    fields = text[rparen + 1 :].split()
    return fields[0] if fields else None


def _read_single_pid(path: Path, timeout_sec: float = 5.0) -> int:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for pid file {path}")


def _wait_file(path: Path, timeout_sec: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


# --- 1. Compose grace period & PID 1 orphan reaping --------------------------


def _relaytv_service_keys(path: Path) -> dict[str, str]:
    in_services = False
    in_relaytv = False
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            in_relaytv = False
            continue
        if not in_services:
            continue
        if indent == 2:
            in_relaytv = stripped == "relaytv:"
            continue
        if in_relaytv and indent == 4 and ":" in stripped:
            key, val = stripped.split(":", 1)
            out[key.strip()] = val.strip().strip('"').strip("'")
    return out


def test_compose_files_enable_init_and_20s_stop_grace_period() -> None:
    for rel in ("docker-compose.yml", "docker-compose.release.yml"):
        svc = _relaytv_service_keys(ROOT_DIR / rel)
        assert svc.get("init") == "true", f"{rel} missing init: true"
        assert svc.get("stop_grace_period") == "20s", f"{rel} missing stop_grace_period: 20s"
        assert "devices" not in svc
    release_svc = _relaytv_service_keys(ROOT_DIR / "docker-compose.release.yml")
    assert "build" not in release_svc


def test_entrypoint_reaps_reparented_orphaned_grandchildren_and_preserves_main_exit_code(
    tmp_path: Path,
) -> None:
    """When acting as PID 1 / subreaper, orphaned grandchildren must be reaped while main runs."""
    grandchild_pid_file = tmp_path / "grandchild.pid"
    ready_file = tmp_path / "ready"
    release_file = tmp_path / "release"

    main_child_code = f"""
import os, sys, time
from pathlib import Path

mid = os.fork()
if mid == 0:
    gc = os.fork()
    if gc == 0:
        os._exit(0)
    Path({str(grandchild_pid_file)!r}).write_text(str(gc), encoding="utf-8")
    os._exit(0)

os.waitpid(mid, 0)
Path({str(ready_file)!r}).write_text("1", encoding="utf-8")
deadline = time.monotonic() + 8.0
while not Path({str(release_file)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.02)
sys.exit(42)
"""

    supervisor_code = f"""
import ctypes, sys
libc = ctypes.CDLL(None, use_errno=True)
rc = libc.prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
assert rc == 0, f"prctl failed: {{rc}}"
from relaytv_app import container_entrypoint
raise SystemExit(container_entrypoint.main([sys.executable, "-c", {main_child_code!r}]))
"""

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT_DIR / "app")
    env["RELAYTV_YTDLP_AUTO_UPDATE"] = "0"
    env["RELAYTV_HEADLESS_REMOTE_ENABLED"] = "0"

    sup = subprocess.Popen([sys.executable, "-c", supervisor_code], env=env)
    try:
        _wait_file(ready_file, timeout_sec=5.0)
        gc_pid = _read_single_pid(grandchild_pid_file, timeout_sec=5.0)

        reaped_while_alive = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st = _proc_state(gc_pid)
            if st is None or st != "Z":
                reaped_while_alive = True
                break
            time.sleep(0.02)

        assert reaped_while_alive, f"orphaned grandchild pid={gc_pid} remained zombie (state=Z)"
        assert sup.poll() is None, "supervisor exited before main_proc was released"

        release_file.write_text("go", encoding="utf-8")
        assert sup.wait(timeout=5.0) == 42
    finally:
        release_file.write_text("go", encoding="utf-8")
        if sup.poll() is None:
            sup.kill()
            sup.wait(timeout=2.0)


def test_reap_children_mirrors_nonzero_exit_code_onto_tracked_popen() -> None:
    child_script = """
import subprocess, sys, time
from pathlib import Path
from relaytv_app import container_entrypoint

def _state(pid: int) -> str | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    rp = text.rfind(")")
    return text[rp + 1 :].split()[0] if rp >= 0 else None

proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(37)"])
deadline = time.monotonic() + 3.0
while time.monotonic() < deadline:
    if _state(proc.pid) == "Z":
        break
    time.sleep(0.01)

reaped = container_entrypoint._reap_children([proc])
assert reaped.get(proc.pid) == 37, reaped
assert proc.returncode == 37, proc.returncode
assert proc.poll() == 37
assert proc.wait(timeout=1.0) == 37
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT_DIR / "app")
    res = subprocess.run(
        [sys.executable, "-c", child_script],
        env=env,
        timeout=10,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_entrypoint_allows_main_proc_more_than_3s_graceful_shutdown_on_sigterm(
    tmp_path: Path,
) -> None:
    assert container_entrypoint._MAIN_TERMINATE_TIMEOUT_SEC == 12.0
    assert container_entrypoint._HELPER_TERMINATE_TIMEOUT_SEC == 3.0

    ready_file = tmp_path / "child.ready"
    marker_file = tmp_path / "child.clean"

    child_code = f"""
import signal, sys, time
from pathlib import Path

stopping = False
def _on_term(_signum, _frame):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, _on_term)
Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
while not stopping:
    time.sleep(0.05)
time.sleep(3.4)  # exceeds the old 3.0s hard kill budget
Path({str(marker_file)!r}).write_text("clean-shutdown", encoding="utf-8")
sys.exit(0)
"""

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT_DIR / "app")
    env["RELAYTV_YTDLP_AUTO_UPDATE"] = "0"
    env["RELAYTV_HEADLESS_REMOTE_ENABLED"] = "0"

    sup = subprocess.Popen(
        [sys.executable, "-m", "relaytv_app.container_entrypoint", sys.executable, "-c", child_code],
        env=env,
    )
    try:
        _wait_file(ready_file, timeout_sec=5.0)
        sup.send_signal(signal.SIGTERM)
        rc = sup.wait(timeout=10.0)
        assert rc == 128 + int(signal.SIGTERM)
        assert marker_file.read_text(encoding="utf-8") == "clean-shutdown"
    finally:
        if sup.poll() is None:
            sup.kill()
            sup.wait(timeout=2.0)


def test_terminate_kills_and_reaps_unresponsive_process_after_budget() -> None:
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ]
    )
    try:
        started = time.monotonic()
        container_entrypoint._terminate(proc, timeout_sec=0.2)
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


# --- 2. Non-blocking yt-dlp startup update -----------------------------------


def test_entrypoint_does_not_block_server_startup_on_ytdlp_auto_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("RELAYTV_YTDLP_UPDATE_DIR", str(update_dir))
    monkeypatch.setenv("RELAYTV_YTDLP_AUTO_UPDATE", "1")
    monkeypatch.setenv("RELAYTV_HEADLESS_REMOTE_ENABLED", "0")

    def _version(_env, *, path=None, user_site=True):
        return "2026.01.01" if user_site else "2026.08.19"

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_version", _version)
    monkeypatch.setattr(container_entrypoint, "_normalize_runtime_defaults", lambda env: None)
    monkeypatch.setattr(container_entrypoint, "_sync_legacy_brand_assets", lambda: None)
    monkeypatch.setattr(container_entrypoint, "refresh_display_credentials", lambda env: dict(env))

    def _forbid(*_args, **_kwargs):
        raise AssertionError("blocking yt-dlp auto-update must not run in entrypoint main()")

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_auto_update", _forbid)
    monkeypatch.setattr(container_entrypoint, "run_yt_dlp_update", _forbid)

    spawned: list[list[str]] = []

    class _FakeProc:
        pid = None
        returncode = 0

        def poll(self):
            return 0

        def wait(self, *_args, **_kwargs):
            return 0

    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "Popen",
        lambda args, **kwargs: spawned.append(list(args)) or _FakeProc(),
    )

    rc = container_entrypoint.main(["true"])
    assert rc == 0
    assert spawned == [["true"]]
    assert not (update_dir / "bin" / "yt-dlp").exists(), "pre-boot local pruning still runs"


def test_ytdlp_update_worker_runs_initial_nonblocking_check_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ytdlp_update.stop_worker(timeout=2.0)
    monkeypatch.setenv("RELAYTV_YTDLP_AUTO_UPDATE_POLL_SEC", "3600")
    runtime_config.set_value("RELAYTV_YTDLP_AUTO_UPDATE", "1")

    started = threading.Event()
    release = threading.Event()
    calls: list[bool] = []

    def _fake_check(*, force: bool = False) -> bool:
        calls.append(force)
        started.set()
        assert release.wait(timeout=5.0)
        return True

    monkeypatch.setattr(ytdlp_update, "run_update_check", _fake_check)
    try:
        t0 = time.monotonic()
        ytdlp_update.start_worker()
        assert time.monotonic() - t0 < 1.0
        assert started.wait(timeout=2.0)
        assert calls == [False]
    finally:
        release.set()
        ytdlp_update.stop_worker(timeout=2.0)

    # Worker must remain skipped in testing=True and RELAYTV_DISABLE_WORKERS=1.
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(main, "load_state_from_disk", lambda: None)
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(main.postlive_relay, "sweep_spool_root", lambda: None)

    worker_starts: list[int] = []
    monkeypatch.setattr(ytdlp_update, "start_worker", lambda: worker_starts.append(1))
    with TestClient(main.create_app(testing=True)):
        pass
    monkeypatch.setenv("RELAYTV_DISABLE_WORKERS", "1")
    with TestClient(main.create_app(testing=False)):
        pass
    assert worker_starts == []


# --- 3. Symmetric background worker shutdown ---------------------------------


def test_thumb_cache_worker_stops_promptly_and_restarts_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    thumb_cache.stop_worker(timeout=2.0)
    thumb_cache.reset_thumb_tracking_for_tests()
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(thumb_cache, "_Q", queue.Queue(maxsize=thumb_cache.THUMB_QUEUE_MAX))

    try:
        thumb_cache.start_worker()
        t1 = thumb_cache._WORKER_THREAD
        assert t1 is not None and t1.is_alive()

        t0 = time.monotonic()
        thumb_cache.stop_worker(timeout=2.0)
        assert time.monotonic() - t0 < 1.5
        assert not t1.is_alive()
        assert thumb_cache._STARTED is False

        # Even if queue.put_nowait(None) hits queue.Full, bounded _Q.get(timeout=...) wakes on stop_event.
        thumb_cache.start_worker()
        t_full = thumb_cache._WORKER_THREAD
        assert t_full is not None and t_full.is_alive()
        with monkeypatch.context() as m:
            m.setattr(
                thumb_cache._Q,
                "put_nowait",
                lambda _x: (_ for _ in ()).throw(queue.Full()),
            )
            t0 = time.monotonic()
            thumb_cache.stop_worker(timeout=2.0)
            assert time.monotonic() - t0 < 1.5
        assert not t_full.is_alive()

        # Second lifespan cycle restarts cleanly and processes work.
        processed = threading.Event()
        monkeypatch.setattr(
            thumb_cache,
            "_download_to",
            lambda _url, fp: Path(fp).write_bytes(b"\xff\xd8\xff\xd9") > 0,
        )
        monkeypatch.setattr(thumb_cache, "_normalize_to_jpg", lambda _src, _dst: False)
        orig_release = thumb_cache._release_thumb

        def _spy_release(tid: str, *, failed: bool) -> None:
            orig_release(tid, failed=failed)
            processed.set()

        monkeypatch.setattr(thumb_cache, "_release_thumb", _spy_release)

        thumb_cache.start_worker()
        t2 = thumb_cache._WORKER_THREAD
        assert t2 is not None and t2 is not t1 and t2.is_alive()

        thumb_cache.attach_local_thumbnail({"thumbnail": "https://cdn.test/restart.jpg"})
        assert processed.wait(timeout=2.0)
        tid = thumb_cache.thumb_id("https://cdn.test/restart.jpg")
        assert Path(thumb_cache.local_abs_path(tid)).is_file()

        t0 = time.monotonic()
        thumb_cache.stop_worker(timeout=2.0)
        assert time.monotonic() - t0 < 1.5
        assert not t2.is_alive()
    finally:
        thumb_cache.stop_worker(timeout=2.0)
        thumb_cache.reset_thumb_tracking_for_tests()


def test_upload_store_cleanup_worker_stops_promptly_and_restarts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upload_store.stop_cleanup_worker(timeout=2.0)
    assert upload_store._CLEANUP_INTERVAL_SEC == 900.0

    pass_event = threading.Event()
    calls: list[int] = []

    def _fake_cleanup(_settings=None):
        calls.append(1)
        pass_event.set()
        return {"deleted_uploads": 0, "queue_removed": 0}

    monkeypatch.setattr(upload_store, "cleanup_uploads", _fake_cleanup)
    try:
        upload_store.start_cleanup_worker()
        t1 = upload_store._CLEANUP_WORKER_THREAD
        assert t1 is not None
        assert pass_event.wait(timeout=2.0)

        t0 = time.monotonic()
        upload_store.stop_cleanup_worker(timeout=2.0)
        assert time.monotonic() - t0 < 1.5
        assert not t1.is_alive()
        assert upload_store._CLEANUP_WORKER_STARTED is False

        pass_event.clear()
        upload_store.start_cleanup_worker()
        t2 = upload_store._CLEANUP_WORKER_THREAD
        assert t2 is not None and t2 is not t1
        assert pass_event.wait(timeout=2.0)
        assert len(calls) == 2

        t0 = time.monotonic()
        upload_store.stop_cleanup_worker(timeout=2.0)
        assert time.monotonic() - t0 < 1.5
        assert not t2.is_alive()
    finally:
        upload_store.stop_cleanup_worker(timeout=2.0)


def test_discovery_mdns_stop_tears_down_advertising_browsing_and_in_flight_async_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery_mdns.stop()
    discovery_mdns.reset_browse_for_tests()

    class _FakeZeroconf:
        def __init__(self) -> None:
            self.unregistered: list[object] = []
            self.closed = False

        def register_service(self, _info) -> None:
            return None

        def unregister_service(self, info) -> None:
            self.unregistered.append(info)

        def close(self) -> None:
            self.closed = True

    class _FakeBrowser:
        def __init__(self) -> None:
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

    zcs: list[_FakeZeroconf] = []
    browsers: list[_FakeBrowser] = []

    def _make_zc():
        zc = _FakeZeroconf()
        zcs.append(zc)
        return zc

    def _make_browser(*_args, **_kwargs):
        b = _FakeBrowser()
        browsers.append(b)
        return b

    monkeypatch.setattr(discovery_mdns, "_enabled", lambda: True)
    monkeypatch.setattr(discovery_mdns, "_browse_enabled", lambda: True)
    monkeypatch.setattr(discovery_mdns, "_detect_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr(discovery_mdns, "ServiceInfo", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(discovery_mdns, "Zeroconf", _make_zc)
    monkeypatch.setattr(discovery_mdns, "ServiceBrowser", _make_browser)

    try:
        discovery_mdns.start()
        discovery_mdns.start_browse()
        browse_thread = discovery_mdns._BROWSE_THREAD
        assert browse_thread is not None and browse_thread.is_alive()
        st_before = discovery_mdns.status()
        assert st_before["active"] is True
        assert st_before["browse"]["active"] is True

        t0 = time.monotonic()
        st_after = discovery_mdns.stop()
        assert time.monotonic() - t0 < 1.5
        assert st_after["active"] is False
        assert st_after["browse"]["active"] is False
        assert not browse_thread.is_alive()
        assert len(zcs) == 2 and all(z.closed for z in zcs)
        assert len(zcs[0].unregistered) == 1
        assert len(browsers) == 1 and browsers[0].cancelled is True

        # In-flight start_async() retired by stop() must never construct Zeroconf().
        zcs.clear()
        gate = threading.Event()
        spawned: list[threading.Thread] = []
        real_thread = discovery_mdns.threading.Thread

        def _gated_thread(*, target, args=(), daemon=True, name=None):
            def _wrapped():
                assert gate.wait(timeout=5.0)
                target(*args)

            t = real_thread(target=_wrapped, daemon=daemon, name=name)
            spawned.append(t)
            return t

        monkeypatch.setattr(discovery_mdns.threading, "Thread", _gated_thread)
        discovery_mdns.start_async()
        assert len(spawned) == 1
        discovery_mdns.stop()
        gate.set()
        spawned[0].join(timeout=2.0)
        assert zcs == []
        assert discovery_mdns._ZEROCONF is None
    finally:
        discovery_mdns.stop()
        discovery_mdns.reset_browse_for_tests()


def test_app_lifespan_shutdown_stops_all_workers_and_player_hook_before_stop_mpv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("RELAYTV_DISABLE_WORKERS", "0")
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(main, "load_state_from_disk", lambda: None)
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(main.postlive_relay, "sweep_spool_root", lambda: None)
    monkeypatch.setattr(main.video_profile, "warm_profile", lambda: None)
    monkeypatch.setattr(main, "start_autoplay_worker", lambda: None)
    monkeypatch.setattr(main, "start_session_tracker_worker", lambda: None)
    monkeypatch.setattr(main, "start_qt_audio_watchdog_worker", lambda: None)
    monkeypatch.setattr(main, "start_qt_shell_supervisor_worker", lambda: None)
    monkeypatch.setattr(main, "start_cec_monitor", lambda: None)
    monkeypatch.setattr(main, "start_thumb_worker", lambda: None)
    monkeypatch.setattr(main.upload_store, "start_cleanup_worker", lambda: None)
    monkeypatch.setattr(main.ytdlp_update, "start_worker", lambda: None)
    monkeypatch.setattr(main, "start_x11_overlay", lambda: None)
    monkeypatch.setattr(main.jellyfin_receiver, "start", lambda: None)
    monkeypatch.setattr(main.iptv_service, "start_worker", lambda: None)
    monkeypatch.setattr(main.discovery_mdns, "start_async", lambda: {})
    monkeypatch.setattr(main.discovery_mdns, "start_browse_async", lambda: {})
    monkeypatch.setattr(main, "qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(main, "ensure_qt_shell_idle", lambda: None)

    events: list[str] = []
    monkeypatch.setattr(main.thumb_cache, "stop_worker", lambda: events.append("thumb_cache.stop_worker"))
    monkeypatch.setattr(
        main.upload_store,
        "stop_cleanup_worker",
        lambda: events.append("upload_store.stop_cleanup_worker"),
    )
    monkeypatch.setattr(main.ytdlp_update, "stop_worker", lambda: events.append("ytdlp_update.stop_worker"))
    monkeypatch.setattr(main.discovery_mdns, "stop", lambda: events.append("discovery_mdns.stop") or {})
    monkeypatch.setattr(
        main.player,
        "stop_background_workers",
        lambda: events.append("player.stop_background_workers"),
        raising=False,
    )
    monkeypatch.setattr(
        main,
        "stop_mpv",
        lambda *, restart_splash=True: events.append(f"stop_mpv:{restart_splash}"),
    )
    monkeypatch.setattr(main, "stop_cec_monitor", lambda: events.append("stop_cec_monitor"))

    with TestClient(main.create_app(testing=False)):
        assert events == []

    for expected in (
        "thumb_cache.stop_worker",
        "upload_store.stop_cleanup_worker",
        "ytdlp_update.stop_worker",
        "discovery_mdns.stop",
        "player.stop_background_workers",
        "stop_mpv:False",
        "stop_cec_monitor",
    ):
        assert expected in events
    assert events.index("player.stop_background_workers") < events.index("stop_mpv:False")

    # Shutdown remains clean when player.stop_background_workers is absent.
    events.clear()
    monkeypatch.delattr(main.player, "stop_background_workers", raising=False)
    with TestClient(main.create_app(testing=False)):
        pass
    assert "stop_mpv:False" in events


# --- 4. pyproject.toml <-> app/Dockerfile dependency specifier parity --------


def _split_dockerfile_pip_installs(dockerfile_text: str) -> tuple[list[str], list[str]]:
    logical_lines: list[str] = []
    buf = ""
    for raw in dockerfile_text.splitlines():
        stripped = raw.rstrip()
        if buf:
            buf += " " + stripped.lstrip()
        else:
            buf = stripped
        if buf.endswith("\\"):
            buf = buf[:-1].rstrip()
            continue
        logical_lines.append(buf)
        buf = ""
    if buf:
        logical_lines.append(buf)

    core_specs: list[str] = []
    qt_specs: list[str] = []
    for line in logical_lines:
        if "pip install" not in line:
            continue
        in_qt_block = "RELAYTV_INSTALL_QT" in line
        # Split into `;` statements while keeping track of whether we entered the qt block.
        qt_active = False
        for stmt in line.split(";"):
            s = stmt.strip()
            while s.startswith(("then ", "then\t", "else ", "else\t")):
                s = s.split(None, 1)[1].strip()
            if "RELAYTV_INSTALL_QT" in s and in_qt_block:
                qt_active = True
            elif s == "fi":
                qt_active = False
            if not s.startswith("pip install"):
                continue
            tokens = shlex.split(s)
            specs = [tok for tok in tokens[2:] if not tok.startswith("-")]
            if qt_active:
                qt_specs.extend(specs)
            else:
                core_specs.extend(specs)
    return core_specs, qt_specs


def test_pyproject_and_dockerfile_dependency_specifiers_match_one_to_one() -> None:
    pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    dockerfile_text = (ROOT_DIR / "app" / "Dockerfile").read_text(encoding="utf-8")

    py_core = list(pyproject["project"]["dependencies"])
    py_qt = list(pyproject["project"]["optional-dependencies"]["qt"])
    df_core, df_qt = _split_dockerfile_pip_installs(dockerfile_text)

    assert py_core and py_qt
    assert len(df_core) == len(py_core), f"count mismatch: dockerfile={df_core} vs pyproject={py_core}"
    assert set(df_core) == set(py_core)
    assert len(df_qt) == len(py_qt)
    assert set(df_qt) == set(py_qt)

    all_specs = py_core + py_qt
    by_name = {
        re.split(r"[<>=!~\[]", spec, maxsplit=1)[0].lower(): spec
        for spec in all_specs
    }
    for required in (
        "cryptography",
        "fastapi",
        "opentelemetry-api",
        "pyjwt",
        "python-multipart",
        "qrcode",
        "uvicorn",
        "websockets",
        "yt-dlp",
        "zeroconf",
        "pyside6",
    ):
        assert required in by_name, f"missing {required} in pyproject/Dockerfile"
        assert any(op in by_name[required] for op in ("<", ">", "=")), (
            f"{by_name[required]} must carry explicit version bounds"
        )

    assert "COPY app/relaytv_app /app/relaytv_app" in dockerfile_text
    assert "pip install -e" not in dockerfile_text
    assert "pip install ." not in dockerfile_text


def test_image_metadata_does_not_invalidate_build_layers() -> None:
    dockerfile = (ROOT_DIR / "app" / "Dockerfile").read_text(encoding="utf-8")
    before_last_run, metadata = dockerfile.rsplit("\nRUN ", 1)
    assert "RELAYTV_IMAGE_" not in before_last_run
    for name in ("SOURCE", "REVISION", "VERSION", "CREATED"):
        assert f"ARG RELAYTV_IMAGE_{name}=" in metadata


def test_dockerfile_headless_branch_installs_x11_utils_for_xdpyinfo() -> None:
    """OPS-1: container_entrypoint._display_alive() calls xdpyinfo (from x11-utils)."""
    dockerfile_text = (ROOT_DIR / "app" / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(
        r'if\s+\[\s+"\$\{RELAYTV_INSTALL_HEADLESS\}"\s*=\s*"1"\s*\];\s*then\s*\\\s*(.*?)\s*fi;',
        dockerfile_text,
        re.S,
    )
    assert match is not None, "RELAYTV_INSTALL_HEADLESS apt branch not found in app/Dockerfile"
    branch_body = match.group(1)
    for pkg in ("xvfb", "x11vnc", "x11-utils"):
        assert re.search(rf"\b{re.escape(pkg)}\b", branch_body), (
            f"headless image branch missing {pkg}: {branch_body!r}"
        )
