# SPDX-License-Identifier: GPL-3.0-only
"""Ownership races between status reads, temporary playback and newer commands.

Every test drives the real routes, the real playback-intent fence and (for
temporary playback) the real watchdog threads. Only the process boundary —
play_item's load, mpv property I/O and process teardown — is replaced, and the
replacement publishes under the same intent checks the real loader uses.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from relaytv_app import player, playback_service, routes, state
from relaytv_app.main import create_app

A_URL = "https://example.com/a.mp4"
B_URL = "https://example.com/b.mp4"
T_URL = "https://example.com/temp.mp4"
T2_URL = "https://example.com/temp-2.mp4"


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class FakeRuntime:
    """The mpv process boundary: what is loaded, where it is, whether paused."""

    def __init__(self) -> None:
        self.item: dict | None = None
        self.pos = 0.0
        self.paused = False
        self.loads: list[tuple[str, str, float | None]] = []
        self.stops = 0
        self.before_load = None
        self.after_publish = None
        self.on_get_many = None

    def play_item(
        self,
        item,
        *,
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="play",
        start_pos=None,
        raise_on_superseded=False,
        playback_intent=None,
        **_kw,
    ):
        intent = player.claim_playback_intent() if playback_intent is None else playback_intent
        url = item if isinstance(item, str) else str(item.get("url") or "")
        if self.before_load is not None:
            self.before_load(url, mode)
        now = {"url": url, "title": url.rsplit("/", 1)[-1]}

        def publish() -> None:
            self.item = now
            self.pos = float(start_pos or 0.0)
            self.paused = False
            self.loads.append((mode, url, start_pos))
            if clear_queue:
                state.QUEUE.clear()
            state.update_session(
                now_playing=now, session_state="playing", pause_reason=None, persist=False
            )

        if not player.run_if_playback_intent_current(intent, publish):
            if raise_on_superseded:
                raise player.PlaybackSupersededError("publish")
            return state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else {}
        if self.after_publish is not None:
            self.after_publish(url, mode)
        return now

    def mpv_get_many(self, props, **_kw):
        if self.on_get_many is not None:
            self.on_get_many(list(props))
        if self.item is None:
            return {}
        return {"time-pos": self.pos, "pause": self.paused, "volume": 100.0, "duration": 60.0}

    def mpv_set(self, prop, value):
        if prop == "pause":
            self.paused = bool(value)
        return True

    def stop(self, *args, **kwargs):
        self.item = None
        self.stops += 1


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", None, raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None, raising=False)
    monkeypatch.setattr(state, "QUEUE", [], raising=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True, raising=False)
    monkeypatch.setattr(playback_service, "_TEMP_WATCHDOG_POLL_SEC", 0.02, raising=False)
    playback_service._TEMP_PLAYBACK_STACK.clear()

    runtime = FakeRuntime()
    monkeypatch.setattr(player, "play_item", runtime.play_item)
    monkeypatch.setattr(player, "is_playing", lambda: runtime.item is not None)
    monkeypatch.setattr(player, "mpv_get_many", runtime.mpv_get_many)
    monkeypatch.setattr(player, "mpv_set", runtime.mpv_set)
    monkeypatch.setattr(player, "stop_mpv", runtime.stop)
    monkeypatch.setattr(player, "stop_playback_keep_qt_shell", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "close_postlive_relay_for_item", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_smart_item_from_url", lambda url: {"url": url, "title": url})
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **_kw: None)
    try:
        yield runtime
    finally:
        # Watchdog threads exit once their frame is gone.
        playback_service._TEMP_PLAYBACK_STACK.clear()


def _start_playing_a(client: TestClient, runtime: FakeRuntime, *, pos: float = 12.0) -> None:
    assert client.post("/play", json={"url": A_URL, "use_ytdlp": False}).status_code == 200
    runtime.pos = pos


def _queue_urls() -> list[str]:
    with state.QUEUE_LOCK:
        return [str(item.get("url")) for item in state.QUEUE]


def _queue(*urls: str) -> None:
    with state.QUEUE_LOCK:
        state.QUEUE[:] = [{"url": url, "title": url} for url in urls]


# A status read in flight must not undo Close


@pytest.fixture
def status_client(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "QUEUE", [{"url": B_URL, "title": "B"}], raising=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    state.update_session(
        now_playing={"url": A_URL, "provider": "direct", "title": "A"},
        session_state="playing",
        pause_reason=None,
        session_position=None,
    )
    return TestClient(create_app(testing=True))


def test_status_read_in_flight_across_close_keeps_resumable_session(
    status_client, monkeypatch
) -> None:
    """GET blocks in its mpv read, POST /close completes, then the GET finishes."""
    in_read, release, stopped = threading.Event(), threading.Event(), threading.Event()

    def props(names, *args, **kwargs):
        if "volume" in names and not in_read.is_set():
            in_read.set()
            assert release.wait(5)
        if stopped.is_set():
            return {}
        return {"time-pos": 8.0, "duration": 55.0, "pause": False, "volume": 100.0}

    monkeypatch.setattr(player, "is_playing", lambda: not stopped.is_set())
    monkeypatch.setattr(player, "mpv_get_many", props)
    monkeypatch.setattr(player, "stop_mpv", lambda *a, **k: stopped.set())

    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(status_client.get, "/status")
        assert in_read.wait(3)
        try:
            closed = status_client.post("/close").json()
        finally:
            release.set()
        delayed = pending.result(timeout=5).json()

    assert closed["resume_available"] is True
    # The delayed read reports the session Close left, not its earlier sample.
    assert delayed["state"] == "closed"
    assert delayed["resume_available"] is True
    later = status_client.get("/status").json()
    assert later["state"] == "closed"
    assert later["resume_available"] is True

    # And the persisted session survives a restart.
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    state._load_persisted_session()
    assert state.SESSION_STATE == "closed"
    assert isinstance(state.NOW_PLAYING, dict) and state.NOW_PLAYING.get("url") == A_URL


def test_status_read_after_close_keeps_resumable_session(status_client, monkeypatch) -> None:
    stopped = threading.Event()
    monkeypatch.setattr(player, "is_playing", lambda: not stopped.is_set())
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda names, **_kw: {}
        if stopped.is_set()
        else {"time-pos": 8.0, "duration": 55.0, "pause": False},
    )
    monkeypatch.setattr(player, "stop_mpv", lambda *a, **k: stopped.set())

    assert status_client.post("/close").json()["resume_available"] is True
    for _ in range(2):
        body = status_client.get("/status").json()
        assert body["state"] == "closed"
        assert body["resume_available"] is True


def test_status_sample_taken_before_pause_does_not_overwrite_pause(monkeypatch) -> None:
    """Pause claims no generation; the sampled session state fences it instead."""
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    now = {"url": A_URL, "title": "A"}
    monkeypatch.setattr(state, "NOW_PLAYING", now, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "paused", raising=False)

    sess, now_playing, playing, paused = playback_service.reconcile_status_session(
        sess="playing",
        playing=True,
        paused=False,
        sample_intent=player.current_playback_intent(),
    )

    assert (sess, playing, paused) == ("paused", True, True)
    assert now_playing is now
    assert state.SESSION_STATE == "paused"


# Temporary playback must not overwrite newer work


def test_cancel_restores_interrupted_media_and_keeps_queue_edits(rt) -> None:
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt, pos=12.0)
    _queue("x", "y")
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200

    # Independent edits while the clip plays: add, remove, reorder.
    with state.QUEUE_LOCK:
        state.QUEUE.append({"url": "z", "title": "z"})
        state.QUEUE[:] = [q for q in state.QUEUE if q["url"] != "x"]
        state.QUEUE.reverse()

    body = client.post("/play_temporary/cancel").json()

    assert body == {"ok": True, "stack_depth": 0}
    assert rt.item["url"] == A_URL
    assert rt.loads[-1] == ("temporary_resume", A_URL, 12.0)
    assert state.NOW_PLAYING["url"] == A_URL
    assert _queue_urls() == ["z", "y"]


def test_direct_play_during_temporary_clip_is_not_reverted_by_timeout(rt) -> None:
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    assert (
        client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0.3}).status_code == 200
    )

    assert client.post("/play", json={"url": B_URL, "use_ytdlp": False}).status_code == 200
    assert _wait_until(lambda: not playback_service._TEMP_PLAYBACK_STACK)
    time.sleep(0.5)  # well past the temporary timeout

    assert rt.item["url"] == B_URL
    assert state.NOW_PLAYING["url"] == B_URL
    assert [load for load in rt.loads if load[0] == "temporary_resume"] == []
    assert client.post("/play_temporary/cancel").status_code == 400


def test_restore_superseded_after_load_does_not_publish_stale_media(rt) -> None:
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200
    rt.paused = True  # restore will try to re-establish A's pause state

    loaded, release = threading.Event(), threading.Event()

    def hold_restore(url, mode):
        if mode == "temporary_resume":
            loaded.set()
            assert release.wait(5)

    rt.after_publish = hold_restore
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(client.post, "/play_temporary/cancel")
        assert loaded.wait(3)
        rt.after_publish = None
        try:
            assert client.post("/play", json={"url": B_URL, "use_ytdlp": False}).status_code == 200
        finally:
            release.set()
        body = pending.result(timeout=5).json()

    assert body["ok"] is False
    assert rt.item["url"] == B_URL
    assert state.NOW_PLAYING["url"] == B_URL
    assert state.SESSION_STATE == "playing"


def test_temporary_capture_does_not_claim_over_command_arriving_mid_capture(rt) -> None:
    """A slow snapshot read must not let the clip take playback from a newer Play."""
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    in_capture, release = threading.Event(), threading.Event()

    def slow_capture(props):
        if props == ["time-pos", "pause"] and not in_capture.is_set():
            in_capture.set()
            assert release.wait(5)

    rt.on_get_many = slow_capture
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(
            client.post, "/play_temporary", json={"url": T_URL, "timeout_sec": 0}
        )
        assert in_capture.wait(3)
        try:
            assert client.post("/play", json={"url": B_URL, "use_ytdlp": False}).status_code == 200
        finally:
            release.set()
        started = pending.result(timeout=5)

    assert started.status_code == 409
    assert rt.item["url"] == B_URL
    assert state.NOW_PLAYING["url"] == B_URL
    assert [load[1] for load in rt.loads] == [A_URL, B_URL]
    assert not playback_service._TEMP_PLAYBACK_STACK


def test_superseded_expired_parent_cannot_restore_under_new_temporary(rt, monkeypatch) -> None:
    """/play then a quick second temporary, before the parent watchdog prunes."""
    monkeypatch.setattr(routes, "_temporary_watchdog", lambda *a, **k: None)
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200
    playback_service._TEMP_PLAYBACK_STACK[-1]["deadline"] = time.time() - 1.0  # lapsed
    assert client.post("/play", json={"url": B_URL, "use_ytdlp": False}).status_code == 200
    assert client.post("/play_temporary", json={"url": T2_URL, "timeout_sec": 0}).status_code == 200

    assert len(playback_service._TEMP_PLAYBACK_STACK) == 1
    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 0}
    assert rt.item["url"] == B_URL
    assert A_URL not in [load[1] for load in rt.loads if load[0] == "temporary_resume"]


def test_pending_frame_is_not_cancellable(rt) -> None:
    client = TestClient(create_app(testing=True))
    with playback_service._TEMP_PLAYBACK_LOCK:
        playback_service._TEMP_PLAYBACK_STACK.append(
            {"id": "pending-1", "resume": True, "snapshot": None, "intent": None, "pending": True}
        )
    intent_before = player.current_playback_intent()

    assert client.post("/play_temporary/cancel").status_code == 400
    assert playback_service.complete_temporary_playback("pending-1", reason="cancel") is False
    assert player.current_playback_intent() == intent_before
    assert rt.stops == 0


# Temporary clips started from idle or nested inside another clip


def test_timeout_from_idle_stops_temporary_clip(rt) -> None:
    client = TestClient(create_app(testing=True))
    _queue("x")
    assert (
        client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0.2}).status_code == 200
    )
    assert rt.item["url"] == T_URL

    assert _wait_until(lambda: rt.item is None)
    assert not playback_service._TEMP_PLAYBACK_STACK
    assert state.SESSION_STATE == "idle"
    assert state.NOW_PLAYING is None
    assert _queue_urls() == ["x"]
    # Back to idle like Stop: queued items do not start on their own.
    assert state.AUTO_NEXT_SUPPRESS_UNTIL > time.time() + 60.0


def test_cancel_from_idle_stops_temporary_clip(rt) -> None:
    client = TestClient(create_app(testing=True))
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200

    body = client.post("/play_temporary/cancel").json()

    assert body == {"ok": True, "stack_depth": 0}
    assert rt.item is None
    assert rt.stops == 1
    assert state.SESSION_STATE == "idle"
    assert state.NOW_PLAYING is None


def test_nested_clip_hands_ownership_back_to_outer_clip(rt) -> None:
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt, pos=12.0)
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200
    rt.pos = 3.0
    assert client.post("/play_temporary", json={"url": T2_URL, "timeout_sec": 0}).status_code == 200

    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 1}
    assert rt.item["url"] == T_URL
    time.sleep(0.2)  # the outer watchdog must still treat its frame as owned
    assert len(playback_service._TEMP_PLAYBACK_STACK) == 1

    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 0}
    assert rt.item["url"] == A_URL
    assert rt.loads[-1] == ("temporary_resume", A_URL, 12.0)


def test_outer_timeout_lapsing_under_nested_clip_unwinds_to_original(rt) -> None:
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt, pos=12.0)
    assert (
        client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0.3}).status_code == 200
    )
    assert client.post("/play_temporary", json={"url": T2_URL, "timeout_sec": 0}).status_code == 200
    time.sleep(0.6)  # the outer deadline passes while the nested clip owns playback
    assert rt.item["url"] == T2_URL

    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 0}
    assert rt.item["url"] == A_URL
    assert [load[1] for load in rt.loads if load[0] == "temporary_resume"] == [A_URL]


def test_nested_claim_cannot_retire_parent_before_push(rt, monkeypatch) -> None:
    """The parent watchdog runs a full prune pass between the nested claim and push."""
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200
    parent = playback_service._TEMP_PLAYBACK_STACK[-1]

    armed = threading.Event()
    claimed = threading.Event()
    watchdog_pass = threading.Event()
    real_retire = player.retire_playback_intent_if_current
    real_log = playback_service._log_superseded_frames

    def retire(intent, **kwargs):
        result = real_retire(intent, **kwargs)
        if armed.is_set() and result:
            claimed.set()
            watchdog_pass.wait(1.0)
        return result

    def log_after_prune(count):
        if claimed.is_set() and threading.current_thread() is not threading.main_thread():
            watchdog_pass.set()
        return real_log(count)

    monkeypatch.setattr(player, "retire_playback_intent_if_current", retire)
    monkeypatch.setattr(playback_service, "_log_superseded_frames", log_after_prune)
    armed.set()
    assert client.post("/play_temporary", json={"url": T2_URL, "timeout_sec": 0}).status_code == 200
    armed.clear()

    assert watchdog_pass.is_set()
    assert parent in playback_service._TEMP_PLAYBACK_STACK
    assert len(playback_service._TEMP_PLAYBACK_STACK) == 2
    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 1}
    assert rt.item["url"] == T_URL
    assert client.post("/play_temporary/cancel").json() == {"ok": True, "stack_depth": 0}
    assert rt.item["url"] == A_URL


# --- natural end of an owned temporary clip -----------------------------------


def test_natural_end_restores_interrupted_media_instead_of_advancing(rt, monkeypatch) -> None:
    """natural_end runs on worker threads holding no lock; the restore takes
    the non-reentrant MPV_LOCK itself and must not self-deadlock."""
    monkeypatch.setattr(routes, "_temporary_watchdog", lambda *a, **k: None)
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt, pos=12.0)
    _queue("x")
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 0}).status_code == 200
    rt.item = None  # the clip reached its end

    result: list[str] = []
    worker = threading.Thread(target=lambda: result.append(playback_service.natural_end()))
    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive(), "natural_end deadlocked"
    assert result == ["temporary_restored"]
    assert rt.item["url"] == A_URL
    assert _queue_urls() == ["x"]
    assert not playback_service._TEMP_PLAYBACK_STACK
    assert player.MPV_LOCK.acquire(timeout=1)
    player.MPV_LOCK.release()


def test_temporary_restore_prevents_native_mpv_queue_handoff(rt, monkeypatch, tmp_path):
    """mpv can begin its next file before RelayTV gets to handle EOF."""
    client = TestClient(create_app(testing=True))
    _start_playing_a(client, rt)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path))
    monkeypatch.setattr(player, "_MPV_PROCESS_START_OPTION_ACTIVE", False)
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_AT", 0)
    monkeypatch.setattr(player, "_mpv_up_next_eligible_item", lambda item: True)
    commands = []
    monkeypatch.setattr(player, "mpv_command", lambda cmd: commands.append(cmd) or {"error": "success"})
    assert client.post("/play_temporary", json={"url": T_URL, "timeout_sec": 25}).is_success
    _queue(B_URL)
    assert not player.prime_mpv_up_next_from_queue(force=True)
    assert not any(cmd[0] == "loadfile" for cmd in commands)
    assert client.post("/play_temporary/cancel").json()["ok"]
    assert _queue_urls() == [B_URL]
    monkeypatch.setattr(
        player, "mpv_get_many", lambda props, **kw: {"playlist-pos": 0, "playlist-count": 1}
    )
    assert player.prime_mpv_up_next_from_queue(force=True)
    assert ["loadfile", B_URL, "append-play"] in commands
