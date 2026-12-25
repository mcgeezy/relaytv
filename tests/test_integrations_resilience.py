# SPDX-License-Identifier: GPL-3.0-only
"""Lifecycle, boundary and failure-path tests for the media integrations.

Races here hold the slow half on an event until the competing operation has
really happened, and network limits are exercised against a real local server.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib import error as urlerror

import pytest
from fastapi import HTTPException

from relaytv_app import playback_service, player, state, video_profile
from relaytv_app.integrations import (
    browse_service,
    iptv_service,
    iptv_store,
    jellyfin_receiver,
    jellyfin_service,
    jellyfin_ws,
    plex_auth,
    plex_client,
    plex_service,
    seerr_client,
    seerr_service,
    seerr_sessions,
)


@contextmanager
def _http_server(respond):
    """Serve ``respond(handler)`` for GET and POST on a real loopback socket."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            respond(self)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            respond(self)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _reply(handler, body: bytes, *, status: int = 200, headers: dict | None = None) -> None:
    handler.send_response(status)
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except OSError:
        pass  # A bounded reader hangs up early; that is the point.


# --- INT-3: a finished play must not overwrite what replaced it -------------


@pytest.fixture
def jellyfin_play(monkeypatch):
    """A Jellyfin Play command whose local side effects are observable."""
    jellyfin_service.reset_command_state()
    detail = {
        "item_id": "item-a",
        "title": "Movie A",
        "type": "movie",
        "audio_streams": [{"index": 1, "language": "eng"}],
        "subtitle_streams": [],
        "media_source_id": "ms-a",
    }
    detail_calls: list[str] = []
    monkeypatch.setattr(jellyfin_receiver, "configured_server_url", lambda: "http://jf.local")
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "running": True, "server_url": "http://jf.local"},
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, **_kw: detail_calls.append(iid) or dict(detail),
    )
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *_a, **_kw: {})
    monkeypatch.setattr(jellyfin_receiver, "get_items_metadata_batch", lambda *_a, **_kw: {})
    monkeypatch.setattr(jellyfin_receiver, "session_token", lambda: "tok")
    monkeypatch.setattr(jellyfin_receiver, "api_key", lambda: "")
    monkeypatch.setattr(
        jellyfin_service,
        "smart_item_from_url",
        lambda url, **_kw: {"url": url, "title": "Movie A", "provider": "jellyfin"},
    )
    monkeypatch.setattr(jellyfin_service, "preferred_stream_indices", lambda iid: ("", ""))
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **_kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **_kw: None)
    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_playback_mode": "direct"})
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(state, "_persist_session_payload", lambda *_a: True)
    start_hints: list[str] = []
    monkeypatch.setattr(
        jellyfin_service, "emit_playback_start_hint", lambda: start_hints.append("start")
    )
    events: list[str] = []

    def run(item_ids=("item-a",)):
        payload = {"ItemIds": list(item_ids), "PlayCommand": "PlayNow"}
        return jellyfin_service.handle_command(
            SimpleNamespace(
                action="Play",
                payload=payload,
                url=None,
                title=None,
                start_pos=None,
                use_ytdlp=False,
            ),
            controls={},
            ui={
                "toast": lambda **_kw: None,
                "notification_display_sec": lambda: 1.0,
                "queue_event": lambda *_a, **_kw: None,
                "jellyfin_event": lambda name, **_kw: events.append(name),
            },
        )

    yield SimpleNamespace(
        run=run, detail_calls=detail_calls, start_hints=start_hints, events=events
    )
    jellyfin_service.reset_command_state()


def _publishing_play_now(seen: list[int], *, after=None):
    """Publish like play_item does, then let ``after`` win the race."""

    def play_now(item, **kwargs):
        intent = kwargs.get("playback_intent")
        seen.append(intent)
        now = dict(item)
        state.update_session(now_playing=now, session_state="playing")
        if after is not None:
            after()
        return now

    return play_now


@pytest.mark.parametrize("competitor", ["stop", "newer_play"])
def test_retired_jellyfin_play_leaves_the_new_owner_alone(
    monkeypatch, jellyfin_play, competitor
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def _block():
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(playback_service, "play_now", _publishing_play_now([], after=_block))
    results: list[dict] = []
    worker = threading.Thread(
        target=lambda: results.append(jellyfin_play.run(("item-a", "item-b"))), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(5)
        if competitor == "stop":
            player.retire_playback_intents("stop_current")
            state.update_session(now_playing=None, session_state="idle")
            owner = None
        else:
            player.claim_playback_intent()
            owner = {"url": "https://example.test/new.mp4", "title": "Newer"}
            state.update_session(now_playing=owner, session_state="playing")
    finally:
        release.set()
        worker.join(5)

    assert not worker.is_alive()
    assert results and results[0]["superseded"] is True
    assert state.NOW_PLAYING == owner
    assert jellyfin_play.start_hints == []
    assert jellyfin_play.events == []
    # The rest of the retired list does not trail the new owner either.
    assert list(state.QUEUE) == []


def test_stop_while_the_rest_of_the_list_loads_keeps_it_out_of_the_queue(
    monkeypatch, jellyfin_play
) -> None:
    def _stop_meanwhile(*_a, **_kw):
        player.retire_playback_intents("stop_current")
        state.update_session(now_playing=None, session_state="idle")
        return {}

    monkeypatch.setattr(playback_service, "play_now", _publishing_play_now([]))
    monkeypatch.setattr(jellyfin_receiver, "get_items_metadata_batch", _stop_meanwhile)
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", _stop_meanwhile)

    out = jellyfin_play.run(("item-a", "item-b"))

    assert (out["superseded"], out["cancelled"], out["queued_count"]) == (True, True, 0)
    assert list(state.QUEUE) == []
    assert state.NOW_PLAYING is None
    assert jellyfin_play.start_hints == []


def test_owned_jellyfin_play_with_a_list_queues_the_rest(monkeypatch, jellyfin_play) -> None:
    monkeypatch.setattr(playback_service, "play_now", _publishing_play_now([]))
    out = jellyfin_play.run(("item-a", "item-b", "item-c"))
    assert "superseded" not in out
    assert [entry["jellyfin_item_id"] for entry in state.QUEUE] == ["item-b", "item-c"]


def test_owned_jellyfin_play_publishes_and_announces_without_refetching(
    monkeypatch, jellyfin_play
) -> None:
    intents: list[int] = []
    calls_at_play: list[int] = []
    publish = _publishing_play_now(intents)

    def play_now(item, **kwargs):
        calls_at_play.append(len(jellyfin_play.detail_calls))
        return publish(item, **kwargs)

    monkeypatch.setattr(playback_service, "play_now", play_now)

    out = jellyfin_play.run()

    assert "superseded" not in out
    assert intents == [player.current_playback_intent()]
    assert state.NOW_PLAYING["jellyfin_item_id"] == "item-a"
    assert state.NOW_PLAYING["audio_streams"] == [{"index": 1, "language": "eng"}]
    assert jellyfin_play.start_hints == ["start"]
    # No server round trip between starting playback and publishing it.
    assert calls_at_play == [len(jellyfin_play.detail_calls)]


def test_replacement_reports_run_inside_the_owned_effect(monkeypatch, jellyfin_play) -> None:
    """The stopped report runs with the non-reentrant intent lock already held."""
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda _name: 12.0)
    state.update_session(
        now_playing={
            "url": "http://jf.local/Videos/old/stream",
            "provider": "jellyfin",
            "jellyfin_item_id": "old-item",
        },
        session_state="playing",
    )
    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", lambda _p: {"ok": True})
    stopped: list[str] = []
    done = threading.Event()

    def _stopped(payload):
        stopped.append(payload["ItemId"])
        done.set()
        return {"ok": True}

    monkeypatch.setattr(jellyfin_receiver, "send_playback_stopped_once", _stopped)
    monkeypatch.setattr(playback_service, "play_now", _publishing_play_now([]))
    results: list[dict] = []
    worker = threading.Thread(target=lambda: results.append(jellyfin_play.run()), daemon=True)
    worker.start()
    worker.join(5)

    assert not worker.is_alive(), "reporting the replaced item deadlocked"
    assert done.wait(5)
    assert stopped == ["old-item"]
    assert jellyfin_service._OUTBOUND_STOPPED_INTENT == player.current_playback_intent()


# --- INT-4: upstream bodies are bounded -------------------------------------


@pytest.mark.parametrize(
    "fetch",
    [
        pytest.param(lambda url: jellyfin_receiver._get_json(url), id="receiver"),
        pytest.param(lambda url: browse_service._custom_jf_get_json(url), id="custom-get"),
        pytest.param(lambda url: browse_service._custom_jf_post_json(url, {}), id="custom-post"),
    ],
)
def test_oversized_json_body_is_refused(monkeypatch, fetch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "_MAX_JSON_RESPONSE_BYTES", 1024)
    sizes = {"/fits": 1024, "/over": 1025}

    def respond(handler):
        size = sizes[handler.path]
        _reply(handler, b'{"a":"' + b"x" * (size - 8) + b'"}')

    with _http_server(respond) as base:
        assert len(fetch(f"{base}/fits")["a"]) == 1024 - 8
        with pytest.raises(ValueError, match="exceeds"):
            fetch(f"{base}/over")


def test_error_body_read_is_bounded_and_still_reported() -> None:
    reads: list[int] = []

    class _Body:
        def read(self, limit=-1):
            reads.append(limit)
            return b"proxy says no " + b"x" * (max(0, limit) - 14)

        def close(self):
            pass

    exc = urlerror.HTTPError("http://jf.local", 503, "Unavailable", {}, _Body())
    message = jellyfin_receiver._format_http_error(exc)

    assert reads == [8 * 1024]
    assert message.startswith("HTTP 503: proxy says no")


# --- INT-5: control socket and receiver lifecycle ---------------------------


def _thread(alive_until: threading.Event) -> threading.Thread:
    thread = threading.Thread(target=alive_until.wait, args=(10,), daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize("dead", ["worker", "reader"])
def test_half_dead_control_session_is_retired_and_replaced(monkeypatch, dead) -> None:
    identity = ("http://jf.lan:8096", "relaytv-den", "fp")
    release = threading.Event()
    finished = threading.Event()
    finished.set()
    half_dead = jellyfin_ws._Session(identity)
    half_dead.reader = _thread(finished if dead == "reader" else half_dead.stop)
    half_dead.worker = _thread(finished if dead == "worker" else half_dead.stop)
    getattr(half_dead, dead).join(5)
    monkeypatch.setattr(jellyfin_ws, "_CURRENT", half_dead)
    monkeypatch.setattr(jellyfin_ws, "_identity", lambda: identity)
    monkeypatch.setattr(jellyfin_ws, "enabled", lambda: True)
    monkeypatch.setattr(jellyfin_ws, "_ws_connect", object())
    monkeypatch.setattr(jellyfin_ws, "_socket_worker", lambda _s: release.wait(10))
    monkeypatch.setattr(jellyfin_ws, "_command_worker", lambda _s: release.wait(10))
    try:
        jellyfin_ws.ensure_running()
        replacement = jellyfin_ws._CURRENT
        assert replacement is not half_dead
        assert replacement.reader.is_alive() and replacement.worker.is_alive()
        # The surviving half was told to stop, not left running alongside.
        assert half_dead.stop.is_set()
        assert not half_dead.reader.is_alive() and not half_dead.worker.is_alive()

        jellyfin_ws.ensure_running()
        assert jellyfin_ws._CURRENT is replacement, "restarted a healthy session"
    finally:
        release.set()
        half_dead.stop.set()


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_keepalive_uses_the_default(raw) -> None:
    value = json.loads(f'{{"Data": {raw}}}')["Data"]
    assert jellyfin_ws._keepalive_interval(value) == jellyfin_ws._DEFAULT_KEEPALIVE_SEC / 2.0


def test_retired_reader_cannot_queue_commands_or_count_them(monkeypatch) -> None:
    live = jellyfin_ws._Session(("http://new", "d", "f"))
    retired = jellyfin_ws._Session(("http://old", "d", "f"))
    monkeypatch.setattr(jellyfin_ws, "_CURRENT", live)
    jellyfin_ws._reset_state()

    jellyfin_ws._submit(retired, "play", {})
    assert retired.commands.empty()
    assert jellyfin_ws.status()["commands_received"] == 0

    jellyfin_ws._submit(live, "play", {})
    assert live.commands.qsize() == 1
    assert jellyfin_ws.status()["commands_received"] == 1


@pytest.fixture
def connected_receiver(monkeypatch):
    for name, value in {
        "_API_KEY": "",
        "_AUTH_MODE": "user_login",
        "_ACCESS_TOKEN": "tok-1",
        "_LAST_STOPPED_SIGNATURE": "",
        "_LAST_STOPPED_TS": 0.0,
    }.items():
        monkeypatch.setattr(jellyfin_receiver, name, value)
    for name, value in {
        "enabled": True,
        "running": True,
        "authenticated": True,
        "server_url": "http://127.0.0.1:1",
    }.items():
        monkeypatch.setitem(jellyfin_receiver._STATUS, name, value)
    monkeypatch.setenv("RELAYTV_JELLYFIN_STOPPED_DEDUPE_SEC", "30")
    yield


def test_failed_stopped_report_can_be_retried(monkeypatch, connected_receiver) -> None:
    posts: list[int] = []

    def respond(handler):
        posts.append(1)
        _reply(handler, b"", status=503 if len(posts) == 1 else 204)

    payload = {"ItemId": "item-1", "PositionTicks": 5}
    with _http_server(respond) as base:
        monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", base)
        assert jellyfin_receiver.send_playback_stopped_once(payload)["ok"] is False
        retried = jellyfin_receiver.send_playback_stopped_once(payload)
        repeated = jellyfin_receiver.send_playback_stopped_once(payload)

    assert retried["ok"] is True and "suppressed_duplicate_stopped" not in retried
    assert repeated["suppressed_duplicate_stopped"] is True
    assert len(posts) == 2


def test_failed_stopped_report_keeps_a_newer_latch(monkeypatch, connected_receiver) -> None:
    def _post(*_a, **_kw):
        # Another item's stopped report claims the latch while this one waits.
        assert not jellyfin_receiver._stopped_duplicate_suppressed({"ItemId": "b"}, time.time())
        raise OSError("connection reset")

    monkeypatch.setattr(jellyfin_receiver, "_post_json_for", _post)
    assert jellyfin_receiver.send_playback_stopped_once({"ItemId": "a"})["ok"] is False
    assert jellyfin_receiver._stopped_duplicate_suppressed({"ItemId": "b"}, time.time())


def test_late_401_from_the_old_configuration_keeps_the_new_session(
    monkeypatch, connected_receiver
) -> None:
    def respond(handler):
        # A configuration change that keeps the same token (a rename) commits
        # while the request is in flight.
        jellyfin_receiver._advance_config_generation()
        _reply(handler, b"", status=401)

    with _http_server(respond) as base:
        with pytest.raises(urlerror.HTTPError):
            jellyfin_receiver._get_json(f"{base}/Items", token="tok-1")
    assert jellyfin_receiver._ACCESS_TOKEN == "tok-1"

    with _http_server(lambda handler: _reply(handler, b"", status=401)) as base:
        with pytest.raises(urlerror.HTTPError):
            jellyfin_receiver._get_json(f"{base}/Items", token="tok-1")
    assert jellyfin_receiver._ACCESS_TOKEN == ""


def test_receiver_reuses_one_opener(monkeypatch) -> None:
    built: list[int] = []
    real = jellyfin_receiver.url_boundary.safe_http_opener
    monkeypatch.setattr(
        jellyfin_receiver.url_boundary,
        "safe_http_opener",
        lambda *a, **kw: built.append(1) or real(*a, **kw),
    )
    with _http_server(lambda handler: _reply(handler, b'{"ok": true}')) as base:
        for _ in range(3):
            assert jellyfin_receiver._get_json(f"{base}/x") == {"ok": True}
    assert built == []


# --- INT-6: unified browse --------------------------------------------------


@pytest.fixture
def browse_state():
    def clear():
        for store in (
            browse_service._SERVER_METRICS,
            browse_service._DEDUPED_ITEMS,
            browse_service._DEDUPE_KEY_TO_ITEM_IDS,
            browse_service._SERIES_GROUPS,
        ):
            store.clear()

    clear()
    yield
    clear()


@pytest.mark.parametrize(
    "text",
    [
        "GET http://plex.lan:32400/hubs?X-Plex-Token=sekrit-1 failed",
        "GET http://jf.lan/Items?api_key=sekrit-1 failed",
        "bad url http://admin:sekrit-1@jf.lan/Items",
        "header X-Emby-Token: sekrit-1 rejected",
    ],
)
def test_browse_errors_are_sanitized_in_status_and_logs(
    monkeypatch, browse_state, caplog, text
) -> None:
    server = {"id": "srv", "type": "plex", "server_url": "http://plex.lan:32400", "enabled": True}

    def _fail(_server):
        raise RuntimeError(text)

    monkeypatch.setattr(browse_service, "_custom_plex_client", _fail)
    with caplog.at_level("DEBUG"):
        browse_service._fetch_server_home_buckets(server, limit=5, refresh=False)

    reported = browse_service._public_server_entry(server)["last_error"]
    assert reported and "sekrit-1" not in reported
    assert "browse_home_server_failed" in caplog.text
    assert "sekrit-1" not in caplog.text


def _movie(sid: str, raw: str, **extra) -> dict:
    return {
        "item_id": browse_service.encode_item_id(sid, raw),
        "source_id": sid,
        "type": "movie",
        "title": "The Thing",
        **extra,
    }


def test_hung_server_does_not_stall_the_healthy_ones(monkeypatch, browse_state) -> None:
    release = threading.Event()
    servers = [{"id": "hung", "type": "jellyfin"}, {"id": "ok", "type": "jellyfin"}]
    monkeypatch.setattr(browse_service, "_active_servers", lambda: servers)
    monkeypatch.setattr(
        browse_service,
        "status_summary",
        lambda: {
            "connected": True,
            "active_server_count": 2,
            "best_latency_ms": 1.0,
            "servers": [],
        },
    )
    monkeypatch.setattr(browse_service, "_FANOUT_TIMEOUT_SEC", 0.3)

    def _catalog(server, **_kw):
        if server["id"] == "hung":
            release.wait(10)
        return [_movie(server["id"], "m1", year="1982")], 1

    def _home(server, **_kw):
        if server["id"] == "hung":
            release.wait(10)
        return {"recently_added_movies": [_movie(server["id"], "m1")]}

    monkeypatch.setattr(browse_service, "_fetch_server_catalog_items", _catalog)
    monkeypatch.setattr(browse_service, "_fetch_server_home_buckets", _home)
    started = time.monotonic()
    try:
        listing = browse_service.list_unified_movies()
        home = browse_service.get_unified_home()
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert elapsed < 5
    assert [it["source_id"] for it in listing["items"]] == ["ok"]
    assert [it["source_id"] for it in home["rows"][0]["items"]] == ["ok"]
    metrics = browse_service.get_server_metrics("hung")
    assert metrics["connected"] is False and "too long" in metrics["last_error"]


def test_hung_series_source_does_not_stall_seasons_or_episodes(monkeypatch, browse_state) -> None:
    release = threading.Event()
    monkeypatch.setattr(browse_service, "_FANOUT_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(browse_service, "status_summary", lambda: {"connected": True})
    monkeypatch.setattr(
        browse_service,
        "_series_member_sources",
        lambda _sid: [
            ({"id": "hung", "type": "plex"}, "/library/metadata/1"),
            ({"id": "jf_primary", "type": "jellyfin"}, "show"),
        ],
    )
    monkeypatch.setattr(browse_service, "_custom_plex_client", lambda _s: release.wait(10))
    monkeypatch.setattr(
        jellyfin_receiver,
        "list_series_seasons",
        lambda *_a, **_kw: {"seasons": [{"season_id": "s1", "season_number": 1}]},
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "list_series_episodes",
        lambda *_a, **_kw: {
            "episodes": [
                {
                    "item_id": "e1",
                    "type": "episode",
                    "title": "Pilot",
                    "season_number": 1,
                    "episode_number": 1,
                }
            ]
        },
    )
    started = time.monotonic()
    try:
        seasons = browse_service.list_unified_series_seasons("show")
        episodes = browse_service.list_unified_series_episodes("show", season_number=1)
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert elapsed < 5
    assert [s["season_number"] for s in seasons["seasons"]] == [1]
    assert [e["title"] for e in episodes["episodes"]] == ["Pilot"]


def test_a_slow_only_server_is_still_waited_for(monkeypatch, browse_state) -> None:
    """The first deadline protects healthy servers; with none, it protects nobody."""
    monkeypatch.setattr(browse_service, "_FANOUT_TIMEOUT_SEC", 0.05)

    def _slow():
        time.sleep(0.4)
        return "rows"

    assert browse_service._fan_out([("only", _slow)], operation="home") == ["rows"]


def test_fan_out_total_wait_is_bounded_when_nothing_answers(monkeypatch, browse_state) -> None:
    release = threading.Event()
    monkeypatch.setattr(browse_service, "_FANOUT_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(browse_service, "_FANOUT_FIRST_RESULT_TIMEOUT_SEC", 0.2)
    started = time.monotonic()
    try:
        assert browse_service._fan_out([("a", lambda: release.wait(10))], operation="home") == []
        assert time.monotonic() - started < 5
    finally:
        release.set()


@pytest.mark.parametrize("reverse", [False, True])
def test_dedupe_keeps_conflicting_tmdb_ids_apart(browse_state, reverse) -> None:
    items = [
        _movie("a", "1", year="1982", tmdb_id=1091),
        _movie("b", "2", year="1982", tmdb_id=60935),
    ]
    if reverse:
        items.reverse()
    assert len(browse_service.deduplicate_items(items)) == 2
    # A copy with no id of its own joins one of them, and does not bridge both.
    merged = browse_service.deduplicate_items([*items, _movie("c", "3", year="1982")])
    assert sorted(it["source_count"] for it in merged) == [1, 2]


def test_dedupe_keeps_distinct_items_from_one_server(browse_state) -> None:
    deduped = browse_service.deduplicate_items(
        [
            _movie("a", "theatrical", year="1982"),
            _movie("a", "final-cut", year="1982"),
            _movie("b", "other", year="1982"),
            # The same entry listed in two rows is still one item.
            _movie("a", "theatrical", year="1982"),
        ]
    )
    assert [it["item_id"] for it in deduped] == [
        browse_service.encode_item_id("a", "theatrical"),
        browse_service.encode_item_id("a", "final-cut"),
    ]
    assert [it["source_count"] for it in deduped] == [2, 1]
    # The namesake shares a dedupe key; it must not evict the merged overlay.
    assert deduped[0]["item_id"] in browse_service._DEDUPED_ITEMS


def test_dedupe_same_source_rule_holds_past_an_unrelated_namesake(browse_state) -> None:
    deduped = browse_service.deduplicate_items(
        [
            _movie("b", "original", year="1951"),
            _movie("a", "remake", year="1982"),
            _movie("a", "remake-directors-cut", year="1982"),
        ]
    )
    assert len(deduped) == 3


def test_namesake_order_change_keeps_the_current_overlay(browse_state) -> None:
    first = [_movie("a", "1"), _movie("b", "1")]
    second = [_movie("a", "2", resume_pos=60.0), _movie("b", "2", resume_pos=90.0)]
    browse_service.deduplicate_items([*first, *second])
    deduped = browse_service.deduplicate_items([*second, first[0]])
    assert [it["source_count"] for it in deduped] == [2, 1]
    assert deduped[0]["item_id"] in browse_service._DEDUPED_ITEMS


def test_primary_plex_items_compare_by_path_not_by_random_reference(
    monkeypatch, browse_state
) -> None:
    session = SimpleNamespace(account_id="acct", machine_id="m", reference_key=b"k" * 32)
    catalog = plex_service.PlexCatalogService(
        SimpleNamespace(selected_server_session=lambda: session)
    )
    monkeypatch.setattr(plex_service, "catalog_service", catalog)

    def plex_movie(path):
        return _movie("plex_primary", catalog._reference(session, "item", path, "movie"))

    same = [plex_movie("/library/metadata/1"), plex_movie("/library/metadata/1")]
    assert same[0]["item_id"] != same[1]["item_id"]
    assert len(browse_service.deduplicate_items(same)) == 1
    distinct = [plex_movie("/library/metadata/1"), plex_movie("/library/metadata/2")]
    assert len(browse_service.deduplicate_items(distinct)) == 2


def test_dedupe_stays_linear_for_same_titled_libraries(monkeypatch, browse_state) -> None:
    """Counted, not timed: how often a group is asked whether it takes an item."""
    asked = {"n": 0}
    real = browse_service._DedupeGroup.accepts

    def counting(self, **kwargs):
        asked["n"] += 1
        return real(self, **kwargs)

    monkeypatch.setattr(browse_service._DedupeGroup, "accepts", counting)
    count = 400
    items = [_movie(sid, str(i)) for sid in ("a", "b") for i in range(count)]
    deduped = browse_service.deduplicate_items(items)

    assert len(deduped) == count
    assert all(it["source_count"] == 2 for it in deduped)
    assert asked["n"] <= 4 * len(items)


@pytest.fixture
def custom_plex(monkeypatch):
    """One custom Plex movie, with the server's transcode decision scripted."""
    media = {
        "id": "900",
        "container": "mkv",
        "videoCodec": "h264",
        "audioCodec": "aac",
        "bitrate": 6000,
        "Part": [
            {
                "id": "77",
                "key": "/library/parts/77/movie.mkv",
                "Stream": [
                    {"id": "20", "streamType": 2, "languageCode": "eng", "default": 1},
                    {"id": "21", "streamType": 2, "languageCode": "jpn"},
                    {"id": "30", "streamType": 3, "languageCode": "eng"},
                ],
            }
        ],
    }
    control = SimpleNamespace(
        media=media, settings={"plex_playback_mode": "auto"}, decision="transcode", queries=[]
    )

    class _Client:
        def get(self, path, *, query=None):
            if path != plex_service.TRANSCODE_DECISION_PATH:
                record = {"type": "movie", "key": "/library/metadata/1", "Media": [media]}
                return {"MediaContainer": {"Metadata": [record]}}
            control.queries.append(dict(query or {}))
            if isinstance(control.decision, Exception):
                raise control.decision
            part = {"decision": control.decision, "Stream": []}
            return {"MediaContainer": {"Metadata": [{"Media": [{"Part": [part]}]}]}}

    monkeypatch.setattr(
        browse_service,
        "_custom_plex_item_source",
        lambda _iid: (
            {"id": "srv", "type": "plex", "server_url": "http://plex.lan:32400", "token": "t"},
            "/library/metadata/1",
        ),
    )
    monkeypatch.setattr(browse_service, "_custom_plex_client", lambda _srv: _Client())
    monkeypatch.setattr(state, "get_settings", lambda: dict(control.settings))
    monkeypatch.setattr(browse_service, "_CUSTOM_PLEX_TRANSCODE_SESSIONS", {})
    control.requires_transcode = False
    monkeypatch.setattr(
        plex_service.PlexCatalogService,
        "_profile_requires_transcode",
        staticmethod(lambda _media, _part: control.requires_transcode),
    )
    control.resolve = lambda **item: browse_service.resolve_custom_plex_playback_item(
        {"plex_item_id": "ms~srv~/library/metadata/1", **item}
    )
    return control


@pytest.mark.parametrize(
    ("tracks", "expected"),
    [
        ({"plex_audio_id": "21"}, {"audioStreamID": "21"}),
        ({"plex_subtitle_id": "30"}, {"subtitleStreamID": "30"}),
    ],
)
def test_custom_plex_explicit_track_asks_for_a_conversion(custom_plex, tracks, expected) -> None:
    resolved = custom_plex.resolve(**tracks)

    assert resolved["plex_stream_mode"] == "transcode"
    assert len(custom_plex.queries) == 1
    query = custom_plex.queries[0]
    assert query["directPlay"] == 0
    assert expected.items() <= query.items()


@pytest.mark.parametrize("tracks", [{"plex_audio_id": "21"}, {"plex_subtitle_id": "30"}])
def test_custom_plex_direct_mode_refuses_explicit_tracks(custom_plex, tracks) -> None:
    custom_plex.settings["plex_playback_mode"] = "direct"
    with pytest.raises(plex_client.PlexError) as caught:
        custom_plex.resolve(**tracks)
    assert (caught.value.code, caught.value.status_code) == ("plex_track_requires_transcode", 400)
    # Turning subtitles off names no track, so it still plays the original.
    assert custom_plex.resolve(plex_subtitle_id="off")["plex_stream_mode"] == "direct"


def test_custom_plex_bitrate_cap_is_applied_in_auto_mode(custom_plex) -> None:
    custom_plex.settings["plex_max_bitrate"] = 4000
    assert custom_plex.resolve()["plex_stream_mode"] == "transcode"
    assert custom_plex.queries[0]["maxVideoBitrate"] == 4000

    # The server may still find that the original fits.
    custom_plex.decision = "directplay"
    assert custom_plex.resolve()["plex_stream_mode"] == "direct"

    # Known to fit: no need to ask.
    custom_plex.queries.clear()
    custom_plex.settings["plex_max_bitrate"] = 8000
    assert custom_plex.resolve()["plex_stream_mode"] == "direct"
    assert custom_plex.queries == []


@pytest.mark.parametrize(
    "decision",
    [
        plex_client.PlexError("plex_unreachable", "Plex could not be reached", status_code=502),
        RuntimeError("boom"),
        "unplayable",
    ],
)
def test_custom_plex_decision_failure_only_falls_back_when_the_original_plays(
    custom_plex, decision
) -> None:
    custom_plex.decision = decision
    custom_plex.requires_transcode = True
    with pytest.raises(plex_client.PlexError) as caught:
        custom_plex.resolve()
    assert caught.value.status_code == 502

    custom_plex.requires_transcode = False
    fallback = custom_plex.resolve(plex_audio_id="21")
    assert fallback["plex_stream_mode"] == "direct"
    assert fallback["audio_language"] == "jpn"


# --- INT-7: IPTV ------------------------------------------------------------


def _parse_one(monkeypatch, *lines: str) -> dict:
    monkeypatch.setattr(
        iptv_service.url_boundary, "has_forbidden_resolved_address", lambda _h: False
    )
    body = "\n".join(["#EXTM3U", *lines, "http://stream.example/live"])
    return iptv_service.parse_m3u(body)[0]


@pytest.mark.parametrize(
    ("logo", "expected"),
    [
        ("http://user:pw@img.example/a.png", ""),
        ("http://user@img.example/a.png", ""),
        ("http://img.example/a.png?w=9&api_key=sekrit", "http://img.example/a.png?w=9"),
        ("http://img.example/a.png?w=9#token=sekrit", "http://img.example/a.png?w=9"),
        # Nothing to remove: not even the encoding or host casing may change.
        ("http://Img.example/r?u=http://b.example/x.png&v", "http://Img.example/r?u=http://b.example/x.png&v"),
    ],
)
def test_m3u_logo_url_never_carries_credentials(monkeypatch, logo, expected) -> None:
    assert _parse_one(monkeypatch, f'#EXTINF:-1 tvg-logo="{logo}",One')["logo_url"] == expected


@pytest.mark.parametrize("tag", ["#EXTVLCOPT", "#KODIPROP"])
def test_m3u_header_options_are_always_sendable(monkeypatch, tag) -> None:
    entry = _parse_one(
        monkeypatch,
        "#EXTINF:-1,One",
        f"{tag}:http-user-agent=Moz\x00illa\x07/5 \U0001f4fa\x7f\x9f caf\xe9",
        f"{tag}:http-referrer=http://ref.example/\t" + "a" * 600,
    )
    assert entry["user_agent"] == "Mozilla/5  caf\xe9"
    assert entry["referrer"].startswith("http://ref.example/aaa")
    assert len(entry["referrer"]) == 512
    # The real consumer: http.client raises on anything it cannot encode.
    connection = http.client.HTTPConnection("stream.example")
    connection.putrequest("GET", "/")
    connection.putheader("User-Agent", entry["user_agent"])
    connection.putheader("Referer", entry["referrer"])


@pytest.fixture
def iptv_channel(monkeypatch, tmp_path):
    store = iptv_store.IptvStore(str(tmp_path / "iptv.db"))
    monkeypatch.setattr(iptv_service, "store", lambda: store)
    monkeypatch.setattr(iptv_service, "_assert_fetch_target_allowed", lambda _u: None)
    monkeypatch.setattr(
        iptv_service.url_boundary, "has_forbidden_resolved_address", lambda _h: False
    )
    store.create_source(
        source_id="src",
        name="Src",
        kind="upload",
        location="",
        content="x",
        preset_id="",
        refresh_interval_sec=600,
    )
    entries = iptv_service._assign_channel_ids(
        "src",
        [
            {
                "name": "One",
                "stream_url": "http://stream.example/live",
                # As stored before the parser cleaned these.
                "user_agent": "Bad\x00Agent",
                "referrer": "",
                "upstream_index": 0,
            }
        ],
    )
    store.replace_catalog("src", entries)
    return store, entries[0]["channel_id"]


def test_checking_a_channel_deleted_mid_probe_is_a_404(monkeypatch, iptv_channel) -> None:
    store, channel_id = iptv_channel
    probing = threading.Event()
    release = threading.Event()

    def _probe(_request, *, timeout):
        probing.set()
        assert release.wait(5)
        raise OSError("gone")

    monkeypatch.setattr(iptv_service, "_open_fetch_request", _probe)
    raised: list[BaseException] = []

    def _check():
        try:
            iptv_service.check_channel("src", channel_id)
        except BaseException as exc:
            raised.append(exc)

    worker = threading.Thread(target=_check, daemon=True)
    worker.start()
    try:
        assert probing.wait(5)
        assert store.delete_source("src")
    finally:
        release.set()
        worker.join(5)

    assert len(raised) == 1 and isinstance(raised[0], HTTPException)
    assert raised[0].status_code == 404


def test_headers_stored_before_the_parser_cleaned_them_are_cleaned_on_use(iptv_channel) -> None:
    _store, channel_id = iptv_channel
    item = iptv_service._playable_item("src", channel_id)
    assert item["http_headers"] == {"User-Agent": "BadAgent"}


# --- CR-7 and Seerr ---------------------------------------------------------


@pytest.fixture
def seerr_config(monkeypatch):
    config = seerr_client.SeerrConfig(
        enabled=True,
        server_url="http://seerr.local:5055",
        api_key="",
        shared_requests_enabled=False,
        request_user_id=None,
        request_mode="caller_session",
    )
    monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: config)
    seerr_service._clear_request_metadata_cache()
    seerr_sessions.retire_all()
    yield config
    seerr_service._clear_request_metadata_cache()
    seerr_sessions.retire_all()


def _request_row() -> dict:
    return {"media_type": "movie", "media_id": 77}


@pytest.mark.parametrize("language", ["", "   ", None])
def test_empty_seerr_language_fetches_the_server_default(seerr_config, language) -> None:
    queries: list[object] = []

    class _Client:
        def get(self, _path, *, query=None):
            queries.append(query)
            return {"id": 77, "mediaType": "movie", "title": "Der Wüstenplanet"}

    row = _request_row()
    seerr_service._enrich_request_metadata(seerr_config, _Client(), [row], language=language)
    assert queries == [None]
    assert row["title"] == "Der Wüstenplanet"


@pytest.mark.parametrize("status", [401, 403])
def test_one_callers_refusal_is_not_cached_for_the_next(seerr_config, status) -> None:
    session_id = "S" * 43
    seerr_sessions._SESSIONS[session_id] = seerr_sessions.CallerSession(
        cookie="connect.sid=x",
        server_url=seerr_config.server_url,
        identity={"id": 1},
        expires_at=time.monotonic() + 60,
    )

    class _Refused:
        def get(self, _path, *, query=None):
            raise seerr_client._http_error(status, session_auth=True)

    class _Allowed:
        def get(self, _path, *, query=None):
            return {"id": 77, "mediaType": "movie", "title": "Dune"}

    refused, allowed = _request_row(), _request_row()
    seerr_service._enrich_request_metadata(
        seerr_config, _Refused(), [refused], session_id=session_id
    )
    seerr_service._enrich_request_metadata(seerr_config, _Allowed(), [allowed])

    assert "title" not in refused
    assert allowed["title"] == "Dune"
    # 401 means the session is over; 403 is only about this title.
    assert (session_id in seerr_sessions._SESSIONS) is (status == 403)


_BAD_LOCATIONS = [
    pytest.param("http://127.0.0.1:notaport/x", id="non-numeric-port"),
    pytest.param("http://127.0.0.1:99999/x", id="port-out-of-range"),
    pytest.param("http://[bad/x", id="unparseable-host"),
]


@pytest.mark.parametrize("location", _BAD_LOCATIONS)
def test_malformed_redirect_is_a_clean_seerr_502(location) -> None:
    with _http_server(
        lambda handler: _reply(handler, b"", status=302, headers={"Location": location})
    ) as base:
        config = seerr_client.SeerrConfig(
            enabled=True,
            server_url=base,
            api_key="k",
            shared_requests_enabled=False,
            request_user_id=None,
        )
        with pytest.raises(seerr_client.SeerrError) as caught:
            seerr_client.SeerrClient(config).get("/status")
    assert caught.value.status_code == 502


# --- Plex client, linking and timeline --------------------------------------


@pytest.mark.parametrize("location", _BAD_LOCATIONS)
@pytest.mark.parametrize("operation", ["get", "stream"])
def test_malformed_redirect_is_a_clean_plex_502(location, operation) -> None:
    identity = plex_client.PlexClientIdentity(
        client_identifier="relaytv", version="1", device_name="TV"
    )
    with _http_server(
        lambda handler: _reply(handler, b"", status=302, headers={"Location": location})
    ) as base:
        client = plex_client.PlexClient(base, token="t", identity=identity)
        with pytest.raises(plex_client.PlexError) as caught:
            if operation == "get":
                client.get("/identity")
            else:
                client.open_stream("/library/parts/1/x.mkv", range_header="")
    assert caught.value.status_code == 502


def test_plex_link_flows_are_capped_by_dropping_the_oldest(tmp_path) -> None:
    class _Cloud:
        def post(self, _path, *, body=None, auth=True):
            return {"id": 1, "code": "pin", "expiresIn": 1800}

    manager = plex_auth.PlexAuthManager(
        store=plex_auth.PlexAuthStore(str(tmp_path / "plex_auth.json")),
        client_identity=plex_client.PlexClientIdentity(
            client_identifier="relaytv", version="1", device_name="TV"
        ),
        client_factory=lambda _url, _token: _Cloud(),
    )
    flows = [
        manager.start_link("browser")["flow_id"] for _ in range(plex_auth.MAX_LINK_FLOWS + 2)
    ]
    assert list(manager._flows) == flows[2:]


@pytest.fixture
def plex_timeline(monkeypatch):
    """Collect timeline sends and run each one when the test says so."""
    pending: list = []

    class _Thread:
        def __init__(self, *, target, **_kw):
            self._target = target

        def start(self):
            pending.append(self._target)

    monkeypatch.setattr(plex_service, "_TIMELINE_LAST", {})
    monkeypatch.setattr(plex_service, "_TIMELINE_PENDING_EVENTS", {})
    monkeypatch.setattr(plex_service, "_TIMELINE_RETIRED_BEFORE_SEQ", 0)
    monkeypatch.setattr(plex_service.threading, "Thread", _Thread)
    now = {"provider": "plex", "plex_item_id": "i1", "history_id": "h1"}
    return SimpleNamespace(
        pending=pending,
        emit=lambda playback_state: plex_service.emit_timeline_hint(
            now, playback_state=playback_state
        ),
    )


def test_failed_plex_stopped_report_can_be_retried(monkeypatch, plex_timeline) -> None:
    sent: list[str] = []
    fail = [True]

    def _report(_now, *, playback_state, **_kw):
        if fail[0]:
            raise plex_client.PlexError("plex_unreachable", "down", status_code=502)
        sent.append(playback_state)
        return True

    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", _report)
    assert plex_timeline.emit("stopped") is True
    assert plex_timeline.emit("stopped") is False, "one report is already on its way"
    plex_timeline.pending.pop()()

    fail[0] = False
    assert plex_timeline.emit("stopped") is True
    plex_timeline.pending.pop()()
    assert sent == ["stopped"]
    assert plex_timeline.emit("stopped") is False


def test_failed_plex_stop_does_not_forget_a_newer_play(monkeypatch, plex_timeline) -> None:
    def _report(_now, **_kw):
        # The item is started again while its stopped report is timing out.
        assert plex_timeline.emit("playing") is True
        raise plex_client.PlexError("plex_timeout", "slow", status_code=504)

    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", _report)
    plex_timeline.emit("stopped")
    plex_timeline.pending.pop(0)()
    assert [entry[1] for entry in plex_service._TIMELINE_LAST.values()] == ["playing"]
