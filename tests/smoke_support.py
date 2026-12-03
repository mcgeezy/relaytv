# SPDX-License-Identifier: GPL-3.0-only
"""Shared helpers, fakes, and paths for RelayTV behavioral test suites."""

from pathlib import Path
import tempfile
import threading
import time

import pytest
from fastapi.testclient import TestClient

from relaytv_app import player, postlive_relay, resolver
from relaytv_app.main import create_app

TESTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TESTS_DIR.parent


def make_test_client(*, testing: bool = True) -> TestClient:
    return TestClient(create_app(testing=testing))


def _patch_thread_local_sleep(monkeypatch: pytest.MonkeyPatch, fn) -> None:
    caller_thread = threading.current_thread()
    real_sleep = time.sleep

    def _wrapped(seconds: float) -> None:
        if threading.current_thread() is caller_thread:
            fn(seconds)
            return
        real_sleep(seconds)

    monkeypatch.setattr(player.time, "sleep", _wrapped)


def _patch_resolver_ytdlp_env(monkeypatch: pytest.MonkeyPatch, stdout: str) -> list[list[str]]:
    calls: list[list[str]] = []

    class Proc:
        returncode = 0
        stderr = ""

    Proc.stdout = stdout
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"decode_profile": "default", "display_cap_height": 1080, "av1_allowed": False},
    )
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)

    def fake_run(cmd, check=False, **_kwargs):
        calls.append(list(cmd))
        return Proc()

    monkeypatch.setattr(resolver, "run", fake_run)
    return calls


class _FakeRelayPipe:
    def __init__(self, fd: int, chunks: list[bytes] | None = None) -> None:
        self._fd = fd
        self._chunks = list(chunks or [])
        self.closed = False

    def fileno(self) -> int:
        return self._fd

    def read(self, n: int = -1) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def readline(self) -> bytes:
        return b""

    def close(self) -> None:
        self.closed = True


class _FakeRelayProc:
    _next_fd = 100

    def __init__(self, cmd: list[str], kwargs: dict) -> None:
        _FakeRelayProc._next_fd += 1
        self.cmd = list(cmd)
        self.popen_kwargs = kwargs
        self.stdout = _FakeRelayPipe(_FakeRelayProc._next_fd)
        self.stderr = _FakeRelayPipe(_FakeRelayProc._next_fd + 1000)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        # Mirror a real termination: never exit code 0 — spool completeness
        # detection relies on "0 means the mux finished on its own".
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _patch_relay_popen(monkeypatch: pytest.MonkeyPatch, tmp_path=None) -> list[_FakeRelayProc]:
    procs: list[_FakeRelayProc] = []

    def fake_popen(cmd, **kwargs):
        proc = _FakeRelayProc(cmd, kwargs)
        procs.append(proc)
        return proc

    spool_root = (
        str(tmp_path) if tmp_path is not None else tempfile.mkdtemp(prefix="relaytest-postlive-")
    )
    monkeypatch.setattr(postlive_relay, "_spool_root", lambda: spool_root)
    monkeypatch.setattr(postlive_relay.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(postlive_relay, "_ensure_reaper", lambda: None)
    postlive_relay.close_all(reason="test setup")
    return procs


def _update_env(tmp_path, **extra):
    state_file = tmp_path / "update.json"
    env = {
        "RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": str(state_file),
        "RELAYTV_YTDLP_AUTO_UPDATE_INTERVAL_HOURS": "6",
        "RELAYTV_YTDLP_UPDATE_DIR": str(tmp_path / "ytdlp"),
    }
    env.update(extra)
    return env, state_file
