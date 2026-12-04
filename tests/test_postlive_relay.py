# SPDX-License-Identifier: GPL-3.0-only
"""YouTube post-live detection, local spool relay pipeline, mid-playback spool upgrade, and reaper."""

import os
import subprocess
import pytest
from relaytv_app import player
from relaytv_app import postlive_relay
from relaytv_app import resolver
from smoke_support import _patch_resolver_ytdlp_env
from smoke_support import _patch_relay_popen

pytestmark = pytest.mark.native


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
            "--no-progress",
            "-o",
            "-",
            "--",
            url,
        ]
        assert audio_proc.cmd[len(base) :] == [
            "-f",
            "bestaudio/best",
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

    stream = postlive_relay.iter_stream(session.token)
    assert stream is not None
    # Single-use token: a second attach cannot be served.
    assert postlive_relay.iter_stream(session.token) is None

    assert b"".join(stream) == b"mkv-bytes"
    # Reader EOF closes the session; the downloaders die with it (ffmpeg
    # already exited on its own).
    assert session.closed
    assert session.close_reason == "reader closed"
    assert all(proc.terminated for proc in procs[:-1])
    # The finalized spool outlives the session for the seek upgrade.
    assert postlive_relay.spool_ready_path(session.token) == session.spool_path
    assert os.path.exists(session.spool_path)
    assert postlive_relay.iter_stream("unknown-token") is None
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
    assert "_resolved_stream" not in now
