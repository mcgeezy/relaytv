# SPDX-License-Identifier: GPL-3.0-only
"""YouTube post-live detection, local spool relay pipeline, mid-playback spool upgrade, and reaper."""

import asyncio
import os
import subprocess
import time
import pytest
from relaytv_app import player
from relaytv_app import postlive_relay
from relaytv_app import resolver
from smoke_support import _patch_resolver_ytdlp_env
from smoke_support import _patch_relay_popen

pytestmark = pytest.mark.native


@pytest.fixture(autouse=True)
def _reset_postlive_caches():
    with player._MPV_PROP_CACHE_LOCK:
        player._MPV_PROP_CACHE.clear()
        player._MPV_PROP_KEY_TS.clear()
        player._MPV_PROP_CACHE_TS = 0.0
    resolver._SEGMENT_IPV4_CACHE.clear()
    yield
    with player._MPV_PROP_CACHE_LOCK:
        player._MPV_PROP_CACHE.clear()
        player._MPV_PROP_KEY_TS.clear()
        player._MPV_PROP_CACHE_TS = 0.0
    resolver._SEGMENT_IPV4_CACHE.clear()


def test_post_live_processing_toast_has_blank_line_and_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toasts: list[str] = []
    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: toasts.append(text))

    player._notify_post_live_processing(
        {"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"}
    )

    assert toasts == [
        "YouTube is processing this live stream. Replay is not currently available.\n\nProcessing Live"
    ]


@pytest.mark.parametrize(
    "resolve_outcome", ["resolves_post_live_relay_disabled", "raises_processing"]
)
def test_restart_current_keeps_playback_when_post_live_is_processing(
    monkeypatch: pytest.MonkeyPatch,
    resolve_outcome: str,
) -> None:
    toasted: list[object] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"},
        raising=False,
    )
    # Without the relay a resolved post_live stream is only watchable at the
    # live edge, so a restart must keep the running playback.
    monkeypatch.setenv("RELAYTV_POSTLIVE_RELAY", "0")

    def resolve(url):
        if resolve_outcome == "raises_processing":
            raise resolver.YouTubePostLiveProcessingError(url)
        return resolver.ResolvedStreams(stream=url, transport="mpv_ytdl", live_status="post_live")

    monkeypatch.setattr(player, "resolve_streams", resolve)
    monkeypatch.setattr(player, "_notify_post_live_processing", lambda item: toasted.append(item))
    monkeypatch.setattr(
        player,
        "stop_mpv",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must keep playback running")),
    )
    monkeypatch.setattr(
        player,
        "play_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not replay post-live")),
    )

    assert player.restart_current() is None
    assert toasted == [
        {
            "url": "https://youtube.com/watch?v=processing",
            "title": "Processing Live",
        }
    ]


def test_restart_current_replays_post_live_through_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    played: list[dict] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"},
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: (
            calls.append("resolve"),
            resolver.ResolvedStreams(stream=url, transport="mpv_ytdl", live_status="post_live"),
        )[1],
    )
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda *args, **kwargs: calls.append("stop"))
    monkeypatch.setattr(
        player,
        "_post_live_relay_source",
        lambda item, result: (calls.append("relay"), "http://127.0.0.1:8787/postlive/tokr.mkv")[1],
    )

    def fake_play(item, **kwargs):
        calls.append("play")
        played.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    now = player.restart_current()

    # The relay session spawns BEFORE playback stops (a spawn failure must
    # keep the current stream running), and play_item consumes the prepared
    # session instead of re-resolving.
    assert now == {"url": "https://youtube.com/watch?v=processing"}
    assert calls == ["resolve", "relay", "stop", "play"]
    assert played[0]["_prepared_post_live_relay"] == {
        "stream": "http://127.0.0.1:8787/postlive/tokr.mkv"
    }
    assert "_transient_mpv_ytdl_handoff" not in played[0]


def test_restart_current_keeps_playing_when_relay_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    toasts: list[object] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"},
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: resolver.ResolvedStreams(
            stream=url, transport="mpv_ytdl", live_status="post_live"
        ),
    )
    # Relay enabled but the pipeline fails to start (missing ffmpeg, disk,
    # cookie path...): current playback must stay untouched.
    monkeypatch.setattr(player, "_post_live_relay_source", lambda item, result: None)
    monkeypatch.setattr(player, "_notify_post_live_processing", lambda item: toasts.append(item))
    monkeypatch.setattr(player, "stop_mpv", lambda *a, **k: calls.append("stop"))
    monkeypatch.setattr(player, "play_item", lambda *a, **k: calls.append("play"))

    assert player.restart_current() is None
    assert calls == []
    assert toasts and toasts[0]["url"] == "https://youtube.com/watch?v=processing"


def test_resolver_defers_postlive_youtube_to_mpv_ytdl_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://www.youtube.com/watch?v=postlive1"
    calls = _patch_resolver_ytdlp_env(
        monkeypatch,
        "https://segments.example/videoplayback?a=1\n"
        "https://segments.example/videoplayback?a=2\n"
        "post_live\n",
    )

    result = resolver.resolve_streams_ytdlp(url)
    stream, audio = result

    # Segmented live formats 204 without per-segment params, so the page URL
    # goes to mpv and its yt-dlp hook drives the manifest.
    assert stream == url
    assert audio is None
    assert "--print" in calls[0]
    assert "live_status" in calls[0]
    assert "-g" not in calls[0]
    assert result.transport == "mpv_ytdl"
    assert result.live_status == "post_live"
    assert result.ytdl_format.startswith("bestvideo[")
    assert result.ytdl_format != "auto"
    assert "cookies=" not in result.ytdl_raw_options
    # The winning strategy's base argv is exported verbatim so the post-live
    # relay can re-run the exact strategy: program name + options only, no
    # format selection, print directives, or URL.
    assert result.ytdlp_args
    assert result.ytdlp_args[0] == "yt-dlp"
    assert list(result.ytdlp_args) == calls[0][: len(result.ytdlp_args)]
    assert calls[0][len(result.ytdlp_args)] in ("-f", "--print")
    assert "--print" not in result.ytdlp_args
    assert url not in result.ytdlp_args


def test_resolver_raises_post_live_processing_when_replay_is_unready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://www.youtube.com/watch?v=stillcooking"
    calls: list[list[str]] = []

    class Proc:
        returncode = 1
        stdout = ""
        stderr = "ERROR: [youtube] stillcooking: This live stream recording is not available."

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

    with pytest.raises(resolver.YouTubePostLiveProcessingError):
        resolver.resolve_streams_ytdlp(url)
    assert calls


def test_mpv_ytdl_raw_options_quotes_comma_values() -> None:
    value = "youtube:player_client=default,web_safari"
    out = resolver._mpv_ytdl_raw_options(
        [
            "yt-dlp",
            "--cookies",
            "/data/cookies.txt",
            "--extractor-args",
            value,
            "--no-playlist",
        ]
    )

    # mpv's key/value-list parser has no escape character; comma-bearing
    # values must use its %n% length-prefixed quoting to survive parsing.
    assert out == f"cookies=/data/cookies.txt,extractor-args=%{len(value)}%{value}"


def test_postlive_relay_splits_merge_format_expressions() -> None:
    fmt = "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best"
    assert postlive_relay.split_format_expression(fmt) == (
        "bestvideo[vcodec!*=av01][height<=1080][fps<=60]",
        "bestaudio/best",
    )
    assert postlive_relay.split_format_expression("best") == ("best", None)
    # Empty means the resolver won with yt-dlp's default (bv*+ba/b) — the
    # relay must reproduce that as a split download, never '-f best'
    # (post_live serves no muxed formats; caught live on the appliance).
    assert postlive_relay.split_format_expression("") == ("bv*", "ba")
    assert postlive_relay.split_format_expression("best[height<=720]/b") == (
        "best[height<=720]/b",
        None,
    )
    # A '+' inside brackets is part of a filter, not a merge.
    assert postlive_relay.split_format_expression("bv[format_note*=a+b]+ba") == (
        "bv[format_note*=a+b]",
        "ba",
    )


def test_postlive_relay_session_spawns_winning_strategy_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)
    monkeypatch.setenv("RELAYTV_PORT", "8787")
    url = "https://www.youtube.com/watch?v=postlive1"
    base = ("yt-dlp", "--extractor-args", "youtube:player_client=tv_simply", "--no-playlist")

    session = postlive_relay.create_session(url, "bestvideo[height<=1080]+bestaudio/best", base)
    try:
        assert len(procs) == 3
        video_proc, audio_proc, ffmpeg_proc = procs
        # Each downloader re-runs the resolver's winning strategy verbatim.
        assert video_proc.cmd[: len(base)] == list(base)
        assert video_proc.cmd[len(base) :] == [
            "-f",
            "bestvideo[height<=1080]",
            "--socket-timeout",
            "10",
            "--no-progress",
            "-o",
            "-",
            "--",
            url,
        ]
        assert audio_proc.cmd[len(base) :] == [
            "-f",
            "bestaudio/best",
            "--socket-timeout",
            "10",
            "--no-progress",
            "-o",
            "-",
            "--",
            url,
        ]
        # ffmpeg muxes both downloader stdouts (inherited via pass_fds) into
        # the session's matroska spool file, which it finalizes with
        # duration and cues on clean exit — the basis of the seek upgrade.
        in_fds = [video_proc.stdout.fileno(), audio_proc.stdout.fileno()]
        assert ffmpeg_proc.cmd[0] == "ffmpeg"
        for fd in in_fds:
            assert f"pipe:{fd}" in ffmpeg_proc.cmd
        assert ffmpeg_proc.cmd[-5:-1] == ["-c", "copy", "-f", "matroska"]
        assert ffmpeg_proc.cmd[-1] == session.spool_path
        assert session.spool_path == os.path.join(
            postlive_relay._spool_root(), f"{session.token}.mkv"
        )
        assert ffmpeg_proc.popen_kwargs["stdout"] is subprocess.DEVNULL
        assert list(ffmpeg_proc.popen_kwargs["pass_fds"]) == in_fds
        # The parent's copies of the downloader read ends are closed so the
        # pipeline's fds die with its processes.
        assert video_proc.stdout.closed
        assert audio_proc.stdout.closed
        assert postlive_relay.relay_url(session.token) == (
            f"http://127.0.0.1:8787/postlive/{session.token}.mkv"
        )
        # Each downloader runs in its own writable workdir: the dash
        # fragment downloader stages '--FragN.part' files in cwd even when
        # streaming to stdout, the server's cwd may be read-only, and a
        # shared dir would collide on the identical .part names.
        video_cwd = video_proc.popen_kwargs["cwd"]
        audio_cwd = audio_proc.popen_kwargs["cwd"]
        assert video_cwd != audio_cwd
        assert os.path.isdir(video_cwd) and os.path.isdir(audio_cwd)
    finally:
        postlive_relay.close_all(reason="test teardown")
    # close_session removes the workdirs with the pipeline.
    assert not os.path.exists(video_cwd)
    assert not os.path.exists(audio_cwd)


def test_postlive_relay_absolutizes_relative_path_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The children run from temp workdirs, so relative operator paths (e.g.
    # RELAYTV_YTDLP_COOKIES=cookies.txt) that resolved from the server cwd
    # must be pinned to absolute before the cwd changes.
    procs = _patch_relay_popen(monkeypatch)

    postlive_relay.create_session(
        "https://youtube.com/watch?v=x",
        "best",
        ("yt-dlp", "--cookies", "cookies.txt", "--cache-dir=ytcache", "--no-playlist"),
    )
    try:
        cmd = procs[0].cmd
        cookie_value = cmd[cmd.index("--cookies") + 1]
        assert os.path.isabs(cookie_value)
        assert cookie_value == os.path.abspath("cookies.txt")
        cache_args = [a for a in cmd if a.startswith("--cache-dir=")]
        assert cache_args == [f"--cache-dir={os.path.abspath('ytcache')}"]
        assert "--no-playlist" in cmd
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_spawn_failure_preserves_active_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Supersession happens only after the new pipeline spawned: a spawn
    # failure must leave the currently playing session untouched
    # (restart-in-place spawns the new session before stopping playback).
    _patch_relay_popen(monkeypatch)
    first = postlive_relay.create_session("https://youtube.com/watch?v=a", "best", ("yt-dlp",))

    def broken_popen(cmd, **kwargs):
        raise OSError("no such executable")

    monkeypatch.setattr(postlive_relay.subprocess, "Popen", broken_popen)
    try:
        with pytest.raises(postlive_relay.RelayError):
            postlive_relay.create_session("https://youtube.com/watch?v=b", "best", ("yt-dlp",))
        assert postlive_relay.get_session(first.token) is first
        assert not first.closed
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_default_format_spawns_split_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: the resolver's winning post_live attempt often carries no
    # -f at all (yt-dlp default bv*+ba/b). The relay must reproduce that as a
    # video+audio split — '-f best' asks for a muxed format post_live never
    # serves, and the whole pipeline died on the appliance.
    procs = _patch_relay_popen(monkeypatch)

    postlive_relay.create_session("https://youtube.com/watch?v=x", "", ("yt-dlp",))
    try:
        assert len(procs) == 3
        video_proc, audio_proc, ffmpeg_proc = procs
        assert video_proc.cmd[1:3] == ["-f", "bv*"]
        assert audio_proc.cmd[1:3] == ["-f", "ba"]
        assert ffmpeg_proc.cmd.count("-i") == 2
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_single_format_uses_one_downloader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)

    postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    try:
        assert len(procs) == 2
        ffmpeg_proc = procs[-1]
        assert ffmpeg_proc.cmd.count("-i") == 1
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_supersedes_previous_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)

    first = postlive_relay.create_session("https://youtube.com/watch?v=a", "best", ("yt-dlp",))
    second = postlive_relay.create_session("https://youtube.com/watch?v=b", "best", ("yt-dlp",))
    try:
        # Single-player appliance: the new session tears the old one down.
        assert postlive_relay.get_session(first.token) is None
        assert all(proc.terminated for proc in procs[:2])
        assert postlive_relay.get_session(second.token) is second
        assert first.close_reason == "superseded"
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_close_session_terminates_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)

    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "bv+ba", ("yt-dlp",))
    postlive_relay.close_session(session.token, reason="test")

    assert all(proc.terminated for proc in procs)
    assert postlive_relay.get_session(session.token) is None
    # Idempotent: a second close (e.g. reaper racing the route) is a no-op.
    postlive_relay.close_session(session.token, reason="test again")
    assert session.close_reason == "test"


def test_postlive_relay_stream_allows_exactly_one_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)

    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    with open(session.spool_path, "wb") as spool:
        spool.write(b"mkv-bytes")
    procs[-1].returncode = 0  # the mux finished on its own

    stream = postlive_relay.aiter_stream(session.token)
    assert stream is not None
    # Single-use token: a second attach cannot be served.
    assert postlive_relay.aiter_stream(session.token) is None

    async def _collect(agen) -> bytes:
        chunks = []
        async for part in agen:
            chunks.append(part)
        return b"".join(chunks)

    assert asyncio.run(_collect(stream)) == b"mkv-bytes"
    # Reader EOF closes the session; the downloaders die with it (ffmpeg
    # already exited on its own).
    assert session.closed
    assert session.close_reason == "reader closed"
    assert all(proc.terminated for proc in procs[:-1])
    # The finalized spool outlives the session for the seek upgrade.
    assert postlive_relay.spool_ready_path(session.token) == session.spool_path
    assert os.path.exists(session.spool_path)
    assert postlive_relay.aiter_stream("unknown-token") is None
    postlive_relay.close_all(reason="test teardown")
    assert not os.path.exists(session.spool_path)


def test_postlive_relay_incomplete_spool_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_relay_popen(monkeypatch)

    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    with open(session.spool_path, "wb") as spool:
        spool.write(b"partial")

    # Torn down mid-mux (ffmpeg terminated, never exit 0): the truncated
    # file must never be presented as seekable, nor left on disk.
    assert postlive_relay.spool_ready_path(session.token) is None
    postlive_relay.close_session(session.token, reason="test")
    assert postlive_relay.spool_ready_path(session.token) is None
    assert not os.path.exists(session.spool_path)


def test_postlive_relay_new_session_prunes_completed_spool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)

    first = postlive_relay.create_session("https://youtube.com/watch?v=a", "best", ("yt-dlp",))
    with open(first.spool_path, "wb") as spool:
        spool.write(b"done")
    procs[-1].returncode = 0
    postlive_relay.close_session(first.token, reason="reader closed")
    assert postlive_relay.spool_ready_path(first.token) == first.spool_path

    second = postlive_relay.create_session("https://youtube.com/watch?v=b", "best", ("yt-dlp",))
    try:
        # Single-player appliance: a new play supersedes the kept spool too.
        assert postlive_relay.spool_ready_path(first.token) is None
        assert not os.path.exists(first.spool_path)
    finally:
        postlive_relay.close_session(second.token, reason="test teardown")


def test_postlive_relay_sweep_clears_spool_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(postlive_relay, "_spool_root", lambda: str(tmp_path))
    (tmp_path / "stale.mkv").write_bytes(b"x")
    (tmp_path / "stale-dir").mkdir()

    postlive_relay.sweep_spool_root()

    assert list(tmp_path.iterdir()) == []


def test_post_live_upgrade_step_swaps_to_finalized_spool(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    token = "tokup"
    expected_url = postlive_relay.relay_url(token)
    spool = str(tmp_path / f"{token}.mkv")
    (tmp_path / f"{token}.mkv").write_bytes(b"mkv")
    load_calls: list[tuple] = []
    toasts: list[bool] = []

    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None, **k: (
            load_calls.append((stream_url, start_pos)) or True
        ),
    )
    monkeypatch.setattr(player, "_notify_post_live_seek_ready", lambda: toasts.append(True))

    # Still muxing: keep polling, and a transient path miss is tolerated.
    monkeypatch.setattr(postlive_relay, "spool_ready_path", lambda t: None)
    monkeypatch.setattr(postlive_relay, "get_session", lambda t: object())
    monkeypatch.setattr(player, "mpv_get", lambda key: None)
    assert player._post_live_upgrade_step(token, expected_url, 0) == ("wait", 1)

    # Playback moved on to other media: stop without touching mpv.
    monkeypatch.setattr(player, "mpv_get", lambda key: "https://other/media")
    assert player._post_live_upgrade_step(token, expected_url, 0) == ("stop", 0)

    # Session gone and no finalized spool (relay failed): stop.
    monkeypatch.setattr(postlive_relay, "get_session", lambda t: None)
    assert player._post_live_upgrade_step(token, expected_url, 0) == ("stop", 0)

    # Finalized spool + mpv still on the relay stream: swap at position.
    monkeypatch.setattr(postlive_relay, "spool_ready_path", lambda t: spool)
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda key: expected_url if key == "path" else 123.4,
    )
    assert player._post_live_upgrade_step(token, expected_url, 0) == ("upgraded", 0)
    assert load_calls == [(spool, 123.4)]
    assert toasts == [True]


def test_postlive_relay_reaper_reaps_dead_weight_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_relay_popen(monkeypatch)

    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    try:
        now = session.created_at
        assert postlive_relay._session_expired(session, now) == ""
        # mpv never connected within the grace window.
        assert postlive_relay._session_expired(session, now + 61.0) == "no reader attached"
        # The pipeline died before anyone attached.
        session.ffmpeg_proc.returncode = 1
        assert (
            postlive_relay._session_expired(session, now)
            == "pipeline exited before reader attached"
        )
        session.ffmpeg_proc.returncode = None
        session.reader_attached = True
        assert postlive_relay._session_expired(session, now + 9999.0) == ""
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_postlive_relay_kill_switch_disables_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    procs = _patch_relay_popen(monkeypatch)
    monkeypatch.setenv("RELAYTV_POSTLIVE_RELAY", "0")

    with pytest.raises(postlive_relay.RelayError):
        postlive_relay.create_session("https://youtube.com/watch?v=x", "best", ("yt-dlp",))
    assert procs == []


@pytest.mark.parametrize(
    "resolve_outcome",
    ["post_live_relay_disabled", "post_live_relay_fails", "raises_processing"],
)
def test_play_item_toasts_and_clears_prefetch_when_replay_is_unready(
    monkeypatch: pytest.MonkeyPatch,
    resolve_outcome: str,
) -> None:
    url = "https://youtube.com/watch?v=stillcooking"
    toasted: list[object] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {})
    monkeypatch.setattr(player, "_notify_post_live_processing", lambda item: toasted.append(item))
    monkeypatch.setattr(
        player,
        "start_mpv",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not start playback")),
    )
    # The relay is the primary post_live path; the skip+toast fallback must
    # survive both a disabled relay and one that fails to start.
    if resolve_outcome == "post_live_relay_disabled":
        monkeypatch.setenv("RELAYTV_POSTLIVE_RELAY", "0")
    else:
        monkeypatch.setattr(
            postlive_relay,
            "create_session",
            lambda *a, **k: (_ for _ in ()).throw(postlive_relay.RelayError("spawn failed")),
        )

    def resolve(requested_url):
        if resolve_outcome == "raises_processing":
            raise resolver.YouTubePostLiveProcessingError(requested_url)
        return resolver.ResolvedStreams(
            stream=requested_url,
            transport="mpv_ytdl",
            live_status="post_live",
        )

    monkeypatch.setattr(player, "resolve_streams", resolve)

    item = {
        "url": url,
        "title": "Still cooking",
        "provider": "youtube",
        "_resolved_source_url": url,
        "_resolved_stream": "https://stale.example/segments",
        "_resolved_audio": None,
        "_resolved_at": 0.0,
    }
    with pytest.raises(resolver.YouTubePostLiveProcessingError):
        player.play_item(item, use_resolver=True, cec=False, clear_queue=False, mode="play")

    assert len(toasted) == 1
    assert toasted[0]["url"] == url
    assert "_resolved_stream" not in toasted[0]


def test_play_item_relays_post_live_replay_through_local_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://youtube.com/watch?v=stillcooking"
    load_calls: list[dict[str, object]] = []
    sessions: list[tuple] = []
    relay_toasts: list[object] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None, **kwargs: (
            load_calls.append(
                {"stream": stream_url, "audio": audio_url, "start_pos": start_pos, **kwargs}
            )
            or True
        ),
    )
    monkeypatch.setattr(
        player,
        "start_mpv",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("reused runtime must handle the load")
        ),
    )
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {})
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_pause_reason", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(player, "_notify_post_live_relay", lambda item: relay_toasts.append(item))
    armed: list[str] = []
    monkeypatch.setattr(
        player, "_arm_post_live_relay_upgrade", lambda stream_url: armed.append(stream_url)
    )

    class _Session:
        token = "tok1"

    def fake_create_session(page_url, ytdl_format, ytdlp_args=()):
        sessions.append((page_url, ytdl_format, tuple(ytdlp_args)))
        return _Session()

    monkeypatch.setattr(postlive_relay, "create_session", fake_create_session)
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda requested_url: resolver.ResolvedStreams(
            stream=requested_url,
            transport="mpv_ytdl",
            ytdl_format="bestvideo[height<=1080]+bestaudio/best",
            ytdl_raw_options="extractor-args=youtube:player_client=tv_simply",
            live_status="post_live",
            ytdlp_args=("yt-dlp", "--no-playlist"),
        ),
    )

    now = player.play_item(
        {"url": url, "title": "Still cooking", "provider": "youtube"},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="resume",
        start_pos=42.5,
    )

    # The relay session runs the resolver's winning strategy, and mpv gets a
    # plain loopback stream: muxed audio, no ytdl overrides, and no resume
    # position (the progressive relay is not seekable).
    assert sessions == [
        (url, "bestvideo[height<=1080]+bestaudio/best", ("yt-dlp", "--no-playlist"))
    ]
    assert load_calls == [
        {
            "stream": postlive_relay.relay_url("tok1"),
            "audio": None,
            "start_pos": None,
        }
    ]
    assert relay_toasts and relay_toasts[0]["url"] == url
    assert now["stream"] == postlive_relay.relay_url("tok1")
    # The seek-upgrade watch arms against the exact stream mpv is playing.
    assert armed == [postlive_relay.relay_url("tok1")]


def test_play_item_consumes_prepared_post_live_relay_without_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # restart_current pre-spawns the relay session and stashes its URL;
    # play_item must load it directly — no second resolve, no second
    # session, and no resolved-stream caching of the single-use token.
    url = "https://youtube.com/watch?v=prepared"
    relay_stream = "http://127.0.0.1:8787/postlive/tokprep.mkv"
    load_calls: list[dict[str, object]] = []
    armed: list[str] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None, **kwargs: (
            load_calls.append({"stream": stream_url, "audio": audio_url, "start_pos": start_pos})
            or True
        ),
    )
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {})
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_pause_reason", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(player, "_arm_post_live_relay_upgrade", lambda s: armed.append(s))
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda requested_url: (_ for _ in ()).throw(
            AssertionError("prepared relay must not resolve again")
        ),
    )
    monkeypatch.setattr(
        postlive_relay,
        "create_session",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("prepared relay must not spawn a second session")
        ),
    )

    now = player.play_item(
        {
            "url": url,
            "title": "Prepared replay",
            "provider": "youtube",
            "_prepared_post_live_relay": {"stream": relay_stream},
        },
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="resume",
        start_pos=99.0,
    )

    assert load_calls == [{"stream": relay_stream, "audio": None, "start_pos": None}]
    assert armed == [relay_stream]
    assert now["stream"] == relay_stream
    assert "_resolved_stream" not in now


def test_resolver_postlive_adds_force_ipv4_when_dual_stack_segment_host_blackholes_ipv6(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as _socket

    resolver._SEGMENT_IPV4_CACHE.clear()
    try:
        v6_probe = _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM)
        v6_probe.bind(("::1", 0))
        closed_v6_port = v6_probe.getsockname()[1]
        v6_probe.close()
    except OSError:
        pytest.skip("IPv6 loopback unavailable on test host")

    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as v4_srv:
        v4_srv.bind(("127.0.0.1", 0))
        v4_srv.listen(4)
        open_v4_port = v4_srv.getsockname()[1]

        monkeypatch.setattr(resolver.url_boundary, "is_forbidden_ip_literal", lambda _ip: False)
        monkeypatch.setattr(
            resolver.socket,
            "getaddrinfo",
            lambda host, port, family=0, type=0, *a: [
                (_socket.AF_INET6, _socket.SOCK_STREAM, 6, "", ("::1", closed_v6_port, 0, 0)),
                (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", open_v4_port)),
            ],
        )
        _patch_resolver_ytdlp_env(
            monkeypatch,
            "https://rr3.googlevideo.example/videoplayback?itag=398\n"
            "https://rr3.googlevideo.example/videoplayback?itag=251\n"
            "post_live\n",
        )
        result = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=postlive_v6")
        assert "--force-ipv4" in result.ytdlp_args
        assert "force-ipv4=" in result.ytdl_raw_options

        # Healthy dual-stack IPv6 must NOT force IPv4.
        resolver._SEGMENT_IPV4_CACHE.clear()
        with _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM) as v6_srv:
            v6_srv.bind(("::1", 0))
            v6_srv.listen(4)
            open_v6_port = v6_srv.getsockname()[1]
            monkeypatch.setattr(
                resolver.socket,
                "getaddrinfo",
                lambda host, port, family=0, type=0, *a: [
                    (_socket.AF_INET6, _socket.SOCK_STREAM, 6, "", ("::1", open_v6_port, 0, 0)),
                    (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", open_v4_port)),
                ],
            )
            healthy = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=postlive_ok")
            assert "--force-ipv4" not in healthy.ytdlp_args
            assert "force-ipv4=" not in healthy.ytdl_raw_options

    resolver._SEGMENT_IPV4_CACHE.clear()


def test_mpv_ytdl_raw_options_handles_boolean_ipv4_flags_without_eating_next_arg() -> None:
    out = resolver._mpv_ytdl_raw_options(
        ["yt-dlp", "--force-ipv4", "https://youtube.com/watch?v=x", "-6", "--cookies", "/tmp/c"]
    )
    assert out == "force-ipv4=,force-ipv6=,cookies=/tmp/c"


def test_postlive_route_async_disconnect_closes_session_before_first_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.main import create_app

    procs = _patch_relay_popen(monkeypatch)
    monkeypatch.setattr(postlive_relay, "_SPOOL_POLL_SEC", 0.01)
    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "bv+ba", ("yt-dlp",))
    # Intentionally do NOT create session.spool_path: reproduces ffmpeg waiting
    # on yt-dlp headers when the client (mpv) disconnects.
    app = create_app(testing=True)

    async def _drive_aborted_stream() -> int:
        response_started = asyncio.Event()
        sent_status = 0

        async def receive():
            await response_started.wait()
            await asyncio.sleep(0.05)
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal sent_status
            if message["type"] == "http.response.start":
                sent_status = int(message["status"])
                response_started.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/postlive/{session.token}.mkv",
            "raw_path": f"/postlive/{session.token}.mkv".encode("ascii"),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 54321),
            "server": ("127.0.0.1", 8787),
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=2.0)
        return sent_status

    try:
        status = asyncio.run(_drive_aborted_stream())
        assert status == 200
        deadline = time.monotonic() + 1.0
        while not session.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session.closed is True
        assert session.close_reason == "reader disconnected"
        assert postlive_relay.get_session(session.token) is None
        assert all(proc.terminated for proc in procs)
    finally:
        postlive_relay.close_all(reason="test teardown")


@pytest.mark.parametrize("transition", ["close_current", "stop_current", "clear_session"])
def test_terminal_transitions_close_active_postlive_relay_immediately(
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    from relaytv_app import playback_service, state

    procs = _patch_relay_popen(monkeypatch)
    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "bv+ba", ("yt-dlp",))
    relay_stream = postlive_relay.relay_url(session.token)
    now = {
        "url": "https://youtube.com/watch?v=x",
        "title": "Live Replay",
        "provider": "youtube",
        "stream": relay_stream,
        "history_id": "hist-relay-term",
        "started": 100,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "update_session", lambda **_kw: True)
    monkeypatch.setattr(state, "persist_queue", lambda: None)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda _prop: None)
    monkeypatch.setattr(player, "stop_mpv", lambda **_kw: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)

    try:
        if transition == "close_current":
            playback_service.close_current(idle_surface_enabled=False, keep_shell_allowed=False)
        elif transition == "stop_current":
            playback_service.stop_current()
        else:
            playback_service.clear_session()

        assert session.closed is True
        assert postlive_relay.get_session(session.token) is None
        assert all(proc.terminated for proc in procs)
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_playback_start_watchdog_closes_stalled_postlive_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from relaytv_app import playback_service, state

    procs = _patch_relay_popen(monkeypatch)
    session = postlive_relay.create_session("https://youtube.com/watch?v=x", "bv+ba", ("yt-dlp",))
    relay_stream = postlive_relay.relay_url(session.token)
    now = {
        "url": "https://youtube.com/watch?v=x",
        "title": "Stalled Replay",
        "provider": "youtube",
        "stream": relay_stream,
        "history_id": "hist-watchdog-relay",
        "started": 777,
    }
    events: list[str] = []
    natural_ended = threading.Event()
    orig_close = postlive_relay.close_session

    def tracked_close(tok: str, *, reason: str = "closed") -> None:
        events.append("relay_close")
        orig_close(tok, reason=reason)

    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.08")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: False)
    monkeypatch.setattr(player, "_notify_warn_toast", lambda _msg: None)
    monkeypatch.setattr(postlive_relay, "close_session", tracked_close)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda cmd: events.append(f"mpv_{cmd[0]}") or {"error": "success"},
    )
    monkeypatch.setattr(
        playback_service,
        "natural_end",
        lambda: events.append("natural_end") or natural_ended.set() or "idle",
    )

    try:
        player._arm_playback_start_watchdog(now)
        assert natural_ended.wait(2.0)
        assert events == ["mpv_stop", "relay_close", "natural_end"]
        assert session.closed is True
        assert session.close_reason == "playback start timeout"
        assert all(proc.terminated for proc in procs)
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_buffering_postlive_stream_does_not_inherit_stale_position_or_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import playback_service, state

    # 1. Seed property cache from the outgoing video (263s into a 681.88s VOD).
    player._mpv_cache_update(
        {
            "pause": False,
            "path": "https://youtube.com/watch?v=prev",
            "time-pos": 263.0,
            "duration": 681.88,
            "core-idle": False,
            "eof-reached": False,
        }
    )
    relay_url = "http://127.0.0.1:8787/postlive/tokbuf.mkv"
    now = {
        "url": "https://www.youtube.com/watch?v=e9Ws_48oL30",
        "title": "Live Replay",
        "provider": "youtube",
        "stream": relay_url,
        "live_status": "post_live",
        "history_id": "hist-postlive-buf",
        "started": 500,
    }

    # 2. Transition starts: qt_shell has loaded the relay URL, but byte 1 has
    # not arrived so time-pos and duration are None on the host runtime.
    player.note_playback_started(None)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_requires_live_mpv_ipc", lambda _props=None: False)
    monkeypatch.setattr(
        player,
        "_host_runtime_mpv_properties",
        lambda props: {
            p: (
                False
                if p == "pause"
                else (relay_url if p == "path" else None)
            )
            for p in props
        },
    )
    monkeypatch.setattr(
        player,
        "_mpv_ipc_request_many",
        lambda payloads, timeout=1.0: [{"error": "property unavailable"} for _ in payloads],
    )

    sampled = player.mpv_get_many(["pause", "time-pos", "duration", "path"])
    assert sampled["time-pos"] is None
    assert sampled["duration"] is None

    # 3. Also verify _session_tracker_tick and close_current reject an outgoing
    # runtime path and unfinalized progressive postlive duration.
    session_updates: list[dict] = []
    history_updates: list[tuple] = []
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        state,
        "update_session",
        lambda **kw: session_updates.append(dict(kw)) or True,
    )
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(
        player,
        "update_history_progress",
        lambda item, position_sec=None, duration_sec=None, **kw: history_updates.append(
            (dict(item) if isinstance(item, dict) else item, position_sec, duration_sec)
        ),
    )
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda _props: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {
            "time-pos": 308.31,
            "duration": 681.88,
            "pause": False,
            "playlist-pos": 0,
            "playlist-count": 1,
            "path": "https://youtube.com/watch?v=prev",
            "core-idle": False,
            "eof-reached": False,
        },
    )

    player._session_tracker_tick()
    assert all("now_playing" not in u for u in session_updates)
    assert history_updates == []

    # Even once mpv reports the progressive /postlive/ path with decoded time-pos,
    # un-upgraded progressive duration must stay unset until local-spool upgrade.
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _props: {
            "time-pos": 14.5,
            "duration": 681.88,
            "pause": False,
            "playlist-pos": 0,
            "playlist-count": 1,
            "path": relay_url,
            "core-idle": False,
            "eof-reached": False,
        },
    )
    player._session_tracker_tick()
    assert session_updates[-1]["now_playing"]["resume_pos"] == 14.5
    assert "duration_sec" not in session_updates[-1]["now_playing"]

    history_updates.clear()
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda prop: (
            "https://youtube.com/watch?v=prev"
            if prop == "path"
            else (308.31 if prop == "time-pos" else 681.88)
        ),
    )
    monkeypatch.setattr(player, "stop_mpv", lambda **_kw: None)
    closed = playback_service.close_current(idle_surface_enabled=False, keep_shell_allowed=False)
    assert closed["position"] is None
    assert closed["duration"] is None
    assert history_updates[-1][1] is None
    assert history_updates[-1][2] is None


def test_mpv_get_many_does_not_self_renew_stale_cache_or_bridge_across_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_now = [1000.0]
    active_host_path = ["https://example.com/v1.mp4"]
    monkeypatch.setattr(player.time, "time", lambda: fake_now[0])
    monkeypatch.setenv("RELAYTV_MPV_POLL_CACHE_STALE_SEC", "1.0")
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_requires_live_mpv_ipc", lambda _props=None: False)

    player._mpv_cache_update(
        {
            "pause": False,
            "path": "https://example.com/v1.mp4",
            "time-pos": 100.0,
            "duration": 500.0,
            "core-idle": False,
            "eof-reached": False,
        }
    )
    monkeypatch.setattr(
        player,
        "_host_runtime_mpv_properties",
        lambda props: {
            p: (False if p == "pause" else (active_host_path[0] if p == "path" else None))
            for p in props
        },
    )
    monkeypatch.setattr(
        player,
        "_mpv_ipc_request_many",
        lambda payloads, timeout=1.0: [{"error": "property unavailable"} for _ in payloads],
    )

    # Same item within stale window (0.4s): bridge works once.
    fake_now[0] = 1000.4
    within = player.mpv_get_many(["pause", "time-pos", "duration", "path"])
    assert within["time-pos"] == pytest.approx(100.4)

    # Polling every 0.4s past the original 1.0s stale TTL must NOT keep the
    # stale time-pos alive forever.
    fake_now[0] = 1000.8
    player.mpv_get_many(["pause", "time-pos", "duration", "path"])
    fake_now[0] = 1001.2
    expired = player.mpv_get_many(["pause", "time-pos", "duration", "path"])
    assert expired["time-pos"] is None
    assert expired["duration"] is None

    # Cross-item handoff (e.g. seamless queue advance to v2 before
    # note_playback_started): must NEVER bridge v1's time-pos/duration onto v2.
    fake_now[0] = 2000.0
    player._mpv_cache_update(
        {
            "pause": False,
            "path": "https://example.com/v1.mp4",
            "time-pos": 250.0,
            "duration": 600.0,
            "core-idle": False,
            "eof-reached": False,
        }
    )
    fake_now[0] = 2000.3
    active_host_path[0] = "https://example.com/v2.mp4"
    cross_item = player.mpv_get_many(["pause", "time-pos", "duration", "path"])
    assert cross_item["path"] == "https://example.com/v2.mp4"
    assert cross_item["time-pos"] is None
    assert cross_item["duration"] is None


def test_pi_arm_safe_muxed_selector_falls_back_to_av1_safe_split_on_postlive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "1")
    monkeypatch.setattr("relaytv_app.ytdlp_format_policy.platform.machine", lambda: "aarch64")
    monkeypatch.setattr("relaytv_app.resolver.platform.machine", lambda: "aarch64")
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"decode_profile": "arm_safe", "display_cap_height": 1080, "av1_allowed": False},
    )
    monkeypatch.setattr(resolver.shutil, "which", lambda _name: None)

    class _FailMuxed:
        returncode = 1
        stdout = ""
        stderr = (
            "ERROR: [youtube] e9Ws_48oL30: Requested format is not available. "
            "Use --list-formats for a list of available formats"
        )

    class _OkSplit:
        returncode = 0
        stdout = (
            "https://segments.example/videoplayback?itag=136\n"
            "https://segments.example/videoplayback?itag=251\n"
            "post_live\n"
        )
        stderr = ""

    def fake_run(cmd, check=False, **_kwargs):
        calls.append(list(cmd))
        fmt_arg = cmd[cmd.index("-f") + 1] if "-f" in cmd else ""
        if "+" not in fmt_arg:
            return _FailMuxed()
        return _OkSplit()

    monkeypatch.setattr(resolver, "run", fake_run)

    res = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=e9Ws_48oL30")
    assert res.live_status == "post_live"
    assert res.ytdl_format == "bestvideo[vcodec^=avc1][height<=1080][fps<=30]+bestaudio"
    assert "socket-timeout=" in res.ytdl_raw_options
    assert postlive_relay.split_format_expression(res.ytdl_format) == (
        "bestvideo[vcodec^=avc1][height<=1080][fps<=30]",
        "bestaudio",
    )
    assert len(calls) == 2


def test_relay_replacement_and_natural_end_preserve_incoming_and_close_outgoing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import playback_service, state

    closed_tokens: list[tuple[str, str]] = []
    monkeypatch.setattr(
        postlive_relay,
        "close_session",
        lambda tok, *, reason="closed": closed_tokens.append((tok, reason)),
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **k: True)
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player, "_arm_post_live_relay_upgrade", lambda _s: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda _n: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **k: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda *a, **k: None)
    monkeypatch.setattr(player, "note_playback_failure_if_no_progress", lambda _n: "")
    monkeypatch.setattr(state, "get_tv_state", lambda: {})
    monkeypatch.setattr(state, "update_session", lambda **kw: setattr(state, "NOW_PLAYING", kw.get("now_playing")) or True)

    outgoing_relay = {
        "url": "https://youtube.com/watch?v=old_relay",
        "title": "Old Relay",
        "provider": "youtube",
        "stream": "http://127.0.0.1:8787/postlive/tok_old.mkv",
        "history_id": "hist-old",
        "started": 1,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(outgoing_relay), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)

    # 1. Relay -> relay replacement closes tok_old and preserves tok_new.
    incoming_now = player.play_item(
        {
            "url": "https://youtube.com/watch?v=new_relay",
            "title": "New Relay",
            "provider": "youtube",
            "_prepared_post_live_relay": {"stream": "http://127.0.0.1:8787/postlive/tok_new.mkv"},
        },
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="play",
    )
    assert incoming_now["stream"].endswith("/tok_new.mkv")
    assert closed_tokens == [("tok_old", "playback replaced")]

    # 2. natural_end with a queued relay item closes tok_new and preserves tok_queued.
    closed_tokens.clear()
    monkeypatch.setattr(state, "QUEUE", [{"url": "https://youtube.com/watch?v=q1"}], raising=False)
    monkeypatch.setattr(
        playback_service,
        "advance_queue",
        lambda **_kw: setattr(
            state,
            "NOW_PLAYING",
            {"url": "https://youtube.com/watch?v=q1", "stream": "http://127.0.0.1:8787/postlive/tok_queued.mkv"},
        )
        or {},
    )
    assert playback_service.natural_end() == "advanced"
    assert closed_tokens == [("tok_new", "playback ended")]

    # 3. complete_peer_handoff closes the handed-off relay session.
    closed_tokens.clear()
    intent = player.current_playback_intent()
    monkeypatch.setattr(player, "stop_mpv", lambda **_kw: None)
    assert playback_service.complete_peer_handoff(
        {
            "playback_intent": intent,
            "item": {"stream": "http://127.0.0.1:8787/postlive/tok_handoff.mkv"},
        },
        idle_surface_enabled=False,
    )
    assert closed_tokens == [("tok_handoff", "peer handoff")]


def test_post_live_upgrade_step_aborts_if_stopped_before_mpv_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from relaytv_app import state

    token = "tokrace"
    expected_url = postlive_relay.relay_url(token)
    spool = str(tmp_path / f"{token}.mkv")
    (tmp_path / f"{token}.mkv").write_bytes(b"mkv")
    load_calls: list[str] = []

    monkeypatch.setattr(postlive_relay, "spool_ready_path", lambda _t: spool)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, **_k: load_calls.append(stream_url) or True,
    )

    # First mpv_get("path") outside MPV_LOCK sees expected_url; by the time
    # MPV_LOCK is acquired, Stop has cleared path to "" and marked closed=True.
    path_reads = [expected_url, ""]
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda key: path_reads.pop(0) if key == "path" else 55.0,
    )
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"stream": expected_url, "closed": True},
        raising=False,
    )

    assert player._post_live_upgrade_step(token, expected_url, 0) == ("stop", 0)
    assert load_calls == []
