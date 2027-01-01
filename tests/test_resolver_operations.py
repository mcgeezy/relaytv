# SPDX-License-Identifier: GPL-3.0-only
"""Tests for resolver strategy finality, budgets, cancellation, coalescing, and metadata bounds."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from fastapi import HTTPException

from relaytv_app import resolver, state, url_boundary, ytdlp_format_policy


def _clear_resolver_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "YTDLP_ARGS",
        "YTDLP_FORMAT",
        "YTDLP_FORMAT_YOUTUBE",
        "RELAYTV_YTDLP_JS_RUNTIME",
        "YTDLP_JS_RUNTIME",
        "RELAYTV_YTDLP_USE_NODE",
        "RELAYTV_YTDLP_COOKIES",
        "YTDLP_COOKIES",
        "RELAYTV_YTDLP_COOKIES_FROM_BROWSER",
        "YTDLP_COOKIES_FROM_BROWSER",
        "RELAYTV_YOUTUBE_PROGRESSIVE_FIRST",
        "RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT",
        "YTDLP_INFO_TTL_SEC",
        "YTDLP_INFO_CACHE_MAX",
    ):
        monkeypatch.delenv(key, raising=False)


def _setup_youtube_cookie_strategies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[tuple[list[str], list[str]]]:
    _clear_resolver_env(monkeypatch)
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setenv("YTDLP_COOKIES", str(cookies))
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"decode_profile": "default", "display_cap_height": 1080, "av1_allowed": False},
    )
    monkeypatch.setattr(
        resolver.shutil, "which", lambda name: "/usr/local/bin/deno" if name == "deno" else None
    )
    base = resolver.build_ytdlp_base_args()
    strategies = resolver._build_youtube_strategies(base, ["best"])
    assert len(strategies) >= 5, f"expected >=5 cookie+public strategies, got {len(strategies)}"
    return strategies


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return content
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {path}")


# ---------------------------------------------------------------------------
# 1. Terminal YouTube error short-circuit & authoritative cookie-error retention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cookie_stderr", "expected_exc"),
    [
        (
            "ERROR: [youtube] term0000001: Private video. Sign in if you've been granted access",
            resolver.YouTubeUnavailableError,
        ),
        (
            "ERROR: [youtube] term0000002: Premieres in 14 hours",
            resolver.YouTubeUpcomingError,
        ),
        (
            "ERROR: [youtube] term0000003: This live stream recording is not available.",
            resolver.YouTubePostLiveProcessingError,
        ),
    ],
)
def test_terminal_youtube_error_short_circuits_all_strategies_and_keeps_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookie_stderr: str,
    expected_exc: type[HTTPException],
) -> None:
    """Terminal YouTube errors must abort after 1 call instead of falling into public botcheck."""
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, check=False, timeout=None):
        calls.append(list(cmd))
        if "--cookies" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", cookie_stderr)
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "ERROR: [youtube] term: Sign in to confirm you're not a bot",
        )

    monkeypatch.setattr(resolver, "run", fake_run)

    with pytest.raises(expected_exc):
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=term0000001")

    assert len(calls) == 1, f"expected 1 short-circuited attempt, got {len(calls)}"


def test_missing_binary_rc127_short_circuits_all_strategies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, check=False, timeout=None):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 127, "", "No such file or directory: 'yt-dlp'")

    monkeypatch.setattr(resolver, "run", fake_run)

    with pytest.raises(HTTPException) as excinfo:
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=nobin123456")

    assert excinfo.value.status_code == 400
    assert len(calls) == 1


def test_authoritative_cookie_error_preserved_over_public_botcheck(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Non-bot cookie errors must not be overwritten by generic unauthenticated botcheck."""
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, check=False, timeout=None):
        calls.append(list(cmd))
        if "--cookies" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "ERROR: [youtube] autherr1234: Video unavailable in your country",
            )
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "ERROR: [youtube] autherr1234: Sign in to confirm you're not a bot",
        )

    monkeypatch.setattr(resolver, "run", fake_run)

    with pytest.raises(HTTPException) as excinfo:
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=autherr1234")

    assert not isinstance(excinfo.value, resolver.YouTubeBotCheckError)
    assert "Video unavailable in your country" in str(excinfo.value.detail)
    assert len(calls) >= 3  # both cookie and public strategies were attempted


def test_public_fallback_still_wins_when_cookie_strategy_fails_and_public_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)

    def fake_run(cmd, check=False, timeout=None):
        if "--cookies" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "ERROR: [youtube] pubwin12345: HTTP Error 403: Forbidden",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            "https://rr1---sn.googlevideo.com/videoplayback?id=ok\nnot_live\n",
            "",
        )

    monkeypatch.setattr(resolver, "run", fake_run)

    res = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=pubwin12345")
    assert res.stream == "https://rr1---sn.googlevideo.com/videoplayback?id=ok"


# ---------------------------------------------------------------------------
# 2. Total resolve wall-clock budget
# ---------------------------------------------------------------------------


def test_total_resolve_budget_clamps_timeout_and_halts_strategy_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)
    monkeypatch.setattr(resolver, "_YTDLP_TOTAL_RESOLVE_BUDGET_SEC", 5.0)
    monkeypatch.setattr(resolver, "_YTDLP_RESOLVE_TIMEOUT_SEC", 45)

    clock = {"now": 100.0}
    monkeypatch.setattr(resolver.time, "monotonic", lambda: clock["now"])

    seen_timeouts: list[int | None] = []

    def fake_run(cmd, check=False, timeout=None):
        seen_timeouts.append(timeout)
        # First attempt consumes 3s; second consumes 3s (pushing past the 5s budget).
        clock["now"] += 3.0
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "ERROR: [youtube] budg1234567: challenge solving failed",
        )

    monkeypatch.setattr(resolver, "run", fake_run)

    with pytest.raises(HTTPException):
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=budg1234567")

    # 5s budget -> 1st timeout clamped to 5, 2nd timeout clamped to 2, 3rd never runs.
    assert seen_timeouts == [5, 2]


# ---------------------------------------------------------------------------
# 3. Real subprocess.Popen cancellation & stdout cap via resolve_cancel_scope
# ---------------------------------------------------------------------------


def test_real_popen_cancellation_kills_child_and_leaves_runtime_state_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ready_file = tmp_path / "child_ready.pid"
    child_code = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(30)"
    )

    # Seed known runtime state before the cancelled resolve.
    resolver._update_resolver_runtime_state(
        provider="youtube",
        effective_format="best",
        transport="yt-dlp",
        outcome_category="success",
        error="",
        success=True,
    )
    before_state = resolver.get_resolver_runtime_state()

    cancelled = False
    outcome: dict[str, object] = {}

    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: [sys.executable, "-c", child_code])

    def _run_target() -> None:
        t0 = time.monotonic()
        try:
            with resolver.resolve_cancel_scope(lambda: cancelled):
                resolver.resolve_streams_ytdlp("https://example.com/slow-video")
        except BaseException as exc:
            outcome["exc"] = exc
            outcome["elapsed"] = time.monotonic() - t0

    thread = threading.Thread(target=_run_target, daemon=True)
    thread.start()

    child_pid = int(_wait_for_file(ready_file, timeout=5.0))
    assert _pid_is_alive(child_pid)

    t_cancel = time.monotonic()
    cancelled = True
    thread.join(timeout=3.0)
    cancel_latency = time.monotonic() - t_cancel

    assert not thread.is_alive()
    assert isinstance(outcome.get("exc"), resolver.ResolverCancelledError)
    assert cancel_latency < 0.5, f"cancellation took {cancel_latency:.3f}s"
    assert not _pid_is_alive(child_pid), f"child pid {child_pid} survived cancellation"
    assert resolver.get_resolver_runtime_state() == before_state


def test_resolve_cancel_scope_nesting_and_real_popen_stdout_cap() -> None:
    parent_flag = False
    child_flag = False

    with resolver.resolve_cancel_scope(lambda: parent_flag, max_stdout_bytes=1024):
        with resolver.resolve_cancel_scope(lambda: child_flag, max_stdout_bytes=2048):
            assert resolver._current_max_stdout_bytes() == 1024
            cb = resolver._current_should_cancel()
            assert cb is not None and not cb()
            parent_flag = True
            assert cb() is True
            parent_flag = False
            child_flag = True
            assert cb() is True
        assert resolver._current_max_stdout_bytes() == 1024

    assert resolver._current_should_cancel() is None
    assert resolver._current_max_stdout_bytes() is None

    # Real Popen child writing > max_stdout_bytes is terminated with rc 125.
    with resolver.resolve_cancel_scope(max_stdout_bytes=1024):
        proc = resolver.run(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 8192); sys.stdout.flush()"],
            check=False,
            timeout=10,
        )
    assert proc.returncode == 125
    assert proc.stdout == ""
    assert "exceeded 1024 bytes" in proc.stderr


# ---------------------------------------------------------------------------
# 4. Multi-subscriber ref-counted _RESOLVE_INFLIGHT coalescing
# ---------------------------------------------------------------------------


def test_resolve_streams_coalesces_and_survives_single_subscriber_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling Thread A (prefetch) raises promptly while Thread B (play) still gets the result."""
    url = "https://www.youtube.com/watch?v=coalesce001"
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(resolver, "_invidious_enabled", lambda _s=None: False)

    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    expected = resolver.ResolvedStreams(
        stream="https://rr1---sn.googlevideo.com/videoplayback?id=coalesce001",
        transport="yt-dlp",
    )

    def fake_resolve_ytdlp(target_url: str):
        calls.append(target_url)
        started.set()
        assert release.wait(timeout=5.0), "release event never fired"
        return expected

    monkeypatch.setattr(resolver, "resolve_streams_ytdlp", fake_resolve_ytdlp)

    cancel_a = threading.Event()
    cancel_b = threading.Event()
    res_a: dict[str, object] = {}
    res_b: dict[str, object] = {}

    def run_a() -> None:
        try:
            with resolver.resolve_cancel_scope(cancel_a.is_set):
                res_a["val"] = resolver.resolve_streams(url)
        except BaseException as exc:
            res_a["exc"] = exc

    def run_b() -> None:
        try:
            with resolver.resolve_cancel_scope(cancel_b.is_set):
                res_b["val"] = resolver.resolve_streams(url)
        except BaseException as exc:
            res_b["exc"] = exc

    t_a = threading.Thread(target=run_a, daemon=True)
    t_a.start()
    assert started.wait(timeout=5.0)

    t_b = threading.Thread(target=run_b, daemon=True)
    t_b.start()
    # Wait until Thread B is genuinely registered as subscriber #2.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with resolver._RESOLVE_INFLIGHT_LOCK:
            entries = list(resolver._RESOLVE_INFLIGHT.values())
            if entries and len(entries[0].subscribers) == 2:
                break
        time.sleep(0.01)
    else:
        raise AssertionError("Thread B did not join _RESOLVE_INFLIGHT")

    # Cancel Thread A ONLY while the resolve is still blocked on release.
    t_cancel = time.monotonic()
    cancel_a.set()
    t_a.join(timeout=1.0)
    assert not t_a.is_alive(), "Thread A should raise promptly without waiting for Thread B"
    assert (time.monotonic() - t_cancel) < 0.5
    assert isinstance(res_a.get("exc"), resolver.ResolverCancelledError)

    # Release underlying resolve; Thread B receives the single coalesced result.
    release.set()
    t_b.join(timeout=2.0)
    assert not t_b.is_alive()
    assert res_b.get("val") == expected
    assert "exc" not in res_b
    assert len(calls) == 1
    assert resolver._RESOLVE_INFLIGHT == {}


def test_resolve_streams_cancelling_all_subscribers_kills_real_popen_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When all coalesced subscribers cancel, the underlying real Popen child is killed immediately."""
    ready_file = tmp_path / "coalesced_child.pid"
    child_code = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(30)"
    )
    url = "https://example.com/coalesced-kill-test"
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: [sys.executable, "-c", child_code])

    cancel_a = threading.Event()
    cancel_b = threading.Event()
    exc_a: list[BaseException] = []
    exc_b: list[BaseException] = []

    def worker(flag: threading.Event, out: list[BaseException]) -> None:
        try:
            with resolver.resolve_cancel_scope(flag.is_set):
                resolver.resolve_streams(url)
        except BaseException as exc:
            out.append(exc)

    t_a = threading.Thread(target=worker, args=(cancel_a, exc_a), daemon=True)
    t_a.start()
    child_pid = int(_wait_for_file(ready_file, timeout=5.0))
    assert _pid_is_alive(child_pid)

    t_b = threading.Thread(target=worker, args=(cancel_b, exc_b), daemon=True)
    t_b.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with resolver._RESOLVE_INFLIGHT_LOCK:
            entries = list(resolver._RESOLVE_INFLIGHT.values())
            if entries and len(entries[0].subscribers) == 2:
                break
        time.sleep(0.01)
    else:
        raise AssertionError("Thread B did not join _RESOLVE_INFLIGHT")

    t_cancel = time.monotonic()
    cancel_a.set()
    cancel_b.set()
    t_a.join(timeout=2.0)
    t_b.join(timeout=2.0)
    elapsed = time.monotonic() - t_cancel

    assert not t_a.is_alive() and not t_b.is_alive()
    assert elapsed < 0.8, f"cancelling all subscribers took {elapsed:.3f}s"
    assert len(exc_a) == 1 and isinstance(exc_a[0], resolver.ResolverCancelledError)
    assert len(exc_b) == 1 and isinstance(exc_b[0], resolver.ResolverCancelledError)
    assert not _pid_is_alive(child_pid), f"child pid {child_pid} survived full cancellation"
    assert resolver._RESOLVE_INFLIGHT == {}


# ---------------------------------------------------------------------------
# 5. Bounded ytdlp_info(), enrichment backfill, UTF-8 quoting, HTTP caps & hygiene
# ---------------------------------------------------------------------------


def test_ytdlp_info_projects_fields_normalizes_youtube_keys_and_caps_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver.reset_ytdlp_info_cache_for_tests()
    _clear_resolver_env(monkeypatch)
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: ["yt-dlp"])

    calls: list[list[str]] = []
    bloated_payload = {
        "id": "abc12345678",
        "title": "Compact Title",
        "thumbnail": "https://i.ytimg.com/vi/abc12345678/hqdefault.jpg",
        "channel": "Demo Channel",
        "duration": 312,
        "live_status": "NA",
        "formats": [{"format_id": "22", "url": "https://huge.example/1"} for _ in range(50)],
        "requested_formats": [{"format_id": "22"}],
        "automatic_captions": {"en": [{"url": "https://subs.example/en.vtt"}]},
        "subtitles": {"en": [{"url": "https://subs.example/en.vtt"}]},
        "thumbnails": [{"url": "https://t.example/1.jpg"}],
        "heatmap": [{"start_time": 0, "end_time": 1, "value": 0.5}],
        "fragments": [{"path": "seg1.ts"}],
    }

    def fake_run(cmd, check=False, timeout=None):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, json.dumps(bloated_payload), "")

    monkeypatch.setattr(resolver, "run", fake_run)

    first = resolver.ytdlp_info("https://youtu.be/abc12345678?si=1")
    second = resolver.ytdlp_info("https://www.youtube.com/watch?v=abc12345678")

    assert len(calls) == 1, "youtu.be and youtube.com/watch must share one normalized cache key"
    assert first == second
    assert first is not None
    assert first["title"] == "Compact Title"
    assert first["duration"] == 312
    assert first["live_status"] == ""
    for dropped in (
        "formats",
        "requested_formats",
        "automatic_captions",
        "subtitles",
        "thumbnails",
        "heatmap",
        "fragments",
    ):
        assert dropped not in first

    # Invalid env values fall back safely via config.env_int.
    monkeypatch.setenv("YTDLP_INFO_TTL_SEC", "not-a-number")
    monkeypatch.setenv("YTDLP_INFO_CACHE_MAX", "bogus")
    assert resolver._ytdlp_info_ttl_sec() == resolver._YTDLP_INFO_TTL_SEC
    assert resolver._ytdlp_info_cache_max() == resolver._YTDLP_INFO_CACHE_MAX

    # Oversized stdout from real Popen is rejected and never cached.
    resolver.reset_ytdlp_info_cache_for_tests()
    monkeypatch.undo()
    monkeypatch.setattr(resolver, "_MAX_INFO_JSON_BYTES", 512)
    monkeypatch.setattr(
        resolver,
        "build_ytdlp_base_args",
        lambda: [
            sys.executable,
            "-c",
            "import json, sys; sys.stdout.write(json.dumps({'title': 'x' * 4096}))",
        ],
    )
    assert resolver.ytdlp_info("https://example.com/oversized-info") is None
    assert "https://example.com/oversized-info" not in resolver._YTDLP_INFO_CACHE


def test_enrich_item_metadata_backfills_youtube_title_and_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://www.youtube.com/watch?v=enrich12345"
    monkeypatch.setattr(resolver, "attach_local_thumbnail", lambda _item: None)
    monkeypatch.setattr(
        resolver,
        "ytdlp_info",
        lambda _u: {
            "title": "Real Backfilled Title",
            "channel": "Backfill Channel",
            "thumbnail": "https://i.ytimg.com/vi/enrich12345/hqdefault.jpg",
            "duration": 425.7,
            "is_live": False,
            "live_status": "not_live",
        },
    )

    item: dict[str, object] = {
        "url": url,
        "provider": "youtube",
        "title": url,
        "_metadata_lightweight": True,
    }
    assert resolver.enrich_item_metadata(item) is True
    assert item["title"] == "Real Backfilled Title"
    assert item["channel"] == "Backfill Channel"
    assert item["duration_sec"] == 425
    assert "_metadata_lightweight" not in item

    # Live items must NOT get a bogus duration_sec backfilled.
    monkeypatch.setattr(
        resolver,
        "ytdlp_info",
        lambda _u: {"title": "Live Stream", "duration": 999, "is_live": True, "live_status": "is_live"},
    )
    live_item: dict[str, object] = {"url": url, "provider": "youtube", "title": "YouTube"}
    assert resolver.enrich_item_metadata(live_item) is True
    assert live_item["title"] == "Live Stream"
    assert "duration_sec" not in live_item


def test_mpv_ytdl_raw_options_uses_utf8_byte_length() -> None:
    # 20 Unicode characters, 26 UTF-8 bytes (three 3-byte Japanese chars add +6 bytes).
    value = "youtube:lang=ja,日本語"
    assert len(value) == 19
    assert len(value.encode("utf-8")) == 25
    out = resolver._mpv_ytdl_raw_options(["yt-dlp", "--extractor-args", value])
    assert out == f"extractor-args=%25%{value}"


def test_bounded_http_json_reads_enforce_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

    monkeypatch.setattr(resolver, "_MAX_INVIDIOUS_JSON_BYTES", 64)
    monkeypatch.setattr(resolver, "_MAX_OEMBED_JSON_BYTES", 64)
    big_payload = json.dumps({"title": "A" * 200}).encode("utf-8")
    monkeypatch.setattr(
        url_boundary, "safe_urlopen", lambda *_a, **_kw: _FakeResp(big_payload)
    )

    with pytest.raises(HTTPException, match="response too large"):
        resolver.resolve_streams_invidious(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            base="https://invid.example.org",
        )
    assert resolver.title_from_invidious(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        base="https://invid.example.org",
    ) is None
    assert resolver.youtube_oembed_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is None

    # Also support test fakes whose read() takes zero arguments.
    class _ZeroArgResp:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit: int = -1):
            return b'{"title": "OK"}'

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_kw: _ZeroArgResp()
    )
    monkeypatch.setattr(
        url_boundary, "safe_urlopen", lambda *_a, **_kw: _ZeroArgResp()
    )
    assert resolver.youtube_oembed_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == {
        "title": "OK"
    }


def test_malformed_ytdlp_args_and_na_live_status_hygiene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_resolver_env(monkeypatch)
    monkeypatch.setattr(resolver, "_preferred_js_runtime_spec", lambda: "")
    monkeypatch.setattr(resolver, "_runtime_settings", lambda: {})
    monkeypatch.setenv("YTDLP_ARGS", '--extractor-args "unclosed quote')

    args = resolver.build_ytdlp_base_args()
    assert args[0] == "yt-dlp"
    assert "--no-playlist" in args

    monkeypatch.delenv("YTDLP_ARGS", raising=False)
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(
        resolver,
        "run",
        lambda cmd, check=False, timeout=None: subprocess.CompletedProcess(
            cmd,
            0,
            "https://cdn.example/video.mp4\nNA\n",
            "",
        ),
    )
    resolved = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=nalive12345")
    assert resolved.stream == "https://cdn.example/video.mp4"
    assert resolved.live_status == ""


def test_format_shorthand_consolidation_and_invidious_base_hardening() -> None:
    for height in ("360", "480", "720", "1080"):
        expected = (
            f"bestvideo[vcodec!*=av01][height<={height}][fps<=60]+bestaudio"
            f"/best[height<={height}][fps<=60]/best"
        )
        assert ytdlp_format_policy.expand_height_shorthand(height) == expected
        assert state._normalize_ytdlp_format(height) == expected
    assert ytdlp_format_policy.expand_height_shorthand("2160") is None
    assert ytdlp_format_policy.expand_height_shorthand("best") is None

    # Valid public, LAN, and loopback Invidious bases are normalized.
    assert state._normalize_invidious_base("https://invid.example.org/") == "https://invid.example.org"
    assert state._normalize_invidious_base("http://192.168.1.25:3000/sub/") == "http://192.168.1.25:3000/sub"
    assert state._normalize_invidious_base("http://127.0.0.1:3000") == "http://127.0.0.1:3000"

    # Unsafe schemes, credentials, query/fragment, missing hosts, and forbidden IPs are rejected.
    for bad in (
        "",
        "ftp://invid.example.org",
        "https://",
        "https://user:pass@invid.example.org",
        "https://user@invid.example.org",
        "https://invid.example.org?token=1",
        "https://invid.example.org#frag",
        "http://169.254.169.254",
        "http://[fe80::1]:3000",
        "http://0.0.0.0:3000",
        "http://224.0.0.1:3000",
        "http://invid.example.org:99999",
    ):
        assert state._normalize_invidious_base(bad) == "", f"expected rejection for {bad!r}"


def test_invidious_cancellation_leaves_runtime_state_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver._update_resolver_runtime_state(
        provider="youtube",
        effective_format="invidious_auto",
        transport="invidious",
        outcome_category="success",
        error="",
        success=True,
    )
    before = resolver.get_resolver_runtime_state()

    cancelled = False

    class _CancellingResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        def read(self, n=-1):
            nonlocal cancelled
            cancelled = True
            return super().read(n)

    monkeypatch.setattr(
        "relaytv_app.state.get_settings",
        lambda: {
            "youtube_use_invidious": True,
            "youtube_invidious_base": "https://invid.example.org",
        },
    )
    monkeypatch.setattr(
        url_boundary,
        "safe_urlopen",
        lambda *_a, **_kw: _CancellingResp(
            json.dumps(
                {
                    "formatStreams": [
                        {
                            "url": "https://invid.example.org/videoplayback?id=1",
                            "mimeType": "video/mp4",
                            "qualityLabel": "720p",
                        }
                    ]
                }
            ).encode("utf-8")
        ),
    )

    with pytest.raises(resolver.ResolverCancelledError):
        with resolver.resolve_cancel_scope(lambda: cancelled):
            resolver.resolve_streams("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    assert resolver.get_resolver_runtime_state() == before


def test_ytdlp_info_stamps_timestamp_after_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver.reset_ytdlp_info_cache_for_tests()
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: ["yt-dlp"])

    clock = {"now": 1000.0}
    monkeypatch.setattr(resolver.time, "time", lambda: clock["now"])

    def slow_run(cmd, check=False, timeout=None):
        clock["now"] += 15.0
        return subprocess.CompletedProcess(cmd, 0, '{"title": "Slow Metadata"}', "")

    monkeypatch.setattr(resolver, "run", slow_run)

    url = "https://example.com/slow-metadata"
    assert resolver.ytdlp_info(url) == {"title": "Slow Metadata"}
    ts, _data = resolver._YTDLP_INFO_CACHE[url]
    assert ts == 1015.0


def test_resolver_strategy_fingerprint_tracks_cookie_mtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_resolver_env(monkeypatch)
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("v1\n", encoding="utf-8")
    monkeypatch.setenv("YTDLP_COOKIES", str(cookies))

    fp1 = resolver._resolver_strategy_fingerprint({}, provider="youtube")
    st = os.stat(cookies)
    os.utime(cookies, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    fp2 = resolver._resolver_strategy_fingerprint({}, provider="youtube")
    assert fp1 != fp2


@pytest.mark.parametrize(
    ("cookie_rc", "cookie_stderr"),
    [
        (124, "Command timed out after 45s"),
        (1, "ERROR: [youtube] bot12345678: HTTP Error 403: Forbidden"),
        (1, "ERROR: [youtube] bot12345678: n challenge solving failed"),
        (1, "ERROR: [youtube] bot12345678: Requested format is not available"),
        (1, "WARNING: [youtube] The provided YouTube account cookies are no longer valid."),
    ],
)
def test_transient_or_retryable_cookie_failure_does_not_mask_public_botcheck(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookie_rc: int,
    cookie_stderr: str,
) -> None:
    """Transient/challenge/format cookie errors must still surface YouTubeBotCheckError."""
    _setup_youtube_cookie_strategies(monkeypatch, tmp_path)

    def fake_run(cmd, check=False, timeout=None):
        if "--cookies" in cmd:
            return subprocess.CompletedProcess(cmd, cookie_rc, "", cookie_stderr)
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "ERROR: [youtube] bot12345678: Sign in to confirm you're not a bot",
        )

    monkeypatch.setattr(resolver, "run", fake_run)

    with pytest.raises(resolver.YouTubeBotCheckError):
        resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=bot12345678")


def test_uncancelled_subscriber_retries_cleanly_if_inflight_leader_cancels_in_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscriber with should_cancel=False must never receive ResolverCancelledError."""
    _clear_resolver_env(monkeypatch)
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(resolver, "_invidious_enabled", lambda *_a, **_k: False)

    attempt_num = {"n": 0}
    first_entered = threading.Event()
    allow_first_cancel_check = threading.Event()

    def _ytdlp(url: str):
        attempt_num["n"] += 1
        if attempt_num["n"] == 1:
            first_entered.set()
            allow_first_cancel_check.wait(timeout=2.0)
            resolver._check_cancelled()
            time.sleep(0.05)
            resolver._check_cancelled()
        return resolver.ResolvedStreams("https://cdn.example/recovered.mp4", None)

    monkeypatch.setattr(resolver, "resolve_streams_ytdlp", _ytdlp)

    cancel_a = threading.Event()
    out_a: dict[str, object] = {}
    out_b: dict[str, object] = {}

    def _caller_a() -> None:
        try:
            with resolver.resolve_cancel_scope(cancel_a.is_set):
                out_a["res"] = resolver.resolve_streams("https://www.youtube.com/watch?v=race1234567")
        except BaseException as exc:
            out_a["exc"] = exc

    def _caller_b() -> None:
        try:
            with resolver.resolve_cancel_scope(lambda: False):
                out_b["res"] = resolver.resolve_streams("https://www.youtube.com/watch?v=race1234567")
        except BaseException as exc:
            out_b["exc"] = exc

    ta = threading.Thread(target=_caller_a, daemon=True)
    ta.start()
    assert first_entered.wait(timeout=2.0)

    cancel_a.set()
    tb = threading.Thread(target=_caller_b, daemon=True)
    tb.start()
    time.sleep(0.06)
    allow_first_cancel_check.set()

    ta.join(timeout=2.0)
    tb.join(timeout=2.0)
    assert isinstance(out_a.get("exc"), resolver.ResolverCancelledError)
    assert "exc" not in out_b, f"uncancelled caller B got exception: {out_b.get('exc')!r}"
    assert out_b["res"].stream == "https://cdn.example/recovered.mp4"


def test_rumble_challenge_retry_clamps_timeout_to_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_resolver_env(monkeypatch)
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(resolver, "_YTDLP_TOTAL_RESOLVE_BUDGET_SEC", 12.0)
    monkeypatch.setattr(resolver, "_YTDLP_RESOLVE_TIMEOUT_SEC", 45)

    clock = {"now": 50.0}
    monkeypatch.setattr(resolver.time, "monotonic", lambda: clock["now"])
    seen_timeouts: list[int | None] = []

    def fake_run(cmd, check=False, timeout=None):
        seen_timeouts.append(timeout)
        clock["now"] += 9.0
        if "--impersonate" not in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, "", "ERROR: [RumbleEmbed] v1abc: HTTP Error 403: Forbidden"
            )
        return subprocess.CompletedProcess(cmd, 0, "https://cdn.rumble.example/v.mp4\nnot_live\n", "")

    monkeypatch.setattr(resolver, "run", fake_run)
    res = resolver.resolve_streams_ytdlp("https://rumble.com/v1abc-test.html")
    assert res.stream == "https://cdn.rumble.example/v.mp4"
    assert seen_timeouts == [12, 3]


def test_upcoming_warning_line_does_not_false_trigger_terminal_upcoming() -> None:
    stderr = (
        "WARNING: [youtube] Premieres in title metadata note\n"
        "ERROR: [youtube] warn1234567: Requested format is not available\n"
    )
    assert resolver._youtube_error_is_upcoming(stderr) is False
    assert resolver._classify_strategy_failure("youtube", stderr, 1) == "format_retry"
    assert (
        resolver._classify_strategy_failure(
            "vimeo", "ERROR: [vimeo] 123: Private video", 1
        )
        == "generic"
    )


def test_ytdlp_info_superseded_owner_keeps_running_for_uncancelled_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver.reset_ytdlp_info_cache_for_tests()
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: ["yt-dlp"])

    entered = threading.Event()
    release = threading.Event()

    def _slow_info_run(cmd, check=False, timeout=None):
        entered.set()
        while not release.is_set():
            resolver._check_cancelled()
            time.sleep(0.02)
        return subprocess.CompletedProcess(cmd, 0, '{"title": "Shared Info"}', "")

    monkeypatch.setattr(resolver, "run", _slow_info_run)

    cancel_owner = threading.Event()
    owner_out: dict[str, object] = {}
    waiter_out: dict[str, object] = {}
    url = "https://example.com/shared-info-video"

    def _owner() -> None:
        try:
            with resolver.resolve_cancel_scope(cancel_owner.is_set):
                owner_out["res"] = resolver.ytdlp_info(url)
        except BaseException as exc:
            owner_out["exc"] = exc

    def _waiter() -> None:
        waiter_out["res"] = resolver.ytdlp_info(url)

    t_owner = threading.Thread(target=_owner, daemon=True)
    t_owner.start()
    assert entered.wait(timeout=2.0)

    t_waiter = threading.Thread(target=_waiter, daemon=True)
    t_waiter.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with resolver._YTDLP_INFO_LOCK:
            ev = resolver._YTDLP_INFO_INFLIGHT.get(url)
            if ev is not None and int(getattr(ev, "_waiters", 0)) >= 1:
                break
        time.sleep(0.01)

    cancel_owner.set()
    time.sleep(0.06)
    release.set()

    t_owner.join(timeout=2.0)
    t_waiter.join(timeout=2.0)
    assert isinstance(owner_out.get("exc"), resolver.ResolverCancelledError)
    assert waiter_out.get("res") == {"title": "Shared Info"}


def test_youtube_enrichment_registers_artwork_before_publishing_url(monkeypatch):
    old = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
    new = "https://i.ytimg.com/vi/abcdefghijk/maxresdefault.jpg"
    item = {
        "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Night sky",
        "provider": "youtube",
        "thumbnail": old,
        "thumbnail_local": "/thumbs/01234567890123456789.jpg",
        "_metadata_lightweight": True,
    }
    entered, release = threading.Event(), threading.Event()

    def register(candidate):
        assert candidate["thumbnail"] == new
        entered.set()
        assert release.wait(3)
        candidate.pop("thumbnail_local", None)

    monkeypatch.setattr(resolver, "ytdlp_info", lambda url: {"thumbnail": new})
    monkeypatch.setattr(resolver, "attach_local_thumbnail", register)
    thread = threading.Thread(target=resolver.enrich_item_metadata, args=(item,))
    thread.start()
    try:
        assert entered.wait(2)
        assert item["thumbnail"] == old
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert item["thumbnail"] == new and "thumbnail_local" not in item


@pytest.mark.parametrize("enrich", [False, True])
@pytest.mark.parametrize("returncode,stdout", [(1, ""), (0, '{"title":"  ","uploader":"Studio"}')])
def test_missing_title_uses_one_metadata_command(monkeypatch, enrich, returncode, stdout):
    url = "https://example.test/episode?token=secret&part=2"
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    monkeypatch.setattr(url_boundary, "has_forbidden_resolved_address", lambda host: False)
    monkeypatch.setattr(resolver, "_YTDLP_INFO_CACHE", resolver.OrderedDict())
    monkeypatch.setattr(resolver, "build_ytdlp_base_args", lambda: ["yt-dlp"])
    monkeypatch.setattr(resolver, "run", run)
    monkeypatch.setattr(resolver, "attach_local_thumbnail", lambda item: None)
    if enrich:
        item = {"url": url, "title": url, "provider": "other", "_metadata_lightweight": True}
        assert resolver.enrich_item_metadata(item)
    else:
        item = resolver.make_item(url)
    assert len(commands) == 1
    assert "-J" in commands[0] and commands[0][-2:] == ["--", url]
    expected = {"url": url, "provider": "other", "title": "https://example.test/episode?part=2"}
    if not returncode:
        expected.update(channel="Studio", is_live=False)
    assert item == expected


@pytest.mark.parametrize(
    "url,expected_title",
    [
        ("https://www.youtube.com/watch?v=abcdefghijk", "Original"),
        ("https://example.test/episode", "New"),
    ],
)
def test_enrich_preserves_provider_title_policy(monkeypatch, url, expected_title):
    monkeypatch.setattr(url_boundary, "has_forbidden_resolved_address", lambda host: False)
    monkeypatch.setattr(resolver, "attach_local_thumbnail", lambda item: None)
    info = {
        "title": " New ", "uploader_id": " Studio ", "thumbnail": " https://example.test/art ",
        "duration": 41.5, "live_status": "not_live",
    }
    monkeypatch.setattr(resolver, "ytdlp_info", lambda url: info)
    item = {"url": url, "title": "Original"}
    assert resolver.enrich_item_metadata(item)
    assert item == {
        "url": url, "title": expected_title, "channel": "Studio",
        "thumbnail": "https://example.test/art", "duration_sec": 41,
        "live_status": "not_live", "is_live": False,
    }
    assert not resolver.enrich_item_metadata(item)
