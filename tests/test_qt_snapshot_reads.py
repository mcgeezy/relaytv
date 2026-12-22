# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from relaytv_app import player
from relaytv_app.qt_shell_engine import atomic_write_json
from smoke_support import make_test_client


@pytest.fixture
def runtime_file(tmp_path, monkeypatch):
    path = str(tmp_path / "runtime.json")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", path)
    monkeypatch.setenv("RELAYTV_QT_SHELL_MODULE", "relaytv_app.qt_shell_app")
    atomic_write_json(
        path,
        {
            "ts": time.time(),
            "alive": True,
            "mpv_runtime_volume": 11,
            "mpv_runtime_track_list": [{"id": 1}],
            "mpv_runtime_paused": False,
            "mpv_runtime_sample_detail": "subprocess_runtime_ipc",
        },
    )
    return path


def test_status_reuses_unchanged_telemetry_and_sees_replacement(runtime_file, monkeypatch):
    loads = []
    load = json.load

    def observe(fh, *args, **kwargs):
        if getattr(fh, "name", None) == runtime_file:
            loads.append(fh.name)
        return load(fh, *args, **kwargs)

    monkeypatch.setattr(json, "load", observe)
    client = make_test_client()
    result = client.get("/status")
    assert result.status_code == 200
    assert result.json()["native_qt_mpv_runtime_volume"] == 11
    assert len(loads) == 1
    first = player._qt_shell_runtime_snapshot()
    first["mpv_runtime_track_list"][0]["id"] = 9
    assert player._qt_shell_runtime_mpv_property("track-list") == [{"id": 1}]
    assert len(loads) == 1

    # Same size and mtime, different inode. A time-based cache would hide this.
    ts = os.stat(runtime_file).st_mtime_ns
    first["mpv_runtime_volume"] = 22
    atomic_write_json(runtime_file, first)
    os.utime(runtime_file, ns=(ts, ts))
    assert client.get("/status").json()["native_qt_mpv_runtime_volume"] == 22
    assert len(loads) == 2
    os.unlink(runtime_file)
    assert player._qt_shell_runtime_read() == (None, None, "missing")


def test_runtime_age_is_recomputed_and_failed_reads_are_not_cached(runtime_file, monkeypatch):
    now = player._qt_shell_runtime_snapshot()["ts"]
    monkeypatch.setattr(player.time, "time", lambda: now + 4)
    assert player._qt_shell_runtime_snapshot() is None
    assert player._qt_shell_runtime_snapshot(max_age_sec=10)["ts"] == now
    with open(runtime_file, "w") as fh:
        fh.write("{")
    assert player._qt_shell_runtime_read() == (None, None, "invalid")
    atomic_write_json(runtime_file, {"ts": now + 4, "alive": True})
    assert player._qt_shell_runtime_snapshot()["ts"] == now + 4


def test_properties_share_one_generation_during_replacement(runtime_file, monkeypatch):
    entered, release = Event(), Event()
    decoded = []
    load = json.load

    def block_old_file(fh):
        old = load(fh)
        decoded.append(old["mpv_runtime_volume"])
        if old.get("mpv_runtime_volume") == 11:
            entered.set()
            assert release.wait(5)
        return old

    monkeypatch.setattr(json, "load", block_old_file)
    read = player.mpv_get_many
    keys = ["volume", "pause"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_read = pool.submit(read, keys)
        try:
            assert entered.wait(5)
            atomic_write_json(
                runtime_file,
                {
                    "ts": time.time(),
                    "alive": True,
                    "mpv_runtime_volume": 22,
                    "mpv_runtime_paused": True,
                },
            )
            assert read(keys) == {"volume": 22, "pause": True}
        finally:
            release.set()
        assert old_read.result(timeout=5) == {"volume": 11, "pause": False}
    assert read(keys) == {"volume": 22, "pause": True}
    assert decoded == [11, 22]


def test_scalar_reads_do_not_copy_tracks_and_mutable_outputs_are_isolated(
    runtime_file, monkeypatch
):
    copies = []
    copy = player.deepcopy

    def observe(value):
        copies.append(value)
        return copy(value)

    monkeypatch.setattr(player, "deepcopy", observe)
    assert player.mpv_get_many(["pause", "volume"]) == {"pause": False, "volume": 11}
    assert player.mpv_get("volume") == 11
    assert copies == []
    player.mpv_get("track-list")[0]["id"] = 8
    player.qt_shell_runtime_telemetry()["mpv_runtime_track_list"].clear()
    assert player.mpv_get_many(["track-list"])["track-list"] == [{"id": 1}]


def test_stale_subprocess_still_requires_live_ipc(monkeypatch):
    raw = {"mpv_runtime_sample_detail": "subprocess_runtime_ipc", "mpv_runtime_paused": True}
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (raw, 4.0, "ok"))
    assert player._qt_mpv_sample(["pause"]) == (None, True)
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (raw, 11.0, "ok"))
    assert player._qt_mpv_sample(["pause"]) == (None, False)
