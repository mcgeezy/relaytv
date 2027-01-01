# SPDX-License-Identifier: GPL-3.0-only
"""Wave 3.2 coverage: Jellyfin sentinel persistence/JIT, N+1 avoidance, and multi-server parity."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import threading
import time
from urllib import error as urlerror
from urllib import parse as urlparse

from fastapi import HTTPException
import pytest

from relaytv_app import (
    device_identity,
    media_identity,
    playback_service,
    player,
    state,
    video_profile,
)
from relaytv_app.integrations import (
    browse_service,
    jellyfin_receiver,
    jellyfin_service,
    plex_auth,
    plex_client,
    plex_service,
)


ALICE_UID = "0123456789abcdef0123456789abcdef"


class _FakeHttpResp:
    def __init__(self, payload: dict | list | None = None, *, body: bytes | None = None) -> None:
        self._raw = (
            body
            if body is not None
            else json.dumps(payload if payload is not None else {}).encode("utf-8")
        )

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHttpResp":
        return self

    def __exit__(self, *_args) -> None:
        return None


def _isolate_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("RELAYTV_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", "none", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", 0.0, raising=False)
    monkeypatch.setattr(browse_service, "_SERVER_METRICS", {})
    with browse_service._CUSTOM_AUTH_LOCK:
        browse_service._CUSTOM_JF_SESSIONS.clear()


def test_state_persists_jellyfin_sentinels_strips_secrets_and_fsyncs_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)

    primary_live_url = (
        "http://jf.example:8096/Videos/ep-1/master.m3u8"
        "?MediaSourceId=ms-1&PlaySessionId=ps-live-1&api_key=TOPSECRET"
    )
    now_item = {
        "url": primary_live_url,
        "title": "Episode One",
        "provider": "jellyfin",
        "jellyfin_item_id": "ep-1",
        "jellyfin_media_source_id": "ms-1",
        "jellyfin_play_session_id": "ps-live-1",
        "jellyfin_controlling_user_id": ALICE_UID,
        "jellyfin_audio_stream_index": "2",
        "jellyfin_subtitle_stream_index": "-1",
        "thumbnail": "http://jf.example:8096/Items/ep-1/Images/Primary?tag=t1&api_key=TOPSECRET",
        "_resolved_source_url": primary_live_url,
        "_resolved_stream": primary_live_url,
        "closed": True,
        "closed_at": 1700000123,
        "resume_pos": 42.5,
    }
    custom_queue_item = {
        "url": "http://custom-emby.test:8096/Videos/em-9/stream?static=true&api_key=FRIENDSECRET",
        "title": "Custom Emby Movie",
        "provider": "emby",
        "jellyfin_item_id": "em-9",
        "browse_server_id": "srv_emby",
        "browse_server_type": "emby",
        "jellyfin_play_session_id": "ps-custom-1",
    }
    legacy_direct_item = {
        "url": "http://jf.example:8096/Videos/legacy/stream?Static=true",
        "title": "Legacy Direct HTTP",
        "provider": "jellyfin",
        "jellyfin_play_session_id": "ps-legacy",
    }
    external_origin_item = {
        "url": "https://foreign-jf.example/Videos/ext-1/stream?api_key=FOREIGNTOK",
        "title": "Foreign Cast",
        "provider": "jellyfin",
        "jellyfin_item_id": "ext-1",
        "browse_server_id": "external",
    }

    monkeypatch.setattr(state, "NOW_PLAYING", now_item, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", 42.5, raising=False)
    monkeypatch.setattr(
        state,
        "QUEUE",
        state._RevisionedQueue(
            [dict(now_item), custom_queue_item, legacy_direct_item, dict(external_origin_item)]
        ),
    )

    state.history_add(dict(now_item))
    assert state.persist_queue() is True
    assert state.persist_session() is True

    # In-memory NOW_PLAYING remains untouched for live playback and reporting.
    assert state.NOW_PLAYING["url"] == primary_live_url
    assert state.NOW_PLAYING["jellyfin_play_session_id"] == "ps-live-1"

    queue_text = (tmp_path / state.QUEUE_STATE_FILE).read_text(encoding="utf-8")
    history_text = (tmp_path / state.HISTORY_STATE_FILE).read_text(encoding="utf-8")
    session_text = (tmp_path / state.SESSION_STATE_FILE).read_text(encoding="utf-8")

    for serialized in (queue_text, history_text, session_text):
        assert "TOPSECRET" not in serialized
        assert "FRIENDSECRET" not in serialized
        assert "ps-live-1" not in serialized
        assert "ps-custom-1" not in serialized
        assert "_resolved_source_url" not in serialized
        assert "_resolved_stream" not in serialized

    q_payload = json.loads(queue_text)["queue"]
    assert q_payload[0]["url"] == "https://jellyfin.invalid/item/ep-1?mediaSourceId=ms-1"
    assert q_payload[0]["thumbnail"] == "http://jf.example:8096/Items/ep-1/Images/Primary?tag=t1"
    assert q_payload[1]["url"] == "https://jellyfin.invalid/srv_emby/em-9"
    # Legacy direct HTTP item without jellyfin_item_id is preserved as direct HTTP.
    assert q_payload[2]["url"] == legacy_direct_item["url"]
    assert q_payload[2]["jellyfin_play_session_id"] == "ps-legacy"
    # Foreign-origin items (browse_server_id="external") keep their foreign HTTP origin intact.
    assert q_payload[3]["url"] == external_origin_item["url"]
    assert q_payload[3]["browse_server_id"] == "external"

    s_payload = json.loads(session_text)["now_playing"]
    assert s_payload["url"] == "https://jellyfin.invalid/item/ep-1?mediaSourceId=ms-1"
    assert s_payload["closed"] is True
    assert s_payload["closed_at"] == 1700000123
    assert s_payload["resume_pos"] == pytest.approx(42.5)
    assert s_payload["jellyfin_controlling_user_id"] == ALICE_UID

    # External NOW_PLAYING also preserves foreign HTTP origin in session.json.
    monkeypatch.setattr(state, "NOW_PLAYING", dict(external_origin_item), raising=False)
    assert state.persist_session() is True
    ext_session = json.loads((tmp_path / state.SESSION_STATE_FILE).read_text(encoding="utf-8"))
    assert ext_session["now_playing"]["url"] == external_origin_item["url"]

    # settings.json persistence uses fsync=True while keeping 2-arg monkeypatch compatibility.
    fsync_calls: list[bool] = []
    orig_atomic = state._atomic_write_json

    def spy_atomic(path: str, obj, *, fsync: bool = False) -> bool:
        fsync_calls.append(bool(fsync))
        return orig_atomic(path, obj, fsync=fsync)

    monkeypatch.setattr(state, "_atomic_write_json", spy_atomic)
    assert state.update_settings({"device_name": "Living Room TV"})["device_name"] == "Living Room TV"
    assert fsync_calls[-1:] == [True]

    writes_2arg: list[str] = []
    monkeypatch.setattr(state, "_atomic_write_json", lambda path, _obj: writes_2arg.append(path) or True)
    assert state.persist_settings() is True
    assert len(writes_2arg) == 1

    # LOW #7: TypeError inside _atomic_write_json itself must NOT be caught & retried.
    bad_calls = [0]

    def failing_type_error(path: str, _obj, *, fsync: bool = False) -> bool:
        bad_calls[0] += 1
        raise TypeError("serialization TypeError inside writer")

    monkeypatch.setattr(state, "_atomic_write_json", failing_type_error)
    with pytest.raises(TypeError, match="serialization TypeError"):
        state.persist_settings()
    assert bad_calls == [1]


def test_player_jit_resolves_primary_and_custom_sentinels_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started_urls: list[str] = []
    monkeypatch.setattr(player, "playback_intent_current", lambda intent: True)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda *_a: False)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda _it: None)
    monkeypatch.setattr(player, "_begin_playback_load", lambda _intent: True)
    monkeypatch.setattr(player, "note_playback_started", lambda _start_pos: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)

    primary_calls: list[dict] = []
    custom_calls: list[dict] = []

    def fake_load(stream, **_kw):
        started_urls.append(str(stream))
        raise player._PlaybackSuperseded("test_captured")

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", fake_load)
    monkeypatch.setattr(
        jellyfin_service,
        "resolve_playback_item",
        lambda item, start_pos=None: primary_calls.append(dict(item))
        or {**item, "url": "http://jf.example:8096/Videos/ep-77/stream?PlaySessionId=fresh-1"},
    )
    monkeypatch.setattr(
        browse_service,
        "resolve_playback_item",
        lambda item, start_pos=None: custom_calls.append(dict(item))
        or {**item, "url": "http://custom-jf.test:8096/Videos/mov-99/stream?PlaySessionId=fresh-2"},
    )

    for entry in (
        {
            "url": media_identity.build_jellyfin_sentinel_url("ep-77"),
            "provider": "jellyfin",
            "title": "Primary Sentinel",
            "jellyfin_item_id": "ep-77",
        },
        {
            "url": media_identity.build_jellyfin_sentinel_url("mov-99", server_id="srv_custom"),
            "provider": "jellyfin",
            "title": "Custom Sentinel",
            "jellyfin_item_id": "mov-99",
            "browse_server_id": "srv_custom",
        },
        {
            "url": media_identity.build_jellyfin_sentinel_url("ext-1", server_id="external"),
            "provider": "jellyfin",
            "title": "External Sentinel",
            "jellyfin_item_id": "ext-1",
            "browse_server_id": "external",
            "_jellyfin_deferred_resolve": True,
        },
        {
            "url": "http://jf.example:8096/Videos/direct-1/stream?Static=true",
            "provider": "jellyfin",
            "title": "Direct HTTP",
            "_jellyfin_deferred_resolve": True,
        },
    ):
        with pytest.raises(player._PlaybackSuperseded):
            player._play_item_owned(
                entry,
                player._PLAYBACK_INTENT,
                use_resolver=False,
                cec=False,
                clear_queue=False,
                mode="play",
                start_pos=None,
            )

    assert len(primary_calls) == 1
    assert len(custom_calls) == 1
    assert started_urls == [
        "http://jf.example:8096/Videos/ep-77/stream?PlaySessionId=fresh-1",
        "http://custom-jf.test:8096/Videos/mov-99/stream?PlaySessionId=fresh-2",
        "https://jellyfin.invalid/external/ext-1",
        "http://jf.example:8096/Videos/direct-1/stream?Static=true",
    ]


def test_jellyfin_playlist_eliminates_n_plus_1_playback_info_and_dedupes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda _a: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "running": True, "server_url": "http://jf.example:8096"},
    )
    monkeypatch.setattr(jellyfin_service, "catalog_token", lambda: "secret-tok")
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **_kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda *a, **kw: None)

    playback_info_items: list[str] = []
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False, user_id_override="": playback_info_items.append(iid)
        or {
            "item_id": iid,
            "media_source_id": f"ms-{iid}",
            "video_codec": "h264",
            "video_height": 1080,
            "video_bit_depth": 8,
            "video_bitrate": 6_000_000,
            "audio_streams": [],
            "subtitle_streams": [],
        },
    )
    meta_calls: list[str] = []
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_metadata",
        lambda iid, **_kw: meta_calls.append(iid) or {"title": f"Ep {iid}"},
    )
    select_calls: list[str] = []
    orig_select = jellyfin_service.select_playback_url

    def spy_select(*, item_id="", **kw):
        select_calls.append(str(item_id))
        return orig_select(item_id=item_id, **kw)

    monkeypatch.setattr(jellyfin_service, "select_playback_url", spy_select)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **_kw: state.update_session(now_playing=dict(item), session_state="playing")
        or dict(item),
    )

    ui_hooks = {
        "toast": lambda **_kw: None,
        "notification_display_sec": lambda: 3.0,
        "queue_event": lambda *_a, **_kw: None,
        "jellyfin_event": lambda *_a, **_kw: None,
    }
    controls = {k: (lambda *_a, **_kw: {}) for k in ("stop", "pause", "resume", "seek", "seek_relative", "next", "previous", "set_volume", "mute")}

    class _Req:
        def __init__(self, payload: dict) -> None:
            self.action = "Play"
            self.url = None
            self.start_pos = None
            self.use_ytdlp = True
            self.payload = payload

    # 1) PlayNow with 10 bare ItemIds: PlaybackInfo runs ONLY for ep-1; ep-2..ep-10 use sentinels.
    res_now = jellyfin_service.handle_command(
        _Req({"ItemIds": [f"ep-{i}" for i in range(1, 11)], "PlayCommand": "PlayNow"}),
        controls=controls,
        ui=ui_hooks,
    )
    assert res_now["ok"] is True
    assert set(playback_info_items) == {"ep-1"}
    assert set(select_calls) == {"ep-1"}
    assert meta_calls == ["ep-1"]
    assert len(state.QUEUE) == 9
    assert [q["jellyfin_item_id"] for q in state.QUEUE] == [f"ep-{i}" for i in range(2, 11)]
    assert all(media_identity.is_sentinel_media_url(q["url"]) == "jellyfin" for q in state.QUEUE)
    assert all(q.get("_jellyfin_deferred_resolve") is True for q in state.QUEUE)

    # 2) PlayLast & PlayNext while playing: 0 select_playback_url calls, 0 queued PlaybackInfo, and dedupe skips ep-1 & ep-10.
    playback_info_items.clear()
    select_calls.clear()
    monkeypatch.setattr(player, "is_playing", lambda: True)
    res_last = jellyfin_service.handle_command(
        _Req(
            {
                "Items": [
                    {"Id": "ep-1", "Name": "Ep 1"},
                    {"Id": "ep-10", "Name": "Ep 10"},
                    {"Id": "ep-11", "Name": "Ep 11"},
                ],
                "PlayCommand": "PlayLast",
            }
        ),
        controls=controls,
        ui=ui_hooks,
    )
    assert res_last["ok"] is True
    assert res_last["action"] == "queue_only"
    assert res_last["queued"] == 1
    assert state.QUEUE[-1]["jellyfin_item_id"] == "ep-11"
    assert state.QUEUE[-1]["url"] == "https://jellyfin.invalid/item/ep-11"

    res_next = jellyfin_service.handle_command(
        _Req(
            {
                "Items": [
                    {"Id": "ep-12", "Name": "Ep 12"},
                    {"Id": "ep-13", "Name": "Ep 13"},
                ],
                "PlayCommand": "PlayNext",
            }
        ),
        controls=controls,
        ui=ui_hooks,
    )
    assert res_next["ok"] is True
    assert state.QUEUE[0]["jellyfin_item_id"] == "ep-12"
    assert state.QUEUE[1]["jellyfin_item_id"] == "ep-13"
    assert select_calls == []
    assert "ep-11" not in playback_info_items
    assert "ep-13" not in playback_info_items


def test_video_profile_codec_requires_transcode_shared_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    qsv = {"decode_profile": "intel_amd64_qsv", "arch": "x86_64", "av1_allowed": False, "display_cap_height": 1080}
    sw_x86 = {"decode_profile": "software", "arch": "x86_64", "av1_allowed": True}
    sw_arm = {"decode_profile": "software", "arch": "aarch64", "av1_allowed": False}
    arm_pi4 = {"decode_profile": "arm_safe", "arch": "aarch64", "pi_generation": 4, "av1_allowed": False}
    arm_pi5 = {"decode_profile": "arm_safe", "arch": "aarch64", "pi_generation": 5, "av1_allowed": True, "av1_hwdec": False}

    assert video_profile.codec_requires_transcode(video_codec="av1", profile=qsv) == (True, "av1_not_allowed")
    assert video_profile.codec_requires_transcode(video_codec="av1", video_height=2160, profile=arm_pi5) == (True, "av1_software_high_res")
    assert video_profile.codec_requires_transcode(video_codec="h264", video_height=2160, profile=qsv) == (True, "exceeds_display_cap")
    # M5: x86_64 desktop/QSV direct-plays H.264 Hi10P; constrained ARM profiles transcode it.
    assert video_profile.codec_requires_transcode(video_codec="h264", video_bit_depth=10, profile=qsv) == (False, "direct_ok")
    assert video_profile.codec_requires_transcode(video_codec="h264", video_bit_depth=10, profile=sw_x86) == (False, "direct_ok")
    assert video_profile.codec_requires_transcode(video_codec="h264", video_bit_depth=10, profile=arm_pi4) == (True, "h264_10bit_unsupported")
    assert video_profile.codec_requires_transcode(video_codec="h264", video_bit_depth=10, profile=sw_arm) == (True, "h264_10bit_unsupported")
    assert video_profile.codec_requires_transcode(video_codec="vc1", video_height=1080, profile=arm_pi4) == (True, "legacy_codec_unsupported")
    assert video_profile.codec_requires_transcode(video_codec="mpeg2video", video_height=1080, profile=arm_pi4) == (True, "legacy_codec_unsupported")
    assert video_profile.codec_requires_transcode(video_codec="hevc", video_height=1080, video_range="hdr10", profile=arm_pi4) == (True, "hdr_unsupported")
    # Dolby Vision Profile 5 triggers hdr_unsupported everywhere (even QSV/Pi5).
    assert video_profile.codec_requires_transcode(video_codec="hevc", video_height=1080, video_range="HDR", video_range_type="DOVI", dv_profile=5, profile=qsv) == (True, "hdr_unsupported")
    assert video_profile.codec_requires_transcode(video_codec="h264", video_height=1080, video_bit_depth=8, bitrate_bps=8_000_000, profile=qsv) == (False, "direct_ok")

    # M5: Jellyfin _extract_video_stream_fields and Plex _profile_requires_transcode forward HDR/DoVi fields.
    jf_dovi_fields = jellyfin_receiver._extract_video_stream_fields(
        [
            {
                "Type": "Video",
                "Codec": "hevc",
                "Height": 1080,
                "BitDepth": 10,
                "VideoRange": "HDR",
                "VideoRangeType": "DOVI",
                "DvProfile": 5,
            }
        ]
    )
    assert jf_dovi_fields["video_range_type"] == "DOVI"
    assert jf_dovi_fields["dv_profile"] == 5
    assert jellyfin_service.auto_prefers_transcode(item_detail=jf_dovi_fields, profile=qsv) == (True, "hdr_unsupported")
    assert jellyfin_service.auto_prefers_transcode(
        item_detail={"video_codec": "vc1", "video_height": 1080},
        profile=arm_pi4,
    ) == (True, "legacy_codec_unsupported")
    monkeypatch.setattr(video_profile, "get_profile", lambda: qsv)
    assert (
        plex_service.PlexCatalogService._profile_requires_transcode(
            {"videoCodec": "hevc", "height": 1080},
            {"Stream": [{"streamType": 1, "codec": "hevc", "bitDepth": 10, "DOVIPresent": True, "DOVIProfile": 5}]},
        )
        is True
    )
    monkeypatch.setattr(video_profile, "get_profile", lambda: arm_pi4)
    assert (
        plex_service.PlexCatalogService._profile_requires_transcode(
            {"videoCodec": "h264", "height": 720, "bitrate": 30_000},
            {"Stream": [{"streamType": 1, "codec": "h264", "bitDepth": 8}]},
        )
        is True
    )
    assert (
        plex_service.PlexCatalogService._profile_requires_transcode(
            {"videoCodec": "h264", "height": 720, "bitrate": 8_000},
            {"Stream": [{"streamType": 1, "codec": "h264", "bitDepth": 8}]},
        )
        is False
    )


def test_custom_jellyfin_playback_info_401_relogin_jit_and_session_reporting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)
    custom_jf = {
        "id": "srv_custom_jf",
        "name": "Friend JF",
        "type": "jellyfin",
        "enabled": True,
        "server_url": "http://203.0.113.50:8096",
        "username": "alice",
        "password": "pw",
    }
    monkeypatch.setattr(browse_service, "_collect_configured_servers", lambda **_kw: [custom_jf])
    monkeypatch.setattr(browse_service, "_find_server_by_id", lambda sid: custom_jf if sid == "srv_custom_jf" else None)
    monkeypatch.setattr(video_profile, "get_profile", lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": False})
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"jellyfin_playback_mode": "auto", "audio_lang": "", "sub_lang": ""},
    )

    with browse_service._CUSTOM_AUTH_LOCK:
        browse_service._CUSTOM_JF_SESSIONS["srv_custom_jf"] = {
            "base": "http://203.0.113.50:8096",
            "token": "tok-stale",
            "user_id": ALICE_UID,
            "ts": 100.0,
        }

    requests_seen: list[tuple[str, str, str, dict | None]] = []

    def fake_open_custom(req, timeout=5.0):
        tok = req.get_header("X-emby-token") or ""
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        requests_seen.append((req.get_method(), url, tok, body))
        if "/Users/AuthenticateByName" in url:
            return _FakeHttpResp({"AccessToken": "tok-fresh", "User": {"Id": ALICE_UID}})
        if tok == "tok-stale":
            raise urlerror.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
        if "/Items/mov-av1/PlaybackInfo" in url:
            return _FakeHttpResp(
                {
                    "PlaySessionId": "ps-custom-99",
                    "MediaSources": [
                        {
                            "Id": "ms-av1",
                            "TranscodingUrl": "/Videos/mov-av1/master.m3u8?MediaSourceId=ms-av1&PlaySessionId=ps-custom-99",
                        }
                    ],
                }
            )
        if "/Items/mov-av1" in url:
            return _FakeHttpResp(
                {
                    "Id": "mov-av1",
                    "Name": "AV1 Indie",
                    "Type": "Movie",
                    "RunTimeTicks": 1_200_000_000,
                    "MediaStreams": [{"Type": "Video", "Codec": "av1", "Height": 1080, "BitDepth": 8}],
                    "MediaSources": [{"Id": "ms-av1"}],
                }
            )
        return _FakeHttpResp({})

    monkeypatch.setattr(browse_service, "_open_custom_jf_request", fake_open_custom)

    # 1) Custom play_next queues deferred sentinel without exposing tokens.
    queued: list[dict] = []
    monkeypatch.setattr(playback_service, "queue_item_next", lambda e: queued.append(dict(e)) or (1, [dict(e)]))
    next_res = browse_service.perform_unified_action(
        browse_service.encode_item_id("srv_custom_jf", "mov-av1"),
        "play_next",
    )
    assert next_res["ok"] is True
    assert queued[0]["url"].startswith("https://jellyfin.invalid/srv_custom_jf/mov-av1")
    assert queued[0]["_jellyfin_deferred_resolve"] is True
    assert "tok-fresh" not in queued[0]["url"]

    # 401 invalidated stale token and refreshed via AuthenticateByName before retrying detail fetch.
    assert any(u.endswith("/Users/AuthenticateByName") for _, u, _, _ in requests_seen)

    # 2) JIT resolution negotiates AV1 -> TranscodingUrl via /PlaybackInfo.
    resolved = browse_service.resolve_playback_item(queued[0])
    assert resolved["jellyfin_stream_mode"] == "transcode"
    assert resolved["jellyfin_stream_reason"] == "av1_not_allowed"
    assert resolved["jellyfin_play_session_id"] == "ps-custom-99"
    assert "/Videos/mov-av1/master.m3u8" in resolved["url"]
    assert any("/Items/mov-av1/PlaybackInfo" in u for _, u, _, _ in requests_seen)

    # 3) Custom start/progress/stopped reporting posts back to originating custom server.
    monkeypatch.setattr(state, "NOW_PLAYING", resolved, raising=False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda _props: {"time-pos": 30.0, "duration": 120.0, "pause": False})
    assert jellyfin_service.progress_snapshot() is None

    prog_res = browse_service.report_active_custom_jf_progress()
    assert prog_res == {"handled": True, "ok": True, "custom_server_id": "srv_custom_jf"}
    assert browse_service.report_custom_jellyfin_playback_event(resolved, "start", {"ItemId": "mov-av1"}) is True
    assert browse_service.report_custom_jellyfin_playback_event(resolved, "stopped", {"ItemId": "mov-av1", "PositionTicks": 300_000_000}) is True
    reported_urls = [u for m, u, _, _ in requests_seen if m == "POST" and "/Sessions/Playing" in u]
    assert any(u.endswith("/Sessions/Playing") for u in reported_urls)
    assert any(u.endswith("/Sessions/Playing/Progress") for u in reported_urls)
    assert any(u.endswith("/Sessions/Playing/Stopped") for u in reported_urls)


def test_custom_plex_nonmutating_transcode_decision_signed_stream_and_active_guards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)
    custom_plex = {
        "id": "srv_custom_plex",
        "name": "Custom Plex",
        "type": "plex",
        "enabled": True,
        "server_url": "http://203.0.113.60:32400",
        "token": "plex-secret-tok",
    }
    browse_service.save_servers_store({"version": browse_service.MEDIA_SERVERS_VERSION, "servers": [custom_plex]})

    record = {
        "type": "movie",
        "key": "/library/metadata/88",
        "duration": 600_000,
        "Media": [
            {
                "id": "m-1",
                "container": "mkv",
                "videoCodec": "av1",
                "audioCodec": "aac",
                "height": 1080,
                "Part": [
                    {
                        "id": "900",
                        "key": "/library/parts/900/movie.mkv",
                        "Stream": [
                            {"id": "10", "streamType": 1, "codec": "av1", "height": 1080, "bitDepth": 8},
                            {"id": "20", "streamType": 2, "languageCode": "jpn", "selected": False},
                            {"id": "30", "streamType": 3, "languageCode": "eng", "selected": False},
                        ],
                    }
                ],
            }
        ],
    }

    calls: list[tuple[str, str, dict | None]] = []

    class _FakePlexClient:
        def get(self, path: str, *, query: dict | None = None) -> dict:
            calls.append(("GET", path, dict(query or {})))
            if path == "/library/metadata/88":
                return {"MediaContainer": {"Metadata": [record]}}
            if path == plex_service.TRANSCODE_DECISION_PATH:
                return {
                    "MediaContainer": {
                        "Metadata": [
                            {
                                "Media": [
                                    {
                                        "Part": [
                                            {
                                                "decision": "transcode",
                                                "Stream": [{"streamType": 1, "decision": "transcode"}],
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                }
            raise AssertionError(path)

        def request_no_content(self, method: str, path: str, *, query: dict | None = None) -> None:
            calls.append((method, path, dict(query or {})))

        def open_stream(
            self,
            path: str,
            *,
            range_header: str = "",
            query: dict | None = None,
            on_close=None,
            allow_incomplete_read: bool = False,
        ):
            calls.append(("OPEN", path, {"range": range_header, "allow_incomplete_read": allow_incomplete_read, **dict(query or {})}))
            return plex_client.PlexStreamResponse(
                status_code=200,
                headers={"Content-Type": "video/x-matroska"},
                _response=io.BytesIO(b"ok"),
                _on_close=on_close,
                _allow_incomplete_read=allow_incomplete_read,
            )

    monkeypatch.setattr(browse_service, "_custom_plex_client", lambda _srv: _FakePlexClient())
    monkeypatch.setattr(video_profile, "get_profile", lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": False})
    monkeypatch.setattr(state, "get_settings", lambda: {"plex_playback_mode": "auto"})

    resolved = browse_service.resolve_custom_plex_playback_item(
        {
            "provider": "plex",
            "plex_item_id": browse_service.encode_item_id("srv_custom_plex", "/library/metadata/88"),
            "plex_audio_id": "20",
            "plex_subtitle_id": "30",
        },
        start_pos=15.0,
    )
    # No server-mutating PUTs were issued; per-session query went to /decision instead.
    assert not any(m == "PUT" for m, _, _ in calls)
    decision_calls = [q for m, p, q in calls if m == "GET" and p == plex_service.TRANSCODE_DECISION_PATH]
    assert len(decision_calls) == 1
    assert decision_calls[0]["audioStreamID"] == "20"
    assert decision_calls[0]["subtitleStreamID"] == "30"
    assert resolved["plex_stream_mode"] == "transcode"
    assert resolved["audio_language"] == "jpn"
    assert resolved["subtitle_language"] == "eng"

    q_params = urlparse.parse_qs(urlparse.urlsplit(str(resolved["url"])).query)
    signed_path = q_params["path"][0]
    exp_val = q_params["exp"][0]
    sig_val = q_params["sig"][0]
    assert signed_path.startswith(plex_service.TRANSCODE_START_PATH + "?")

    stream = browse_service.open_custom_plex_stream(
        "srv_custom_plex",
        signed_path,
        range_header="bytes=0-1023",
        exp=exp_val,
        sig=sig_val,
    )
    open_calls = [q for m, _p, q in calls if m == "OPEN"]
    assert len(open_calls) == 1
    assert open_calls[0]["range"] == ""
    assert open_calls[0]["allow_incomplete_read"] is True
    assert b"".join(stream.iter_bytes()) == b"ok"
    stream.close()
    stop_calls = [q for m, p, q in calls if m == "GET" and p == plex_service.TRANSCODE_STOP_PATH]
    assert len(stop_calls) == 1

    # Transcode sessions are single-open; second open fails with 404.
    with pytest.raises(plex_client.PlexError) as reopen_err:
        browse_service.open_custom_plex_stream(
            "srv_custom_plex",
            signed_path,
            exp=exp_val,
            sig=sig_val,
        )
    assert reopen_err.value.status_code == 404

    # M1: start.m3u8 HLS manifests are NOT allowlisted (Progressive start.mkv only).
    m3u8_path = "/video/:/transcode/universal/start.m3u8?session=abc&audioStreamID=20"
    m3u8_sig = browse_service._custom_plex_stream_signature(custom_plex, m3u8_path, int(exp_val))
    with pytest.raises(plex_client.PlexError) as hls_err:
        browse_service.open_custom_plex_stream(
            "srv_custom_plex",
            m3u8_path,
            exp=exp_val,
            sig=m3u8_sig,
        )
    assert hls_err.value.status_code == 400

    # plex_service.stop_transcode_stream delegates /browse/stream/... to stop custom transcodes.
    resolved_for_stop = browse_service.resolve_custom_plex_playback_item(
        {
            "provider": "plex",
            "plex_item_id": browse_service.encode_item_id("srv_custom_plex", "/library/metadata/88"),
        }
    )
    calls.clear()
    assert plex_service.stop_transcode_stream(resolved_for_stop["url"]) is True
    assert any(m == "GET" and p == plex_service.TRANSCODE_STOP_PATH for m, p, _q in calls)

    # Tampered query or arbitrary path is rejected.
    with pytest.raises(plex_client.PlexError) as bad_sig_err:
        browse_service.open_custom_plex_stream(
            "srv_custom_plex",
            signed_path + "&extra=tamper",
            exp=exp_val,
            sig=sig_val,
        )
    assert bad_sig_err.value.status_code == 403

    with pytest.raises(plex_client.PlexError) as bad_path_err:
        browse_service.open_custom_plex_stream(
            "srv_custom_plex",
            "/library/parts/900/movie.mkv?extra=1",
            exp=exp_val,
            sig=sig_val,
        )
    assert bad_path_err.value.status_code == 400

    # Custom Plex must not block primary Plex auth swaps; delete/destructive upsert 409-guards active custom server.
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", resolved, raising=False)
    assert plex_auth.playback_active() is False
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"provider": "plex", "plex_item_id": "ms2~srv_custom_plex~/library/metadata/88"},
        raising=False,
    )
    assert plex_auth.playback_active() is False

    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"provider": "plex", "plex_item_id": "primary-opaque-id"},
        raising=False,
    )
    assert plex_auth.playback_active() is True

    monkeypatch.setattr(state, "NOW_PLAYING", resolved, raising=False)
    with pytest.raises(HTTPException) as del_err:
        browse_service.delete_custom_server("srv_custom_plex")
    assert del_err.value.status_code == 409

    with pytest.raises(HTTPException) as edit_err:
        browse_service.upsert_custom_server(
            {
                "id": "srv_custom_plex",
                "type": "plex",
                "name": "Custom Plex",
                "server_url": "http://203.0.113.61:32400",
                "enabled": True,
            }
        )
    assert edit_err.value.status_code == 409

    with pytest.raises(HTTPException) as disable_err:
        browse_service.upsert_custom_server(
            {
                "id": "srv_custom_plex",
                "type": "plex",
                "name": "Custom Plex",
                "server_url": "http://203.0.113.60:32400",
                "enabled": False,
            }
        )
    assert disable_err.value.status_code == 409

    # Non-destructive rename while playing is allowed.
    monkeypatch.setattr(browse_service, "probe_single_server", lambda _srv: {"connected": True})
    renamed = browse_service.upsert_custom_server(
        {
            "id": "srv_custom_plex",
            "type": "plex",
            "name": "Custom Plex Renamed",
            "server_url": "http://203.0.113.60:32400",
            "enabled": True,
        }
    )
    assert renamed["name"] == "Custom Plex Renamed"

    # LOW #6: clear_password when prev has no password must NOT trigger 409 while playing.
    cleared_noop = browse_service.upsert_custom_server(
        {
            "id": "srv_custom_plex",
            "type": "plex",
            "name": "Custom Plex Renamed",
            "server_url": "http://203.0.113.60:32400",
            "enabled": True,
            "clear_password": True,
        }
    )
    assert cleared_noop["name"] == "Custom Plex Renamed"

    # LOW #1: Reserved server IDs ("item", "external", etc.) are rejected case-insensitively.
    for reserved in ("item", "ITEM", "external", "jf_primary", "jellyfin_primary", "plex_primary"):
        with pytest.raises(ValueError, match="reserved"):
            browse_service.upsert_custom_server(
                {
                    "id": reserved,
                    "type": "jellyfin",
                    "name": "Reserved Test",
                    "server_url": "http://203.0.113.70:8096",
                }
            )


def test_jellyfin_playlist_batch_hydrates_metadata_with_single_get(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda _a: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "running": True, "server_url": "http://jf.example:8096"},
    )
    monkeypatch.setattr(jellyfin_service, "catalog_token", lambda: "secret-tok")
    monkeypatch.setattr(jellyfin_service, "preferred_stream_indices", lambda *a, **kw: ("", ""))
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **_kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda *a, **kw: None)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "arch": "x86_64", "av1_allowed": True},
    )
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **_kw: state.update_session(now_playing=dict(item), session_state="playing")
        or dict(item),
    )

    http_log: list[tuple[str, str]] = []

    def fake_urlopen(req, timeout=5.0):
        url = req.full_url
        method = req.get_method()
        http_log.append((method, url))
        if "/PlaybackInfo" in url:
            return _FakeHttpResp(
                {
                    "MediaSources": [
                        {
                            "Id": "ms-ep-1",
                            "MediaStreams": [
                                {"Type": "Video", "Codec": "h264", "Height": 1080, "BitDepth": 8}
                            ],
                        }
                    ]
                }
            )
        if "/Items?Ids=" in url:
            return _FakeHttpResp(
                {
                    "Items": [
                        {
                            "Id": f"ep-{i}",
                            "Type": "Episode",
                            "Name": f"Part {i}",
                            "SeriesName": "Batched Show",
                            "ParentIndexNumber": 1,
                            "IndexNumber": i,
                            "ImageTags": {"Primary": f"tag-{i}"},
                            "MediaSources": [{"Id": f"ms-{i}"}],
                        }
                        for i in range(2, 11)
                    ]
                }
            )
        if "/Items/ep-1" in url or "/Users/" in url and "/Items/ep-1" in url:
            return _FakeHttpResp(
                {
                    "Id": "ep-1",
                    "Type": "Episode",
                    "Name": "Part 1",
                    "SeriesName": "Batched Show",
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                    "MediaSources": [
                        {
                            "Id": "ms-1",
                            "MediaStreams": [
                                {"Type": "Video", "Codec": "h264", "Height": 1080, "BitDepth": 8}
                            ],
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)
    monkeypatch.setattr(jellyfin_receiver, "clear_catalog_cache", lambda reason="": 0)

    class _Req:
        def __init__(self, payload: dict) -> None:
            self.action = "Play"
            self.url = None
            self.start_pos = None
            self.use_ytdlp = True
            self.payload = payload

    controls = {
        k: (lambda *_a, **_kw: {})
        for k in ("stop", "pause", "resume", "seek", "seek_relative", "next", "previous", "set_volume", "mute")
    }
    ui_hooks = {
        "toast": lambda **_kw: None,
        "notification_display_sec": lambda: 3.0,
        "queue_event": lambda *_a, **_kw: None,
        "jellyfin_event": lambda *_a, **_kw: None,
    }

    res = jellyfin_service.handle_command(
        _Req({"ItemIds": [f"ep-{i}" for i in range(1, 11)], "PlayCommand": "PlayNow"}),
        controls=controls,
        ui=ui_hooks,
    )
    assert res["ok"] is True
    assert len(state.QUEUE) == 9
    assert state.QUEUE[0]["title"] == "Batched Show"
    assert state.QUEUE[0]["channel"] == "S01E02 · Part 2"
    assert state.QUEUE[0]["jellyfin_media_source_id"] == "ms-2"
    assert "ep-2/Images/Primary" in state.QUEUE[0]["thumbnail"]
    assert state.QUEUE[0]["url"] == "https://jellyfin.invalid/item/ep-2?mediaSourceId=ms-2"

    batch_gets = [u for m, u in http_log if m == "GET" and "/Items?Ids=" in u]
    assert len(batch_gets) == 1
    assert not any(m == "GET" and f"/Items/ep-{i}" in u for m, u in http_log for i in range(2, 11))
    assert not any("/PlaybackInfo" in u and f"ep-{i}" in u for _m, u in http_log for i in range(2, 11))


def test_custom_jellyfin_periodic_progress_ticker_and_receiver_purity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    # M2: jellyfin_receiver stays pure transport (zero browse_service imports).
    recv_path = Path(__file__).resolve().parent.parent / "app" / "relaytv_app" / "integrations" / "jellyfin_receiver.py"
    recv_tree = ast.parse(recv_path.read_text(encoding="utf-8"))
    for node in ast.walk(recv_tree):
        if isinstance(node, ast.ImportFrom) and node.module and "browse_service" in node.module:
            raise AssertionError("jellyfin_receiver.py must not import browse_service")
        if isinstance(node, ast.ImportFrom):
            assert not any(alias.name == "browse_service" for alias in node.names)
        if isinstance(node, ast.Import):
            assert not any("browse_service" in alias.name for alias in node.names)

    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"enabled": False, "running": False})
    assert jellyfin_receiver.send_progress_once() == {"ok": False, "reason": "disabled"}

    custom_jf = {
        "id": "srv_ticker",
        "name": "Ticker JF",
        "type": "jellyfin",
        "enabled": True,
        "server_url": "http://203.0.113.55:8096",
        "api_key": "tok-ticker",
    }
    monkeypatch.setattr(browse_service, "_find_server_by_id", lambda sid: custom_jf if sid == "srv_ticker" else None)
    now_item = {
        "url": "http://203.0.113.55:8096/Videos/v-1/stream?static=true&api_key=tok-ticker",
        "provider": "jellyfin",
        "title": "Ticker Video",
        "jellyfin_item_id": "v-1",
        "browse_server_id": "srv_ticker",
        "browse_server_type": "jellyfin",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", now_item, raising=False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda _p: {"time-pos": 12.0, "duration": 100.0, "pause": False})

    posted_paths: list[str] = []
    tick_seen = threading.Event()

    def fake_post(url: str, body=None, *, token: str = "", timeout: float = 5.0):
        posted_paths.append(urlparse.urlsplit(url).path)
        if url.endswith("/Sessions/Playing/Progress"):
            tick_seen.set()
        return {}

    monkeypatch.setattr(browse_service, "_custom_jf_post_json", fake_post)
    monkeypatch.setattr(browse_service, "CUSTOM_JF_PROGRESS_INTERVAL_SEC", 0.05)

    try:
        assert (
            browse_service.report_custom_jellyfin_playback_event(
                now_item, "start", {"ItemId": "v-1"}
            )
            is True
        )
        assert tick_seen.wait(timeout=2.0), "periodic custom Jellyfin progress ticker did not fire"
        assert "/Sessions/Playing" in posted_paths
        assert "/Sessions/Playing/Progress" in posted_paths
    finally:
        browse_service.stop_background_workers()


def test_custom_jellyfin_per_device_id_and_single_flight_401_reauth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(device_identity, "device_id", lambda: "dev-pi5-livingroom")
    dev_headers = browse_service._custom_jf_headers("tok-x")
    assert 'DeviceId="relaytv-browse-dev-pi5-livingroom"' in dev_headers["X-Emby-Authorization"]
    assert dev_headers["Authorization"] == dev_headers["X-Emby-Authorization"]

    custom_jf = {
        "id": "srv_singleflight",
        "name": "SF JF",
        "type": "jellyfin",
        "enabled": True,
        "server_url": "http://203.0.113.58:8096",
        "username": "alice",
        "password": "pw",
    }
    with browse_service._CUSTOM_AUTH_LOCK:
        browse_service._CUSTOM_JF_SESSIONS["srv_singleflight"] = {
            "base": "http://203.0.113.58:8096",
            "token": "tok-old",
            "user_id": ALICE_UID,
            "ts": 100.0,
        }

    auth_calls = 0
    auth_lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=2.0)

    def fake_open_custom(req, timeout=5.0):
        nonlocal auth_calls
        url = req.full_url
        tok = req.get_header("X-emby-token") or ""
        if "/Users/AuthenticateByName" in url:
            assert 'DeviceId="relaytv-browse-dev-pi5-livingroom"' in req.get_header("Authorization")
            time.sleep(0.05)
            with auth_lock:
                auth_calls += 1
            return _FakeHttpResp({"AccessToken": "tok-new", "User": {"Id": ALICE_UID}})
        if tok == "tok-old":
            barrier.wait()
            raise urlerror.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
        return _FakeHttpResp({"ok": True, "tok": tok})

    monkeypatch.setattr(browse_service, "_open_custom_jf_request", fake_open_custom)

    results: list[dict] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            res, _b, _t, _u = browse_service._call_custom_jf_with_reauth(
                custom_jf,
                lambda b, t, _u: browse_service._custom_jf_get_json(f"{b}/Ping", token=t),
            )
            results.append(res)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert not errors
    assert results == [{"ok": True, "tok": "tok-new"}, {"ok": True, "tok": "tok-new"}]
    assert auth_calls == 1
