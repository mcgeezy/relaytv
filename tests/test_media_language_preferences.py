# SPDX-License-Identifier: GPL-3.0-only
"""Tests for unified audio and subtitle language priority lists across sources."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from relaytv_app import player, routes, state
from relaytv_app.config import normalize_media_lang_list, runtime_config
from relaytv_app.integrations import browse_service, jellyfin_service, plex_auth, plex_service
from relaytv_app.integrations.plex_client import PlexError
from relaytv_app.main import create_app
from relaytv_app.qt_shell_engine import LibMpvEngine
from relaytv_app.routes import settings as settings_routes


# ---------------------------------------------------------------------------
# 1. Canonical Priority-List Normalizer
# ---------------------------------------------------------------------------


def test_normalize_media_lang_list_variants() -> None:
    assert normalize_media_lang_list("") == ""
    assert normalize_media_lang_list(None) == ""
    assert normalize_media_lang_list("   ") == ""
    assert normalize_media_lang_list("JA, en_US ; eng") == "ja,en-us,eng"
    assert normalize_media_lang_list("JA, en_US ; invalid!! ; 123 ; a") == "ja,en-us"
    # Deduplicates preserving first-seen priority order.
    assert normalize_media_lang_list("ja, EN, ja, es-419, en") == "ja,en,es-419"
    # Caps at 8 tags.
    assert (
        normalize_media_lang_list("en,es,de,fr,pt,ja,pl,ar,he,ko")
        == "en,es,de,fr,pt,ja,pl,ar"
    )
    # Off spellings only apply when allow_off=True; never accepted as a language tag.
    for spelling in ("off", "OFF", "none", "disabled", "false", "0"):
        assert normalize_media_lang_list(spelling, allow_off=True) == "off"
        assert normalize_media_lang_list(spelling, allow_off=False) == ""
    assert normalize_media_lang_list(False, allow_off=True) == "off"
    assert normalize_media_lang_list(False, allow_off=False) == ""
    # ISO-639-1 Norwegian ("no") must remain a valid language tag, not "off".
    assert normalize_media_lang_list("no,en", allow_off=True) == "no,en"
    assert normalize_media_lang_list("no", allow_off=True) == "no"
    # Mixed "off" with real language tags strips "off" regardless of token order.
    assert normalize_media_lang_list("off,en", allow_off=True) == "en"
    assert normalize_media_lang_list("en,off", allow_off=True) == "en"
    assert normalize_media_lang_list("off,none", allow_off=True) == "off"


# ---------------------------------------------------------------------------
# 2. Direct-Stream mpv --alang / --slang & Live Settings Application
# ---------------------------------------------------------------------------


def test_build_mpv_args_priority_lists_and_provider_precedence(monkeypatch) -> None:
    monkeypatch.setattr(state, "get_now_playing", lambda: None)
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,en",
            "sub_lang": "en,es",
            "jellyfin_audio_lang": "fr",
            "jellyfin_sub_lang": "de",
        },
    )
    # Direct HTTP stream uses household audio_lang/sub_lang, NOT jellyfin overrides.
    direct_args = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert "--alang=ja,jpn,en,eng" in direct_args
    assert "--slang=en,eng,es,spa" in direct_args
    assert "--sub-auto=fuzzy" in direct_args

    # Explicit "off" emits --sid=no and omits --slang.
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "he,ar", "sub_lang": "off"},
    )
    off_args = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert "--alang=he,heb,iw,ar,ara" in off_args
    assert "--sid=no" in off_args
    assert not any(a.startswith("--slang=") for a in off_args)

    # Empty audio_lang on direct stream stays unset even if jellyfin_audio_lang is set.
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "", "jellyfin_audio_lang": "ja", "sub_lang": ""},
    )
    unset_direct = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert not any(a.startswith("--alang=") for a in unset_direct)
    assert not any(a.startswith("--slang=") for a in unset_direct)

    # Jellyfin/Emby items honor jellyfin overrides first, falling back to household defaults.
    monkeypatch.setattr(state, "get_now_playing", lambda: {"provider": "jellyfin"})
    jf_override = player._build_mpv_args("https://jf.local/Videos/1/stream", None, mode="x11")
    assert "--alang=ja,jpn" in jf_override

    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "pl,pt", "jellyfin_audio_lang": "", "sub_lang": "fr"},
    )
    jf_inherited = player._build_mpv_args("https://jf.local/Videos/1/stream", None, mode="x11")
    assert "--alang=pl,pol,pt,por" in jf_inherited
    assert "--slang=fr,fra,fre" in jf_inherited


def test_live_settings_apply_updates_mpv_and_jellyfin_tracks(monkeypatch) -> None:
    mpv_calls: list[tuple[str, object]] = []
    jf_audio_calls: list[str] = []
    jf_sub_calls: list[tuple[str, bool]] = []
    stored = {
        "audio_lang": "",
        "sub_lang": "",
        "jellyfin_audio_lang": "",
        "jellyfin_sub_lang": "",
    }

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))

    def _fake_update(patch: dict) -> dict:
        stored.update(patch)
        return dict(stored)

    monkeypatch.setattr(routes.state, "update_settings", _fake_update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_set", lambda k, v: mpv_calls.append((k, v)))
    monkeypatch.setattr(
        jellyfin_service,
        "try_set_mpv_audio_track",
        lambda **kwargs: jf_audio_calls.append(str(kwargs.get("language") or "")) or True,
    )
    monkeypatch.setattr(
        jellyfin_service,
        "try_set_mpv_subtitle_track",
        lambda **kwargs: jf_sub_calls.append(
            (str(kwargs.get("language") or ""), bool(kwargs.get("off")))
        )
        or True,
    )

    # 1. Direct stream: live-updates expanded alang/slang and syncs runtime_config.
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "youtube"})
    res = settings_routes.update_settings(
        settings_routes.SettingsReq(audio_lang="JA, en_US ; bad!!", sub_lang="en,es")
    )
    assert res["settings"]["audio_lang"] == "ja,en-us"
    assert res["settings"]["sub_lang"] == "en,es"
    assert runtime_config.snapshot().raw("RELAYTV_AUDIO_LANG") == "ja,en-us"
    assert runtime_config.snapshot().raw("RELAYTV_SUB_LANG") == "en,es"
    assert ("alang", "ja,jpn,en-us,en,eng") in mpv_calls
    assert ("slang", "en,eng,es,spa") in mpv_calls
    assert "audio_lang" in res["live_applied"]
    assert "sub_lang" in res["live_applied"]
    assert jf_audio_calls == []

    # 2. Disabling subtitles on direct stream turns sid off, whereas clearing sub_lang=""
    #    only clears slang without killing active subtitles (sid stays untouched).
    mpv_calls.clear()
    settings_routes.update_settings(settings_routes.SettingsReq(sub_lang="off"))
    assert ("sub-auto", "no") in mpv_calls
    assert ("slang", "") in mpv_calls
    assert ("sid", "no") in mpv_calls

    mpv_calls.clear()
    settings_routes.update_settings(settings_routes.SettingsReq(sub_lang=""))
    assert ("slang", "") in mpv_calls
    assert ("sid", "no") not in mpv_calls
    assert ("sub-auto", "no") not in mpv_calls

    # 3. Active Jellyfin playback without source override or explicit per-play stream index
    #    inherits live household updates.
    mpv_calls.clear()
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "jellyfin"})
    settings_routes.update_settings(
        settings_routes.SettingsReq(audio_lang="es,en", sub_lang="fr,en")
    )
    assert jf_audio_calls == ["es,en"]
    assert jf_sub_calls == [("fr,en", False)]

    # 4. When Jellyfin has an explicit per-play stream index on NOW_PLAYING, patching
    #    household audio_lang / sub_lang does not clobber that active play's track choice.
    jf_audio_calls.clear()
    jf_sub_calls.clear()
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "provider": "jellyfin",
            "jellyfin_audio_stream_index": "2",
            "jellyfin_subtitle_stream_index": "5",
        },
    )
    settings_routes.update_settings(
        settings_routes.SettingsReq(audio_lang="de", sub_lang="es")
    )
    assert jf_audio_calls == []
    assert jf_sub_calls == []

    # 5. When Jellyfin has an explicit source override, updating household audio_lang does not clobber it.
    jf_audio_calls.clear()
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "jellyfin"})
    stored["jellyfin_audio_lang"] = "ja"
    settings_routes.update_settings(settings_routes.SettingsReq(audio_lang="de"))
    assert jf_audio_calls == []


def test_provider_transitions_do_not_leak_previous_now_playing_overrides(monkeypatch) -> None:
    """Cold start and seamless replace must resolve language prefs from incoming provider, not stale NOW_PLAYING."""
    mpv_set_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "en",
            "sub_lang": "en",
            "jellyfin_audio_lang": "ja",
            "jellyfin_sub_lang": "off",
        },
    )
    # Outgoing NOW_PLAYING is still Jellyfin while the next direct stream starts loading.
    monkeypatch.setattr(state, "get_now_playing", lambda: {"provider": "jellyfin"})
    monkeypatch.setattr(player, "mpv_set", lambda k, v: mpv_set_calls.append((k, v)))
    monkeypatch.setattr(player, "_configured_start_volume", lambda: 70)

    # Simulate play_item setting _PENDING_LOAD_PROVIDER for an incoming direct stream ("other").
    monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {})
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", "other")
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", True)
    direct_args = player._build_mpv_args("https://cdn.example.com/video.mkv", None, mode="x11")
    assert "--alang=en,eng" in direct_args
    assert "--slang=en,eng" in direct_args
    assert "--sid=no" not in direct_args

    player._apply_startup_mpv_runtime_settings()
    assert ("alang", "en,eng") in mpv_set_calls
    assert ("slang", "en,eng") in mpv_set_calls
    assert ("sid", "no") not in mpv_set_calls

    # Seamless replace after a forced-off Jellyfin play resets sid="auto" for the new direct stream.
    mpv_set_calls.clear()
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", True)
    player._sync_mpv_language_preferences(provider="other", reset_when_unset=True)
    assert ("sid", "auto") in mpv_set_calls
    assert ("slang", "en,eng") in mpv_set_calls


class _LiveMpv:
    """One long-lived mpv: options set at runtime persist into the next file."""

    def __init__(self, monkeypatch, tmp_path, *, backend: str) -> None:
        self.props: dict[str, object] = {
            "sid": "auto",
            "sub-auto": "exact",
            "slang": "",
            "sub-visibility": True,
            "alang": "",
        }
        self.loads: list[dict[str, object]] = []
        self.sent: list[tuple[str, object]] = []
        self.fail_props: set[str] = set()
        self.settings: dict[str, object] = {}
        qt = backend == "qt"

        # The real Qt engine keeps its own forced-off flag, separate from player's.
        self.engine = LibMpvEngine(debug=False)
        monkeypatch.setattr(self.engine, "_command", self._engine_command)

        ipc = tmp_path / "mpv.sock"
        if not qt:
            ipc.write_text("", encoding="utf-8")
        monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
        monkeypatch.setattr(player, "IPC_PATH", str(ipc))
        monkeypatch.setattr(player, "MPV_PROC", SimpleNamespace(poll=lambda: None))
        monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: qt)
        monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
        monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: qt)
        monkeypatch.setattr(player, "_qt_shell_running", lambda: qt)
        monkeypatch.setattr(
            player,
            "_qt_shell_runtime_snapshot",
            lambda max_age_sec=3.0: (
                {
                    "alive": True,
                    "control_file": str(tmp_path / "control.json"),
                    "mpv_runtime_initialized": True,
                    "mpv_runtime_playback_active": True,
                }
                if qt
                else None
            ),
        )
        monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: True)
        monkeypatch.setattr(player, "_qt_shell_runtime_load_stream", self._qt_load)
        monkeypatch.setattr(player, "mpv_command", self._qt_command if qt else self._command)
        monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False)
        monkeypatch.setattr(player, "_LAST_MPV_SUB_HIDDEN", False)
        monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {})
        monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
        monkeypatch.setattr(player, "is_playing", lambda: True)
        monkeypatch.setattr(state, "get_settings", lambda: dict(self.settings))
        monkeypatch.setattr(
            state,
            "update_settings",
            lambda patch: self.settings.update(patch) or dict(self.settings),
        )

    def _set(self, prop: str, value: object) -> None:
        self.sent.append((prop, value))
        self.props[prop] = value

    def _command(self, cmd: list) -> dict[str, object]:
        if cmd[0] == "set_property":
            if cmd[1] in self.fail_props:
                return {"error": "property unavailable"}
            self._set(cmd[1], cmd[2])
        elif cmd[0] == "loadfile":
            self.loads.append(dict(self.props))
        return {"error": "success"}

    def _engine_command(self, *parts: str) -> None:
        if parts[0] == "set":
            if parts[1] in self.fail_props:
                raise RuntimeError("property unavailable")
            shown = {"yes": True, "no": False} if parts[1] == "sub-visibility" else {}
            self._set(parts[1], shown.get(parts[2], parts[2]))
        elif parts[0] == "loadfile":
            self.loads.append(dict(self.props))

    def _qt_command(self, cmd: list) -> dict[str, object]:
        if cmd[0] == "set_property":
            try:
                self.engine.set_property(cmd[1], cmd[2])
            except RuntimeError as exc:
                return {"error": str(exc)}
        return {"error": "success"}

    def _qt_load(self, stream, audio=None, *, start_pos=None, options=None) -> dict[str, object]:
        self.engine.load_stream(stream, audio, start_pos, options=options)
        return {"error": "success"}

    def load(self, name: str) -> dict[str, object]:
        """Load the next item and return the mpv options it starts with."""
        assert player._load_stream_in_existing_mpv(f"https://cdn.example/{name}.mkv") is True
        return self.loads[-1]

    def save(self, **patch: str) -> dict:
        res = settings_routes.update_settings(settings_routes.SettingsReq(**patch))
        assert set(patch) <= set(res["live_applied"])
        return res

    def save_idle(self, monkeypatch, **patch: str) -> None:
        """Save while stopped: only stored, mpv hears nothing until the next load."""
        before = list(self.sent)
        with monkeypatch.context() as stopped:
            stopped.setattr(player, "is_playing", lambda: False)
            stopped.setattr(state, "NOW_PLAYING", None)
            settings_routes.update_settings(settings_routes.SettingsReq(**patch))
        assert self.sent == before


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("scope", ["sub_lang", "jellyfin_sub_lang"])
@pytest.mark.parametrize("item_while_off", [False, True], ids=["same-item", "item-while-off"])
@pytest.mark.parametrize(
    ("before", "after", "sub_auto", "slang"),
    [
        ("", "", "exact", ""),
        ("en", "", "exact", ""),
        ("", "en", "fuzzy", "en,eng"),
    ],
    ids=["unset-off-auto", "en-off-auto", "unset-off-en"],
)
def test_undoing_always_off_live_restores_subtitles_on_next_item(
    monkeypatch, tmp_path, backend, scope, item_while_off, before, after, sub_auto, slang
) -> None:
    provider = "jellyfin" if scope == "jellyfin_sub_lang" else "other"
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": "", scope: before})
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": provider})
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", provider)
    monkeypatch.setattr(jellyfin_service, "try_set_mpv_subtitle_track", lambda **_k: True)
    assert mpv.load("first")["sid"] == "auto"

    mpv.save(**{scope: "off"})
    assert (mpv.props["sid"], mpv.props["sub-auto"]) == ("no", "no")
    if item_while_off:
        assert mpv.load("second")["sid"] == "no"

    mpv.save(**{scope: after})
    started_with = mpv.load("next")
    assert started_with["sid"] == "auto"
    assert started_with["sub-auto"] == sub_auto
    assert started_with["slang"] == slang
    assert started_with["sub-visibility"] is True


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize(
    ("after", "expected_sub_auto"),
    [("", "exact"), ("en", "fuzzy")],
    ids=["auto", "en"],
)
def test_live_off_survives_a_failed_undo_until_the_next_item(
    monkeypatch, tmp_path, backend, after, expected_sub_auto
) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": ""})
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "other"})
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", "other")
    mpv.save(sub_lang="off")

    # sub-auto succeeds before sid=auto fails; the next item must still retry sid=auto.
    mpv.fail_props = {"sid"}
    res = settings_routes.update_settings(settings_routes.SettingsReq(sub_lang=after))
    assert "sub_lang" in res["live_apply_failed"]
    assert mpv.props["sub-auto"] == expected_sub_auto
    assert mpv.props["sid"] == "no"

    mpv.fail_props = set()
    started_with = mpv.load("next")
    assert started_with["sid"] == "auto"
    assert started_with["sub-visibility"] is True


@pytest.mark.parametrize("recorded", [True, False])
def test_undoing_off_saved_by_the_jellyfin_track_picker_restores_subtitles(
    monkeypatch, tmp_path, recorded
) -> None:
    """The stored "off" alone is enough to restore, even if player's flag was lost."""
    mpv = _LiveMpv(monkeypatch, tmp_path, backend="classic")
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": "off"})
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"provider": "jellyfin", "jellyfin_subtitle_stream_index": "-1"},
    )
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", "jellyfin")
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    assert mpv.props["sub-visibility"] is False
    assert player._LAST_MPV_SUB_FORCED_OFF is True
    if not recorded:
        monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False)
        monkeypatch.setattr(player, "_LAST_MPV_SUB_HIDDEN", False)

    mpv.save(jellyfin_sub_lang="")
    started_with = mpv.load("next")
    assert started_with["sid"] == "auto"
    assert started_with["sub-visibility"] is True


def test_undoing_always_off_puts_an_explicit_jellyfin_subtitle_back(monkeypatch, tmp_path) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend="classic")
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": ""})
    picks: list[dict[str, object]] = []
    monkeypatch.setattr(
        jellyfin_service, "try_set_mpv_subtitle_track", lambda **k: picks.append(k) or True
    )
    now = {"provider": "jellyfin", "jellyfin_subtitle_stream_index": "5"}
    monkeypatch.setattr(state, "NOW_PLAYING", now)
    mpv.save(sub_lang="off")
    assert picks == []
    mpv.save(sub_lang="en")
    assert picks == [{"preferred_stream_index": 5}]

    # Converted streams are renumbered, so the source index means nothing to mpv.
    picks.clear()
    now["jellyfin_stream_mode"] = "transcode"
    mpv.save(sub_lang="off")
    mpv.save(sub_lang="en")
    assert picks == []


@pytest.mark.parametrize(
    ("scope", "next_sub", "next_jf_sub"),
    [
        ("sub_lang", "en", ""),
        ("sub_lang", "", ""),
        ("jellyfin_sub_lang", "", ""),
    ],
    ids=["household-off-to-en", "household-off-to-auto", "jf-override-off-to-auto"],
)
def test_full_settings_save_restores_explicit_jellyfin_subtitle_track_once(
    monkeypatch, tmp_path, scope, next_sub, next_jf_sub
) -> None:
    """A full-form save includes both subtitle fields and must restore the explicit track once."""
    mpv = _LiveMpv(monkeypatch, tmp_path, backend="classic")
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": ""})
    picks: list[dict[str, object]] = []
    monkeypatch.setattr(
        jellyfin_service, "try_set_mpv_subtitle_track", lambda **k: picks.append(k) or True
    )
    now = {"provider": "jellyfin", "jellyfin_subtitle_stream_index": "5"}
    monkeypatch.setattr(state, "NOW_PLAYING", now)

    mpv.save(**{scope: "off"})
    expected_off_picks = [] if scope == "sub_lang" else [{"language": "", "off": True}]
    assert picks == expected_off_picks
    picks.clear()

    mpv.save(sub_lang=next_sub, jellyfin_sub_lang=next_jf_sub)
    assert picks == [{"preferred_stream_index": 5}]
    assert (mpv.props["sid"], mpv.props["sub-visibility"]) == ("auto", True)


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("household", ["", "en"], ids=["auto", "en"])
def test_unrelated_full_settings_save_preserves_per_item_jellyfin_subtitles_off(
    monkeypatch, tmp_path, backend, household
) -> None:
    """Saving an unrelated setting with unchanged language fields must keep per-item subtitles off."""
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": household, "jellyfin_sub_lang": ""})
    monkeypatch.setattr(
        settings_routes.jellyfin_receiver, "set_device_identity", lambda _name: None
    )
    monkeypatch.setattr(
        settings_routes.discovery_mdns, "refresh_advertise_async", lambda: None
    )
    _play(monkeypatch, mpv, "jellyfin", "movie")
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    state.NOW_PLAYING["jellyfin_subtitle_stream_index"] = "-1"
    assert (mpv.props["sid"], mpv.props["sub-visibility"]) == ("no", False)

    mpv.sent.clear()
    res = settings_routes.update_settings(
        settings_routes.SettingsReq(
            device_name="Den",
            sub_lang=household,
            jellyfin_sub_lang="",
        )
    )
    assert res["live_apply_failed"] == []
    assert (mpv.props["sid"], mpv.props["sub-visibility"]) == ("no", False)
    assert mpv.sent == []

    started_with = _play(monkeypatch, mpv, "youtube", "clip")
    assert started_with["sid"] == "auto"
    assert started_with["sub-visibility"] is True


def _play(monkeypatch, mpv: _LiveMpv, provider: str, name: str, **now) -> dict[str, object]:
    """Load an item the way play_item does: pending provider first, then NOW_PLAYING."""
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", provider)
    started_with = mpv.load(name)
    monkeypatch.setattr(player, "_PENDING_LOAD_PROVIDER", None)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"provider": provider, "stream": f"https://cdn.example/{name}.mkv", **now},
    )
    return started_with


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("scope", ["sub_lang", "jellyfin_sub_lang"])
@pytest.mark.parametrize("next_provider", ["jellyfin", "other"])
@pytest.mark.parametrize(
    ("after", "sub_auto", "slang"), [("", "exact", ""), ("en", "fuzzy", "en,eng")]
)
def test_undoing_off_while_idle_unhides_subtitles_on_next_item(
    monkeypatch, tmp_path, backend, scope, next_provider, after, sub_auto, slang
) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": ""})
    _play(monkeypatch, mpv, "jellyfin", "first")
    mpv.save(**{scope: "off"})
    assert (mpv.props["sid"], mpv.props["sub-visibility"]) == ("no", False)

    mpv.save_idle(monkeypatch, **{scope: after})
    assert mpv.props["sub-visibility"] is False

    started_with = _play(monkeypatch, mpv, next_provider, "next")
    assert started_with["sid"] == "auto"
    assert started_with["sub-visibility"] is True
    if scope == "sub_lang" or next_provider == "jellyfin":
        assert (started_with["sub-auto"], started_with["slang"]) == (sub_auto, slang)

    # Recovery is one-shot: ordinary loads leave visibility alone.
    mpv.sent.clear()
    _play(monkeypatch, mpv, next_provider, "later")
    assert [prop for prop, _ in mpv.sent if prop != "pause"] == []


def test_startup_sync_unhides_subtitles_unless_they_are_still_off(monkeypatch, tmp_path) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend="classic")
    mpv.settings.update({"sub_lang": "off"})
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    player._sync_mpv_language_preferences(provider="other", reset_when_unset=True)
    assert mpv.props["sub-visibility"] is False

    mpv.settings["sub_lang"] = ""
    player._sync_mpv_language_preferences(provider="other", reset_when_unset=True)
    assert mpv.props["sid"] == "auto"
    assert mpv.props["sub-visibility"] is True


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize(
    ("household", "sub_auto", "slang"), [("", "exact", ""), ("en", "fuzzy", "en,eng")]
)
def test_subtitles_off_for_one_jellyfin_item_do_not_carry_to_the_next(
    monkeypatch, tmp_path, backend, household, sub_auto, slang
) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": household, "jellyfin_sub_lang": ""})
    _play(monkeypatch, mpv, "jellyfin", "movie")
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    assert (mpv.props["sid"], mpv.props["sub-visibility"]) == ("no", False)

    started_with = _play(monkeypatch, mpv, "youtube", "clip")
    assert started_with["sid"] == "auto"
    assert started_with["sub-visibility"] is True
    assert (started_with["sub-auto"], started_with["slang"]) == (sub_auto, slang)


def test_rejected_jellyfin_subtitle_off_is_not_recorded(monkeypatch, tmp_path) -> None:
    mpv = _LiveMpv(monkeypatch, tmp_path, backend="classic")
    mpv.fail_props = {"sid"}
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is False
    assert player._LAST_MPV_SUB_FORCED_OFF is False
    assert mpv.props["sub-visibility"] is True


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("picker_saved_off", [False, True])
def test_resuming_a_jellyfin_item_keeps_its_subtitles_off(
    monkeypatch, tmp_path, backend, picker_saved_off
) -> None:
    """Resume reloads the same item with no pending provider and an opaque URL."""
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"sub_lang": "", "jellyfin_sub_lang": "", "audio_lang": ""})
    _play(monkeypatch, mpv, "jellyfin", "movie", jellyfin_subtitle_stream_index="-1")
    assert jellyfin_service.try_set_mpv_subtitle_track(off=True) is True
    if picker_saved_off:
        mpv.settings["jellyfin_sub_lang"] = "off"
    # An unrelated audio change must not drag the subtitle reset along with it.
    mpv.settings["audio_lang"] = "ja"

    resumed = mpv.load("movie")
    assert (resumed["sid"], resumed["sub-visibility"]) == ("no", False)
    assert resumed["alang"] == "ja,jpn"

    assert _play(monkeypatch, mpv, "youtube", "clip")["sid"] == "auto"
    assert mpv.props["sub-visibility"] is True


_AUDIO_FORMATTED = {"": "", "en": "en,eng", "ja": "ja,jpn"}


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("scope", ["audio_lang", "jellyfin_audio_lang"])
@pytest.mark.parametrize("last_change_live", [True, False], ids=["live", "idle"])
@pytest.mark.parametrize(
    ("before", "after"),
    [("", ""), ("en", ""), ("", "en"), ("en", "en")],
    ids=["unset-ja-auto", "en-ja-auto", "unset-ja-en", "en-ja-en"],
)
def test_live_audio_changes_reach_the_next_item(
    monkeypatch, tmp_path, backend, scope, last_change_live, before, after
) -> None:
    provider = "jellyfin" if scope == "jellyfin_audio_lang" else "other"
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"audio_lang": "", "jellyfin_audio_lang": "", scope: before})
    monkeypatch.setattr(jellyfin_service, "try_set_mpv_audio_track", lambda **_k: True)
    assert _play(monkeypatch, mpv, provider, "first")["alang"] == _AUDIO_FORMATTED[before]

    mpv.save(**{scope: "ja"})
    assert mpv.props["alang"] == "ja,jpn"
    # mpv already has it, so an unchanged next item must not resend anything.
    mpv.sent.clear()
    assert _play(monkeypatch, mpv, provider, "second")["alang"] == "ja,jpn"
    assert [prop for prop, _ in mpv.sent if prop != "pause"] == []

    if last_change_live:
        mpv.save(**{scope: after})
        assert mpv.props["alang"] == _AUDIO_FORMATTED[after]
    else:
        mpv.save_idle(monkeypatch, **{scope: after})
    assert _play(monkeypatch, mpv, provider, "third")["alang"] == _AUDIO_FORMATTED[after]


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("scope", ["audio_lang", "jellyfin_audio_lang"])
@pytest.mark.parametrize("before", ["", "en"])
def test_undoing_a_live_audio_change_while_idle_is_not_skipped(
    monkeypatch, tmp_path, backend, scope, before
) -> None:
    """Back at the value the item was loaded with, but mpv moved on in between."""
    provider = "jellyfin" if scope == "jellyfin_audio_lang" else "other"
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"audio_lang": "", "jellyfin_audio_lang": "", scope: before})
    monkeypatch.setattr(jellyfin_service, "try_set_mpv_audio_track", lambda **_k: True)
    _play(monkeypatch, mpv, provider, "first")
    mpv.save(**{scope: "ja"})
    mpv.save_idle(monkeypatch, **{scope: before})
    assert _play(monkeypatch, mpv, provider, "next")["alang"] == _AUDIO_FORMATTED[before]


@pytest.mark.parametrize("backend", ["classic", "qt"])
@pytest.mark.parametrize("scope", ["audio_lang", "jellyfin_audio_lang"])
@pytest.mark.parametrize("final", ["", "en"])
def test_failed_live_audio_change_is_retried_on_next_item(
    monkeypatch, tmp_path, backend, scope, final
) -> None:
    provider = "jellyfin" if scope == "jellyfin_audio_lang" else "other"
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update({"audio_lang": "", "jellyfin_audio_lang": "", scope: final})
    monkeypatch.setattr(jellyfin_service, "try_set_mpv_audio_track", lambda **_k: True)
    _play(monkeypatch, mpv, provider, "first")
    mpv.save(**{scope: "ja"})

    mpv.fail_props = {"alang"}
    res = settings_routes.update_settings(settings_routes.SettingsReq(**{scope: final}))
    assert scope in res["live_apply_failed"]
    assert mpv.props["alang"] == "ja,jpn"

    mpv.fail_props = set()
    assert _play(monkeypatch, mpv, provider, "next")["alang"] == _AUDIO_FORMATTED[final]


# ---------------------------------------------------------------------------
# 2b. "no" Is Norwegian, Not "off"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sub_lang", "expected"),
    [("no", ["--sub-lang=no,nor,nb,nob,nn,nno"]), ("off", []), ("en", ["--sub-lang=en,eng"])],
)
def test_qt_shell_launch_treats_no_as_norwegian(monkeypatch, sub_lang, expected) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr(state, "get_settings", lambda: {"sub_lang": sub_lang})
    monkeypatch.setattr(state, "get_now_playing", lambda: None)
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: None)
    monkeypatch.setattr(player, "_effective_audio_device", lambda _s=None: "")
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    monkeypatch.setattr(
        player.subprocess,
        "Popen",
        lambda args, **_kw: spawned.append(list(args)) or SimpleNamespace(poll=lambda: None),
    )
    player._start_qt_shell("https://example.com/movie.mkv")
    assert len(spawned) == 1
    assert [arg for arg in spawned[0] if arg.startswith("--sub-lang")] == expected


@pytest.mark.parametrize(
    ("stored", "env", "warned"),
    [
        ({"sub_lang": "no"}, {}, ["sub_lang"]),
        ({"jellyfin_sub_lang": " NO "}, {}, ["jellyfin_sub_lang"]),
        ({}, {"RELAYTV_SUB_LANG": "no"}, ["sub_lang"]),
        ({}, {"RELAYTV_JELLYFIN_SUB_LANG": "no"}, ["jellyfin_sub_lang"]),
        # A stored preference replaces the environment default.
        ({"sub_lang": "en"}, {"RELAYTV_SUB_LANG": "no"}, []),
        ({"sub_lang": "off", "jellyfin_sub_lang": "nor"}, {}, []),
        ({"sub_lang": "no,en"}, {}, []),
        ({}, {}, []),
    ],
)
def test_startup_warns_when_subtitle_preference_is_exactly_no(
    monkeypatch, tmp_path, caplog, stored, env, warned
) -> None:
    for name in ("RELAYTV_SUB_LANG", "RELAYTV_JELLYFIN_SUB_LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(settings_file))
    monkeypatch.setattr(state, "SETTINGS", {})
    # Real settings load, without touching the host's /data queue and uploads.
    monkeypatch.setattr("relaytv_app.main.load_state_from_disk", state.load_settings)
    monkeypatch.setattr("relaytv_app.upload_store.cleanup_uploads", lambda settings: None)

    with caplog.at_level(logging.WARNING), TestClient(create_app(testing=True)):
        pass
    messages = [
        rec.getMessage()
        for rec in caplog.records
        if "subtitle_language_no_means_norwegian" in rec.getMessage()
    ]
    assert len(messages) == len(warned)
    for key, message in zip(warned, messages, strict=True):
        assert f"setting={key} " in message
        assert "use 'off' to disable subtitles" in message


# ---------------------------------------------------------------------------
# 3. Jellyfin/Emby & Unified Browse Priority-List Inheritance
# ---------------------------------------------------------------------------


def test_jellyfin_priority_fallback_and_source_override(monkeypatch) -> None:
    detail = {
        "audio_streams": [
            {"index": 1, "language": "eng"},
            {"index": 2, "language": "spa"},
        ],
        "subtitle_streams": [
            {"index": 5, "language": "eng"},
            {"index": 6, "language": "spa"},
        ],
    }
    monkeypatch.setattr(
        jellyfin_service, "_get_item_detail_for_source", lambda *args, **kwargs: detail
    )

    # Household audio_lang="ja,es,en" skips missing ja and picks spa (index 2) over eng (index 1).
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "fr,es,en",
            "jellyfin_audio_lang": "",
            "jellyfin_sub_lang": "",
        },
    )
    audio_idx, sub_idx = jellyfin_service.preferred_stream_indices("item-42")
    assert audio_idx == "2"
    assert sub_idx == "6"

    # Explicit jellyfin_audio_lang="en" overrides household audio_lang="ja,es,en".
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "off",
            "jellyfin_audio_lang": "en",
            "jellyfin_sub_lang": "",
        },
    )
    audio_idx2, sub_idx2 = jellyfin_service.preferred_stream_indices("item-42")
    assert audio_idx2 == "1"
    assert sub_idx2 == "-1"


def test_jellyfin_try_set_mpv_track_respects_priority_order(monkeypatch) -> None:
    tracks = [
        {"id": 1, "type": "audio", "lang": "eng", "selected": True},
        {"id": 2, "type": "audio", "lang": "spa", "selected": False},
        {"id": 3, "type": "sub", "lang": "eng", "selected": False},
        {"id": 4, "type": "sub", "lang": "heb", "selected": False},
    ]
    selected: dict[str, object] = {}

    def _mpv_set(prop: str, val: object) -> None:
        selected[prop] = val
        if prop == "aid":
            for tr in tracks:
                if tr["type"] == "audio":
                    tr["selected"] = tr["id"] == val
        elif prop == "sid":
            for tr in tracks:
                if tr["type"] == "sub":
                    tr["selected"] = tr["id"] == val

    monkeypatch.setattr(player, "mpv_get", lambda prop: list(tracks) if prop == "track-list" else None)
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, *, fresh: {"track-list": tracks})
    monkeypatch.setattr(player, "mpv_set", _mpv_set)

    assert jellyfin_service.try_set_mpv_audio_track(language="ja,es,en") is True
    assert selected["aid"] == 2

    assert jellyfin_service.try_set_mpv_subtitle_track(language="ar,he,en") is True
    assert selected["sid"] == 4


def _install_mpv_tracks(monkeypatch, tracks: list[dict], *, ignore_set: bool = False) -> None:
    kinds = {"aid": "audio", "sid": "sub"}

    def _mpv_set(prop: str, val: object) -> None:
        if prop not in kinds or ignore_set:
            return
        for row in tracks:
            if row["type"] == kinds[prop]:
                row["selected"] = row["id"] == val

    monkeypatch.setattr(
        player, "mpv_get", lambda prop: [dict(r) for r in tracks] if prop == "track-list" else None
    )
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, *, fresh: {"track-list": tracks})
    monkeypatch.setattr(player, "mpv_set", _mpv_set)


@pytest.mark.parametrize("picked_lang", ["", "und"])
@pytest.mark.parametrize("identity", ["ff-index", "src-id"])
@pytest.mark.parametrize("kind", ["audio", "sub"])
def test_picked_jellyfin_stream_beats_a_language_match_on_another_track(
    monkeypatch, kind, identity, picked_lang
) -> None:
    offset = 1 if identity == "src-id" else 0
    tracks = [
        {
            "id": 1,
            "type": kind,
            "lang": "eng",
            "title": "English",
            identity: 1 + offset,
            "selected": True,
        },
        {"id": 2, "type": kind, "lang": picked_lang, identity: 2 + offset, "selected": False},
    ]
    _install_mpv_tracks(monkeypatch, tracks)
    pick = (
        jellyfin_service.try_set_mpv_audio_track
        if kind == "audio"
        else jellyfin_service.try_set_mpv_subtitle_track
    )
    # Jellyfin labels stream 2 "eng"; mpv has no usable tag for it.
    assert pick(language="eng", display="English", preferred_stream_index=2) is True
    assert [row["id"] for row in tracks if row["selected"]] == [2]


@pytest.mark.parametrize("kind", ["audio", "sub"])
def test_picked_jellyfin_stream_is_not_confirmed_by_language_alone(monkeypatch, kind) -> None:
    pick = (
        jellyfin_service.try_set_mpv_audio_track
        if kind == "audio"
        else jellyfin_service.try_set_mpv_subtitle_track
    )
    tracks = [
        {"id": 1, "type": kind, "lang": "eng", "ff-index": 1, "selected": True},
        {"id": 2, "type": kind, "lang": "", "ff-index": 2, "selected": False},
    ]
    # mpv keeps playing the other English track: the pick did not take effect.
    _install_mpv_tracks(monkeypatch, tracks, ignore_set=True)
    assert pick(language="eng", preferred_stream_index=2) is False

    # The stream is not in mpv at all: language is only a best-effort fallback.
    _install_mpv_tracks(monkeypatch, tracks)
    assert pick(language="eng", preferred_stream_index=7) is False
    assert [row["id"] for row in tracks if row["selected"]] == [1]

    # Without a requested stream, a language match is still a success.
    assert pick(language="eng") is True


def test_mpv_src_id_does_not_override_a_reported_ff_index(monkeypatch) -> None:
    tracks = [
        {"id": 1, "type": "audio", "lang": "eng", "ff-index": 1, "src-id": 3, "selected": True},
        {"id": 2, "type": "audio", "lang": "und", "ff-index": 2, "src-id": 2, "selected": False},
    ]
    _install_mpv_tracks(monkeypatch, tracks)
    assert jellyfin_service.try_set_mpv_audio_track(language="eng", preferred_stream_index=2) is True
    assert [row["id"] for row in tracks if row["selected"]] == [2]


def test_unified_browse_custom_jellyfin_inherits_household_priority(monkeypatch) -> None:
    server = {
        "id": "custom_jf",
        "name": "Anime JF",
        "type": "jellyfin",
        "url": "http://jf-custom.local",
        "api_key": "tok",
    }
    detail = {
        "id": browse_service.encode_item_id("custom_jf", "item-9"),
        "title": "Spirited Away",
        "type": "movie",
        "audio_streams": [
            {"index": 1, "language": "eng"},
            {"index": 2, "language": "spa"},
        ],
        "subtitle_streams": [
            {"index": 3, "language": "eng"},
            {"index": 4, "language": "spa"},
        ],
    }
    captured: list[dict] = []

    monkeypatch.setattr(browse_service, "_find_server_by_id", lambda sid: server if sid == "custom_jf" else None)
    monkeypatch.setattr(browse_service, "_resolve_custom_jf_auth", lambda _s: ("http://jf-custom.local", "tok", "u1"))
    monkeypatch.setattr(browse_service, "get_unified_item_detail", lambda _id, refresh=False: dict(detail))
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "en,es",
            "jellyfin_audio_lang": "",
            "jellyfin_sub_lang": "",
        },
    )
    monkeypatch.setattr(
        browse_service.playback_service,
        "play_now",
        lambda item, **kwargs: captured.append(dict(item)) or item,
    )

    browse_service.perform_unified_action(detail["id"], "play_now")
    assert len(captured) == 1
    assert captured[0]["jellyfin_audio_stream_index"] == "2"
    assert captured[0]["jellyfin_subtitle_stream_index"] == "3"
    q = dict(parse_qsl(urlsplit(captured[0]["url"]).query))
    assert q["audioStreamIndex"] == "2"
    assert q["subtitleStreamIndex"] == "3"


# ---------------------------------------------------------------------------
# 4. Plex Priority-List Inheritance & Direct-Mode Safety Guard
# ---------------------------------------------------------------------------


class _FakePlexClient:
    def __init__(self, metadata_record: dict) -> None:
        self._record = metadata_record
        self.calls: list[tuple[str, dict]] = []
        self.allow_direct_play: bool = True

    def get(self, path: str, *, query: dict | None = None) -> dict:
        q = dict(query or {})
        self.calls.append((path, q))
        if path == plex_service.TRANSCODE_DECISION_PATH:
            if self.allow_direct_play and int(q.get("directPlay") or 0) == 1:
                return {
                    "MediaContainer": {
                        "directPlayDecisionCode": 1000,
                        "Metadata": [
                            {
                                "Media": [
                                    {
                                        "Part": [
                                            {
                                                "decision": "directplay",
                                                "Stream": [
                                                    {"streamType": 1, "decision": "copy"},
                                                    {"streamType": 2, "decision": "copy"},
                                                ],
                                            }
                                        ]
                                    }
                                ]
                            }
                        ],
                    }
                }
            return {
                "MediaContainer": {
                    "directPlayDecisionCode": 2000,
                    "Metadata": [
                        {
                            "Media": [
                                {
                                    "Part": [
                                        {
                                            "decision": "transcode",
                                            "Stream": [
                                                {"streamType": 1, "decision": "copy"},
                                                {"streamType": 2, "decision": "transcode"},
                                            ],
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                }
            }
        return {"MediaContainer": {"Metadata": [self._record]}}


def _make_plex_catalog() -> tuple[plex_service.PlexCatalogService, plex_auth.PlexServerSession, _FakePlexClient]:
    record = {
        "type": "movie",
        "key": "/library/metadata/10",
        "title": "Dual Audio Movie",
        "year": 2024,
        "duration": 5400000,
        "Media": [
            {
                "container": "mkv",
                "videoCodec": "h264",
                "audioCodec": "aac",
                "Part": [
                    {
                        "id": "55",
                        "key": "/library/parts/55/movie.mkv",
                        "accessible": True,
                        "exists": True,
                        "Stream": [
                            {"id": "101", "streamType": 1, "codec": "h264"},
                            {
                                "id": "201",
                                "streamType": 2,
                                "codec": "aac",
                                "language": "English",
                                "languageCode": "eng",
                                "default": True,
                            },
                            {
                                "id": "202",
                                "streamType": 2,
                                "codec": "ac3",
                                "language": "Spanish",
                                "languageCode": "spa",
                            },
                            {
                                "id": "301",
                                "streamType": 3,
                                "codec": "srt",
                                "language": "English",
                                "languageCode": "eng",
                            },
                            {
                                "id": "302",
                                "streamType": 3,
                                "codec": "srt",
                                "language": "Spanish",
                                "languageCode": "spa",
                            },
                        ],
                    }
                ],
            }
        ],
    }
    client = _FakePlexClient(record)
    session = plex_auth.PlexServerSession(
        client=client,
        account_id="acct-1",
        machine_id="machine-1",
        generation=1,
        reference_key=b"\x01" * 32,
    )

    class _FakeAuth:
        def selected_server_session(self):
            return session

        def assert_server_session_current(self, _session):
            return None

    return plex_service.PlexCatalogService(_FakeAuth()), session, client


def test_plex_auto_mode_preserves_direct_play_and_persisted_queue_switch_to_direct(
    monkeypatch,
) -> None:
    catalog, session, client = _make_plex_catalog()
    item_id = catalog._reference(session, "item", "/library/metadata/10", "movie")

    # 1. Auto mode on a compatible container MUST keep directPlay=1 (no forced CPU transcode
    #    or burned-in subtitles when household audio_lang/sub_lang match embedded streams!).
    settings = {
        "plex_playback_mode": "auto",
        "audio_lang": "ja,es,en",
        "sub_lang": "fr,en,es",
    }
    monkeypatch.setattr(plex_service.state, "get_settings", lambda: dict(settings))
    monkeypatch.setattr(plex_service.video_profile, "get_profile", lambda: {"decode_profile": "direct"})

    durable_auto = catalog.durable_item(item_id)
    assert "plex_audio_id" not in durable_auto
    assert "plex_subtitle_id" not in durable_auto
    assert durable_auto["audio_language"] == "spa"
    assert durable_auto["subtitle_language"] == "eng"

    resolved_direct_auto = catalog.resolve_playback_item(durable_auto)
    decision_call = next(c for c in client.calls if c[0] == plex_service.TRANSCODE_DECISION_PATH)
    assert decision_call[1]["directPlay"] == 1
    assert "audioStreamID" not in decision_call[1]
    assert decision_call[1]["subtitles"] == "none"
    assert resolved_direct_auto["plex_stream_mode"] == "direct"
    assert resolved_direct_auto["audio_language"] == "spa"
    assert resolved_direct_auto["subtitle_language"] == "eng"

    # 2. When conversion IS required (e.g. Always transcode or server rejects direct play),
    #    non-default matched stream IDs ARE attached in priority order, while matching the
    #    already-default audio stream ("en" -> 201) omits a redundant audioStreamID.
    client.calls.clear()
    client.allow_direct_play = False
    resolved_transcode = catalog.resolve_playback_item(durable_auto)
    transcode_calls = [c for c in client.calls if c[0] == plex_service.TRANSCODE_DECISION_PATH]
    assert transcode_calls[-1][1]["audioStreamID"] == "202"
    assert transcode_calls[-1][1]["subtitleStreamID"] == "301"
    assert resolved_transcode["plex_stream_mode"] == "transcode"

    client.calls.clear()
    settings["plex_playback_mode"] = "transcode"
    settings["audio_lang"] = "en"
    settings["sub_lang"] = "off"
    resolved_default_audio = catalog.resolve_playback_item(durable_auto)
    tc_default_call = next(c for c in client.calls if c[0] == plex_service.TRANSCODE_DECISION_PATH)
    assert "audioStreamID" not in tc_default_call[1]
    assert "subtitleStreamID" not in tc_default_call[1]
    assert resolved_default_audio["subtitle_language"] == "off"

    # 3. Persisting durable_auto through state._persistable_queue_item (and NOW_PLAYING)
    #    then switching to direct mode must NEVER raise plex_track_requires_transcode,
    #    whereas an explicit per-play audio_id still raises plex_track_requires_transcode.
    settings["plex_playback_mode"] = "direct"
    persisted_roundtrip = state._persistable_queue_item(durable_auto)
    assert persisted_roundtrip is not None
    resolved_switched = catalog.resolve_playback_item(persisted_roundtrip)
    assert resolved_switched["plex_stream_mode"] == "direct"

    explicit_audio_ref = catalog._reference(session, "audio_track", "/library/streams/202", "audio")
    with pytest.raises(PlexError) as exc_info:
        catalog.durable_item(item_id, audio_id=explicit_audio_ref)
    assert exc_info.value.code == "plex_track_requires_transcode"


def test_custom_plex_does_not_mutate_server_parts_on_auto_preferences_and_ranks_regional_tags(
    monkeypatch,
) -> None:
    puts: list[tuple[str, dict]] = []
    record = {
        "type": "movie",
        "key": "/library/metadata/10",
        "duration": 1000000,
        "Media": [
            {
                "container": "mkv",
                "videoCodec": "h264",
                "audioCodec": "aac",
                "Part": [
                    {
                        "id": "77",
                        "key": "/library/parts/77/movie.mkv",
                        "Stream": [
                            {"id": "201", "streamType": 2, "languageTag": "pt-PT", "languageCode": "por"},
                            {"id": "202", "streamType": 2, "languageTag": "pt-BR", "languageCode": "por"},
                            {"id": "301", "streamType": 3, "languageTag": "zh-Hans", "languageCode": "zho"},
                            {"id": "302", "streamType": 3, "languageTag": "zh-Hant", "languageCode": "zho"},
                        ],
                    }
                ],
            }
        ],
    }

    class _CustomClient:
        def get(self, _path: str, *, query: dict | None = None) -> dict:
            return {"MediaContainer": {"Metadata": [record]}}

        def request_no_content(self, method: str, path: str, *, query: dict | None = None) -> None:
            puts.append((f"{method} {path}", dict(query or {})))

    monkeypatch.setattr(
        browse_service,
        "_custom_plex_item_source",
        lambda _iid: ({"id": "p_custom", "type": "plex"}, "/library/metadata/10"),
    )
    monkeypatch.setattr(browse_service, "_custom_plex_client", lambda _srv: _CustomClient())
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "pt-br", "sub_lang": "zh-hant"},
    )

    # Automatic preferences must pick exact regional/script matches (pt-BR over pt-PT,
    # zh-Hant over zh-Hans) WITHOUT issuing permanent PUT /library/parts/77 mutations!
    resolved = browse_service.resolve_custom_plex_playback_item(
        {"plex_item_id": "ms~p_custom~/library/metadata/10"}
    )
    assert resolved["plex_stream_mode"] == "direct"
    assert puts == []
    matched_audio = plex_service.PlexCatalogService._match_preferred_stream(
        record["Media"][0]["Part"][0], ["pt-br"], stream_type=2
    )
    assert matched_audio is not None and matched_audio["id"] == "202"
    matched_sub = plex_service.PlexCatalogService._match_preferred_stream(
        record["Media"][0]["Part"][0], ["zh-hant"], stream_type=3
    )
    assert matched_sub is not None and matched_sub["id"] == "302"

    # Explicit per-play audio_id / subtitle_id must NOT issue global PUT /library/parts/77 mutations.
    explicit_resolved = browse_service.resolve_custom_plex_playback_item(
        {
            "plex_item_id": "ms~p_custom~/library/metadata/10",
            "plex_audio_id": "202",
            "plex_subtitle_id": "off",
        }
    )
    assert puts == []
    assert explicit_resolved["plex_stream_mode"] == "direct"
    assert explicit_resolved["plex_container"] == "mkv"
    assert explicit_resolved["audio_language"] == "por"
    assert explicit_resolved["subtitle_language"] == "off"


def test_media_lang_iso_map_covers_all_iso639_1_and_legacy_aliases() -> None:
    """CR-6: complete bidirectional ISO 639-1 <-> ISO 639-2/B/T language map."""
    from relaytv_app.config import MEDIA_LANG_ISO_MAP, media_lang_match_rank, media_lang_matches

    two_letter_codes = [code for code in MEDIA_LANG_ISO_MAP if len(code) == 2]
    assert len(two_letter_codes) == 184

    # Strictly symmetric and irreflexive.
    for code, equivalents in MEDIA_LANG_ISO_MAP.items():
        assert code not in equivalents, f"{code} maps to itself"
        assert len(equivalents) == len(set(equivalents)), f"duplicate alias for {code}"
        for other in equivalents:
            assert other in MEDIA_LANG_ISO_MAP, f"missing reverse entry for {other}"
            assert code in MEDIA_LANG_ISO_MAP[other], f"{code} <-> {other} not bidirectional"

    # All previously missing codes listed in CR-6 must match their 3-letter tags cleanly.
    groups = [
        ("vi", "vie"),
        ("hi", "hin"),
        ("th", "tha"),
        ("id", "ind"),
        ("ms", "msa", "may"),
        ("fa", "fas", "per"),
        ("bg", "bul"),
        ("hr", "hrv"),
        ("sr", "srp"),
        ("sk", "slk", "slo"),
        ("sl", "slv"),
        ("ca", "cat"),
        ("ta", "tam"),
        ("te", "tel"),
        ("bn", "ben"),
        ("et", "est"),
        ("lv", "lav"),
        ("lt", "lit"),
        ("is", "isl", "ice"),
        # Legacy aliases preserved.
        ("iw", "he", "heb"),
        ("no", "nb", "nn", "nor", "nob", "nno"),
    ]
    for group in groups:
        for left in group:
            for right in group:
                assert media_lang_matches(left, right), f"{left} failed to match {right}"
                assert media_lang_match_rank(left, right) == 3, (
                    f"{left} vs {right} expected exact rank 3"
                )
