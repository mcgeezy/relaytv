# SPDX-License-Identifier: GPL-3.0-only
import base64
import pytest

from relaytv_app.integrations import plex_auth, plex_service
from relaytv_app.integrations.plex_client import (
    PlexBinaryResponse,
    PlexError,
    PlexStreamResponse,
)


class _CatalogClient:
    def __init__(self) -> None:
        self.calls = []

    def get(self, path, *, query=None, auth=True):
        self.calls.append((path, query, auth))
        if path == "/hubs":
            return {
                "MediaContainer": {
                    "Hub": [
                        {
                            "hubIdentifier": "home.recent",
                            "title": "Recently Added",
                            "more": True,
                            "Metadata": [
                                {
                                    "key": "/library/metadata/10",
                                    "ratingKey": "10",
                                    "type": "movie",
                                    "title": "A Movie",
                                    "year": 2026,
                                    "duration": 7200000,
                                    "viewOffset": 1800000,
                                    "thumb": "/library/metadata/10/thumb/1",
                                    "art": "/library/metadata/10/art/1",
                                },
                                {
                                    "key": "/library/metadata/music",
                                    "type": "album",
                                    "title": "Not video",
                                },
                            ],
                        }
                    ]
                }
            }
        if path == "/library/sections":
            return {
                "MediaContainer": {
                    "Directory": [
                        {"key": "2", "type": "movie", "title": "Movies"},
                        {"key": "3", "type": "show", "title": "Shows"},
                        {"key": "4", "type": "artist", "title": "Music"},
                    ]
                }
            }
        if path == "/library/sections/2/all":
            assert query["X-Plex-Container-Start"] == 0
            assert query["X-Plex-Container-Size"] == 1
            assert query["sort"] == "titleSort:asc"
            return {
                "MediaContainer": {
                    "offset": 0,
                    "totalSize": 2,
                    "Metadata": [
                        {
                            "key": "/library/metadata/10",
                            "type": "movie",
                            "title": "A Movie",
                            "year": 2026,
                            "thumb": "/library/metadata/10/thumb/1",
                        }
                    ],
                }
            }
        if path == "/library/metadata/10":
            return {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "key": "/library/metadata/10",
                            "type": "movie",
                            "title": "A Movie",
                            "summary": "A safe summary.",
                            "year": 2026,
                            "Genre": [{"tag": "Drama"}],
                            "audienceRating": 8.2,
                            "duration": 7200000,
                            "viewOffset": 1800000,
                            "thumb": "/library/metadata/10/thumb/1",
                            "Media": [
                                {
                                    "container": "mp4",
                                    "videoCodec": "h264",
                                    "audioCodec": "aac",
                                    "Part": [
                                        {
                                            "key": "/library/parts/10/file.mp4",
                                            "accessible": True,
                                            "exists": True,
                                            "Stream": [
                                                {
                                                    "id": "101",
                                                    "streamType": 1,
                                                    "codec": "h264",
                                                },
                                                {
                                                    "id": "201",
                                                    "streamType": 2,
                                                    "codec": "aac",
                                                    "language": "English",
                                                    "languageCode": "eng",
                                                    "extendedDisplayTitle": "English (AAC Stereo)",
                                                    "channels": 2,
                                                    "default": True,
                                                },
                                                {
                                                    "id": "202",
                                                    "streamType": 2,
                                                    "codec": "ac3",
                                                    "language": "Spanish",
                                                    "languageCode": "spa",
                                                    "extendedDisplayTitle": "Spanish (AC3 5.1)",
                                                    "channels": 6,
                                                },
                                                {
                                                    "id": "301",
                                                    "streamType": 3,
                                                    "codec": "srt",
                                                    "language": "English",
                                                    "languageCode": "eng",
                                                    "extendedDisplayTitle": "English (SRT)",
                                                },
                                            ],
                                        }
                                    ],
                                },
                                {
                                    "container": "mp4",
                                    "videoResolution": "720",
                                    "height": 720,
                                    "videoCodec": "h264",
                                    "audioCodec": "aac",
                                    "Part": [
                                        {
                                            "key": "/library/parts/10/alternate.mp4",
                                            "accessible": True,
                                            "exists": True,
                                            "Stream": [
                                                {
                                                    "id": "401",
                                                    "streamType": 2,
                                                    "codec": "aac",
                                                    "language": "English",
                                                    "languageCode": "eng",
                                                }
                                            ],
                                        }
                                    ],
                                },
                            ],
                        }
                    ]
                }
            }
        if path == "/library/metadata/20/children":
            return {
                "MediaContainer": {
                    "offset": 0,
                    "totalSize": 1,
                    "Metadata": [
                        {
                            "key": "/library/metadata/21",
                            "type": "season",
                            "title": "Season 1",
                            "parentTitle": "A Show",
                            "index": 1,
                        }
                    ],
                }
            }
        if path == plex_service.TRANSCODE_DECISION_PATH:
            if query.get("directPlay") == 1 and not query.get("maxVideoBitrate"):
                return {"MediaContainer": {"directPlayDecisionCode": 1000}}
            return {
                "MediaContainer": {
                    "directPlayDecisionCode": 3000,
                    "Metadata": [
                        {
                            "Media": [
                                {
                                    "Part": [
                                        {
                                            "decision": "transcode",
                                            "Stream": [
                                                {
                                                    "streamType": 1,
                                                    "decision": "transcode",
                                                },
                                                {
                                                    "streamType": 2,
                                                    "decision": "transcode",
                                                },
                                            ],
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                }
            }
        raise AssertionError((path, query, auth))

    def get_bytes(self, path, *, query=None, auth=True):
        self.calls.append((path, query, auth))
        assert path == "/library/metadata/10/thumb/1"
        assert query["width"] == 1000
        return PlexBinaryResponse(body=b"jpeg-data", content_type="image/jpeg")

    def open_stream(
        self,
        path,
        *,
        range_header="",
        query=None,
        on_close=None,
        allow_incomplete_read=False,
    ):
        self.calls.append((path, range_header, query, True))

        class _Response:
            def __init__(self):
                self.chunks = [b"media", b""]
                self.closed = False

            def read(self, _size):
                return self.chunks.pop(0)

            def close(self):
                self.closed = True

        return PlexStreamResponse(
            status_code=206,
            headers={"Content-Type": "video/mp4", "Content-Range": "bytes 0-4/9"},
            _response=_Response(),
            _on_close=on_close,
            _allow_incomplete_read=allow_incomplete_read,
        )

    def request_no_content(self, method, path, *, query=None, auth=True):
        self.calls.append((method, path, query, auth))


class _Auth:
    def __init__(self) -> None:
        self.client = _CatalogClient()
        self.current = True
        self.session = plex_auth.PlexServerSession(
            client=self.client,
            account_id="account-7",
            machine_id="server-1",
            generation=3,
            reference_key=b"r" * 32,
        )

    def selected_server_session(self):
        return self.session

    def assert_server_session_current(self, session):
        assert session is self.session
        if not self.current:
            raise plex_auth.PlexAuthError(
                "plex_credentials_changed",
                "Plex account or server changed while the request was in progress",
                status_code=409,
            )


@pytest.fixture
def service():
    auth = _Auth()
    return plex_service.PlexCatalogService(auth), auth


def test_home_normalizes_video_and_keeps_upstream_paths_private(service) -> None:
    catalog, _auth = service

    result = catalog.home(limit=10)

    assert result["server"] == "server-1"
    assert result["rows"][0]["title"] == "Recently Added"
    assert len(result["rows"][0]["items"]) == 1
    item = result["rows"][0]["items"][0]
    assert item["title"] == "A Movie"
    assert item["progress"] == 25.0
    assert item["poster_url"].startswith("/plex/artwork/")
    assert "ratingKey" not in repr(result)
    assert "/library/metadata/10" not in repr(result)
    encoded = str(item["id"])
    decoded = base64.urlsafe_b64decode(encoded + ("=" * (-len(encoded) % 4)))
    assert b"/library/metadata/10" not in decoded


def test_library_detail_children_and_artwork_use_scoped_references(service) -> None:
    catalog, _auth = service
    libraries = catalog.libraries()["libraries"]
    assert [(item["title"], item["type"]) for item in libraries] == [
        ("Movies", "movie"),
        ("Shows", "show"),
    ]

    page = catalog.library_items(
        libraries[0]["id"],
        start=0,
        limit=1,
        sort="title",
    )
    assert page["count"] == 2
    assert page["next_start"] == 1
    detail = catalog.item_detail(page["items"][0]["id"])
    assert detail["item"]["summary"] == "A safe summary."
    assert detail["item"]["genres"] == ["Drama"]
    assert [version["label"] for version in detail["item"]["versions"]] == [
        "MP4 · H264",
        "720 · MP4 · H264",
    ]
    assert "/library/parts/" not in repr(detail)

    show_id = catalog._reference(
        _auth.session,
        "item",
        "/library/metadata/20",
        "show",
    )
    children = catalog.children(show_id, start=0, limit=10)
    assert children["items"][0]["type"] == "season"
    assert children["items"][0]["children_available"] is True

    artwork_id = page["items"][0]["poster_url"].removeprefix("/plex/artwork/")
    artwork = catalog.artwork(artwork_id)
    assert artwork.body == b"jpeg-data"
    assert artwork.content_type == "image/jpeg"


def test_reference_tampering_and_account_switch_are_rejected(service) -> None:
    catalog, auth = service
    library_id = catalog.libraries()["libraries"][0]["id"]

    with pytest.raises(PlexError) as tampered:
        catalog.library_items(
            f"{'A' if library_id[0] != 'A' else 'B'}{library_id[1:]}",
            start=0,
            limit=10,
            sort="title",
        )
    assert tampered.value.code == "plex_invalid_reference"

    auth.session = plex_auth.PlexServerSession(
        client=auth.client,
        account_id="account-8",
        machine_id="server-1",
        generation=4,
        reference_key=b"r" * 32,
    )
    with pytest.raises(PlexError) as switched:
        catalog.library_items(
            library_id,
            start=0,
            limit=10,
            sort="title",
        )
    assert switched.value.code == "plex_invalid_reference"


def test_catalog_rejects_results_if_settings_change_during_fetch(service) -> None:
    catalog, auth = service
    original_get = auth.client.get

    def changing_get(path, *, query=None, auth=True):
        result = original_get(path, query=query, auth=auth)
        auth_manager.current = False
        return result

    auth_manager = auth
    auth.client.get = changing_get

    with pytest.raises(PlexError) as exc_info:
        catalog.home()
    assert exc_info.value.code == "plex_credentials_changed"


def test_playback_reference_resolves_to_private_range_stream(service) -> None:
    catalog, auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]

    durable = catalog.durable_item(item_id)
    resolved = catalog.resolve_playback_item(durable)

    assert durable["url"] == "https://plex.invalid/item"
    assert durable["resume_pos"] == 1800.0
    assert resolved["url"].startswith("http://127.0.0.1:8787/plex/stream/")
    assert resolved["plex_stream_mode"] == "direct"
    assert resolved["plex_container"] == "mp4"
    assert "/library/parts/" not in repr(resolved)
    assert "token" not in repr(resolved).lower()

    stream_id = resolved["url"].rsplit("/", 1)[-1]
    stream = catalog.media_stream(stream_id, range_header="bytes=0-4")
    assert b"".join(stream.iter_bytes()) == b"media"
    assert auth.client.calls[-1] == (
        "/library/parts/10/file.mp4",
        "bytes=0-4",
        None,
        True,
    )


def test_forced_transcode_reuses_decision_session_and_cleans_up(
    service,
    monkeypatch,
) -> None:
    catalog, auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "transcode"},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]

    resolved = catalog.resolve_playback_item(
        catalog.durable_item(item_id),
        start_pos=61.25,
    )

    assert resolved["plex_stream_mode"] == "transcode"
    assert "/video/:/transcode/" not in resolved["url"]
    stream_id = resolved["url"].rsplit("/", 1)[-1]
    reference = catalog._resolve(
        auth.session,
        stream_id,
        expected_kind="transcode_stream",
    )
    parsed = plex_service.urllib.parse.urlsplit(reference["path"])
    start_query = dict(plex_service.urllib.parse.parse_qsl(parsed.query))
    decision_call = next(
        call for call in auth.client.calls if call[0] == plex_service.TRANSCODE_DECISION_PATH
    )
    assert parsed.path == plex_service.TRANSCODE_START_PATH
    assert start_query["session"] == decision_call[1]["session"]
    assert start_query["offset"] == "61.25"
    assert start_query["directPlay"] == "0"

    stream = catalog.media_stream(stream_id, range_header="")
    assert stream._allow_incomplete_read is True
    assert b"".join(stream.iter_bytes()) == b"media"
    assert auth.client.calls[-1] == (
        "GET",
        plex_service.TRANSCODE_STOP_PATH,
        {"session": start_query["session"]},
        True,
    )


def test_forced_transcode_ignores_downstream_byte_range(service, monkeypatch) -> None:
    catalog, _auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "transcode"},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id))

    stream = catalog.media_stream(
        resolved["url"].rsplit("/", 1)[-1],
        range_header="bytes=0-4",
    )
    assert b"".join(stream.iter_bytes()) == b"media"
    start_call = next(
        call for call in _auth.client.calls if call[0] == plex_service.TRANSCODE_START_PATH
    )
    assert start_call[1] == ""


def test_transcode_stream_accepts_fresh_equivalent_server_session(
    service,
    monkeypatch,
) -> None:
    catalog, auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "transcode"},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id))
    original = auth.session
    fresh_client = _CatalogClient()

    def fresh_session():
        return plex_auth.PlexServerSession(
            client=fresh_client,
            account_id=original.account_id,
            machine_id=original.machine_id,
            generation=original.generation,
            reference_key=original.reference_key,
        )

    monkeypatch.setattr(auth, "selected_server_session", fresh_session)
    monkeypatch.setattr(auth, "assert_server_session_current", lambda _session: None)

    stream = catalog.media_stream(
        resolved["url"].rsplit("/", 1)[-1],
        range_header="",
    )

    assert b"".join(stream.iter_bytes()) == b"media"


def test_automatic_quality_cap_uses_media_decision_transcode(service, monkeypatch) -> None:
    catalog, auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "auto", "plex_max_bitrate": 4000},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]

    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id))

    assert resolved["plex_stream_mode"] == "transcode"
    decision = next(
        call for call in auth.client.calls if call[0] == plex_service.TRANSCODE_DECISION_PATH
    )
    assert decision[1]["directPlay"] == 1
    assert decision[1]["maxVideoBitrate"] == 4000
    assert "name=video.bitrate&value=4000" in decision[1]["X-Plex-Client-Profile-Extra"]
    assert plex_service.stop_transcode_stream(resolved["url"]) is True


def test_automatic_mode_transcodes_media_outside_runtime_profile(
    service,
    monkeypatch,
) -> None:
    catalog, auth = service
    original_get = auth.client.get

    def av1_media(path, *, query=None, auth=True):
        payload = original_get(path, query=query, auth=auth)
        if path == "/library/metadata/10":
            media = payload["MediaContainer"]["Metadata"][0]["Media"][0]
            media.update({"videoCodec": "av1", "height": 2160})
        return payload

    auth.client.get = av1_media
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "auto"},
    )
    monkeypatch.setattr(
        plex_service.video_profile,
        "get_profile",
        lambda: {
            "decode_profile": "intel_amd64_qsv",
            "av1_allowed": False,
            "display_cap_height": 2160,
        },
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]

    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id))

    assert resolved["plex_stream_mode"] == "transcode"
    decision = next(
        call for call in auth.client.calls if call[0] == plex_service.TRANSCODE_DECISION_PATH
    )
    assert decision[1]["directPlay"] == 0
    assert plex_service.stop_transcode_stream(resolved["url"]) is True


def test_media_decision_preserves_copy_only_remux_result(service) -> None:
    catalog, auth = service
    original_get = auth.client.get

    def remux_decision(path, *, query=None, auth=True):
        if path == plex_service.TRANSCODE_DECISION_PATH:
            return {
                "MediaContainer": {
                    "directPlayDecisionCode": 3000,
                    "Metadata": [
                        {
                            "Media": [
                                {
                                    "Part": [
                                        {
                                            "decision": "copy",
                                            "Stream": [
                                                {
                                                    "streamType": 1,
                                                    "decision": "copy",
                                                },
                                                {
                                                    "streamType": 2,
                                                    "decision": "copy",
                                                },
                                            ],
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                }
            }
        return original_get(path, query=query, auth=auth)

    auth.client.get = remux_decision
    item_id = catalog.home()["rows"][0]["items"][0]["id"]

    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id))

    assert resolved["plex_stream_mode"] == "remux"
    assert plex_service.stop_transcode_stream(resolved["url"]) is True


def test_media_decision_accepts_directplay_part_without_top_level_code(service) -> None:
    catalog, auth = service
    auth.client.get = lambda path, *, query=None, auth=True: {
        "MediaContainer": {"Metadata": [{"Media": [{"Part": [{"decision": "directplay"}]}]}]}
    }

    assert (
        catalog._playback_decision(
            auth.session,
            {"directPlay": 1},
        )
        == "direct"
    )


def test_selected_media_version_is_kept_separate_and_revalidated(service, monkeypatch) -> None:
    # Keep the selected 720p version on the direct stream path on every host.
    monkeypatch.setenv("RELAYTV_DISPLAY_CAP_HEIGHT", "1080")
    catalog, _auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    detail = catalog.item_detail(item_id)["item"]
    second_version = detail["versions"][1]

    durable = catalog.durable_item(item_id, version_id=second_version["id"])
    resolved = catalog.resolve_playback_item(durable)

    assert durable["plex_part_id"] == second_version["id"]
    assert durable["year"] == 2026
    assert durable["plex_video_height"] == 720
    assert resolved["plex_video_height"] == 720
    saved = plex_service.state._persistable_queue_item(durable)
    assert saved["year"] == 2026 and saved["plex_video_height"] == 720
    assert resolved["plex_container"] == "mp4"
    stream_id = resolved["url"].rsplit("/", 1)[-1]
    reference = catalog._resolve(_auth.session, stream_id, expected_kind="stream")
    assert reference["path"] == "/library/parts/10/alternate.mp4"


def test_track_choices_are_opaque_and_drive_plex_conversion(service, monkeypatch) -> None:
    catalog, auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "auto"},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    detail = catalog.item_detail(item_id)["item"]
    version = detail["versions"][0]
    audio = version["audio_tracks"][1]
    subtitle = version["subtitle_tracks"][0]

    durable = catalog.durable_item(
        item_id,
        version_id=version["id"],
        audio_id=audio["id"],
        subtitle_id=subtitle["id"],
    )
    resolved = catalog.resolve_playback_item(durable)

    assert audio == {
        "id": audio["id"],
        "label": "Spanish (AC3 5.1)",
        "language": "Spanish",
        "language_code": "spa",
        "codec": "ac3",
        "channels": 6,
        "default": False,
        "forced": False,
    }
    assert durable["plex_audio_id"] == audio["id"]
    assert durable["plex_subtitle_id"] == subtitle["id"]
    assert resolved["plex_stream_mode"] == "transcode"
    decision = next(
        call for call in auth.client.calls if call[0] == plex_service.TRANSCODE_DECISION_PATH
    )
    assert decision[1]["directPlay"] == 0
    assert decision[1]["audioStreamID"] == "202"
    assert decision[1]["subtitleStreamID"] == "301"
    assert decision[1]["subtitles"] == "burn"
    assert decision[1]["advancedSubtitles"] == "text"
    assert "/library/streams/" not in repr(detail) + repr(durable) + repr(resolved)
    for opaque_id in (audio["id"], subtitle["id"]):
        decoded = base64.urlsafe_b64decode(opaque_id + ("=" * (-len(opaque_id) % 4)))
        assert b"/library/streams/" not in decoded
    assert plex_service.stop_transcode_stream(resolved["url"]) is True


def test_track_choice_is_revalidated_for_selected_media_version(service) -> None:
    catalog, _auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    versions = catalog.item_detail(item_id)["item"]["versions"]

    with pytest.raises(PlexError) as exc_info:
        catalog.durable_item(
            item_id,
            version_id=versions[1]["id"],
            audio_id=versions[0]["audio_tracks"][0]["id"],
        )

    assert exc_info.value.code == "plex_track_unavailable"
    assert exc_info.value.status_code == 409


def test_direct_play_mode_rejects_explicit_track_selection(service, monkeypatch) -> None:
    catalog, _auth = service
    monkeypatch.setattr(
        plex_service.state,
        "get_settings",
        lambda: {"plex_playback_mode": "direct"},
    )
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    version = catalog.item_detail(item_id)["item"]["versions"][0]
    with pytest.raises(PlexError) as exc_info:
        catalog.durable_item(
            item_id,
            audio_id=version["audio_tracks"][1]["id"],
        )

    assert exc_info.value.code == "plex_track_requires_transcode"
    assert exc_info.value.status_code == 400


def test_queued_track_is_rechecked_after_switching_to_direct_mode(
    service,
    monkeypatch,
) -> None:
    catalog, _auth = service
    settings = {"plex_playback_mode": "auto"}
    monkeypatch.setattr(plex_service.state, "get_settings", lambda: settings)
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    version = catalog.item_detail(item_id)["item"]["versions"][0]
    durable = catalog.durable_item(
        item_id,
        subtitle_id=version["subtitle_tracks"][0]["id"],
    )
    settings["plex_playback_mode"] = "direct"

    with pytest.raises(PlexError) as exc_info:
        catalog.resolve_playback_item(durable)

    assert exc_info.value.code == "plex_track_requires_transcode"


def test_playback_actions_use_durable_items_and_explicit_resume(service, monkeypatch) -> None:
    catalog, _auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    calls = []
    monkeypatch.setattr(
        plex_service.playback_service,
        "queue_item_next",
        lambda item: calls.append(("next", item)) or (2, [item]),
    )
    monkeypatch.setattr(
        plex_service.playback_service,
        "play_now",
        lambda item, **kwargs: calls.append(("play", item, kwargs)) or item,
    )

    queued = catalog.action(item_id, "play_next")
    resumed = catalog.action(item_id, "resume")

    assert queued["queue_length"] == 2
    assert calls[0][1]["url"] == "https://plex.invalid/item"
    assert calls[1][2]["start_pos"] == 1800.0
    assert calls[1][2]["use_resolver"] is False
    assert resumed["action"] == "resume"


def test_timeline_reports_milliseconds_from_encrypted_item_reference(service) -> None:
    catalog, auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    now = catalog.durable_item(item_id)

    assert (
        catalog.report_timeline(
            now,
            playback_state="paused",
            position_sec=12.345,
            duration_sec=7200.0,
        )
        is True
    )

    method, path, query, authenticated = auth.client.calls[-1]
    assert (method, path, authenticated) == ("POST", "/:/timeline", True)
    assert query == {
        "ratingKey": "10",
        "key": "/library/metadata/10",
        "identifier": "com.plexapp.plugins.library",
        "state": "paused",
        "time": 12345,
        "duration": 7200000,
    }


def test_newer_timeline_state_retires_a_queued_progress_hint(monkeypatch) -> None:
    pending = []
    sent = []

    class _Thread:
        def __init__(self, *, target, **_kwargs):
            pending.append(target)

        def start(self):
            pass

    monkeypatch.setattr(plex_service.threading, "Thread", _Thread)
    monkeypatch.setattr(
        plex_service.catalog_service,
        "report_timeline",
        lambda _now, **kwargs: sent.append(kwargs["playback_state"]),
    )
    with plex_service._TIMELINE_LOCK:
        plex_service._TIMELINE_LAST.clear()
    now = {
        "provider": "plex",
        "plex_item_id": "opaque-item",
        "history_id": "playback-1",
        "resume_pos": 10.0,
    }

    assert plex_service.emit_timeline_hint(now, playback_state="playing") is True
    assert plex_service.emit_timeline_hint(now, playback_state="stopped") is True
    pending[0]()
    pending[1]()

    assert sent == ["stopped"]


def test_direct_play_rejects_items_without_an_accessible_part(service) -> None:
    catalog, auth = service
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    original_get = auth.client.get

    def without_media(path, *, query=None, auth=True):
        payload = original_get(path, query=query, auth=auth)
        if path == "/library/metadata/10":
            payload["MediaContainer"]["Metadata"][0].pop("Media")
        return payload

    auth.client.get = without_media
    with pytest.raises(PlexError) as exc_info:
        catalog.resolve_playback_item(catalog.durable_item(item_id))
    assert exc_info.value.code == "plex_media_unavailable"


# --- upstream path validation ----------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/library/parts/1/file.mkv",
        "/library/metadata/1?includeGuids=1",
        "/movies/Some..Title/x.mkv",
    ],
)
def test_upstream_paths_the_server_returns_are_accepted(path) -> None:
    assert plex_service._safe_upstream_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "/library/../../etc/passwd",
        "/lib/%2e%2e/x",
        "/a/..%2Fb",
        "//evil.example/x",
        "http://evil.example/x",
        "/x?X-Plex-Token=secret",
    ],
)
def test_upstream_paths_that_leave_the_intended_shape_are_refused(path) -> None:
    """Not reachable through a minted reference, refused regardless.

    Keeping this a whole-path validator means it stays correct if a future
    caller ever hands it a path from somewhere less trusted.
    """
    assert plex_service._safe_upstream_path(path) == ""


# --- transcode reference lifetime -------------------------------------------


class _FakeSession:
    account_id = "a"
    machine_id = "m"
    generation = 1
    reference_key = b"k" * 32


def _entry(created_at: float, *, opened: bool) -> plex_service._TranscodeEntry:
    return plex_service._TranscodeEntry(
        session=_FakeSession(),
        session_id="s",
        created_at=created_at,
        opened=opened,
    )


@pytest.fixture
def transcode_registry():
    with plex_service._TRANSCODE_LOCK:
        original = dict(plex_service._TRANSCODE_SESSIONS)
        plex_service._TRANSCODE_SESSIONS.clear()
    yield plex_service._TRANSCODE_SESSIONS
    with plex_service._TRANSCODE_LOCK:
        plex_service._TRANSCODE_SESSIONS.clear()
        plex_service._TRANSCODE_SESSIONS.update(original)


def test_a_reference_that_was_never_opened_is_reclaimed(transcode_registry) -> None:
    """A play that resolves an item and then fails leaves the entry behind.

    Without a sweep it holds a server session until the process exits.
    """
    now = 10_000.0
    transcode_registry["abandoned"] = _entry(
        now - plex_service.TRANSCODE_UNOPENED_TTL_SEC - 1, opened=False
    )

    with plex_service._TRANSCODE_LOCK:
        dropped = plex_service._sweep_unopened_transcodes_locked(now)

    assert dropped == ["abandoned"]
    assert "abandoned" not in transcode_registry


def test_a_long_running_stream_is_never_swept(transcode_registry) -> None:
    """An opened reference belongs to a live stream, however long it runs."""
    now = 10_000.0
    transcode_registry["playing"] = _entry(now - 60 * 60 * 6, opened=True)

    with plex_service._TRANSCODE_LOCK:
        dropped = plex_service._sweep_unopened_transcodes_locked(now)

    assert dropped == []
    assert "playing" in transcode_registry


def test_a_reference_still_within_its_grace_period_survives(transcode_registry) -> None:
    now = 10_000.0
    transcode_registry["starting"] = _entry(now - 1, opened=False)

    with plex_service._TRANSCODE_LOCK:
        dropped = plex_service._sweep_unopened_transcodes_locked(now)

    assert dropped == []
    assert "starting" in transcode_registry


# --- timeline reporting on replacement --------------------------------------


@pytest.fixture
def timeline_registry():
    with plex_service._TIMELINE_LOCK:
        original = dict(plex_service._TIMELINE_LAST)
        plex_service._TIMELINE_LAST.clear()
    yield
    with plex_service._TIMELINE_LOCK:
        plex_service._TIMELINE_LAST.clear()
        plex_service._TIMELINE_LAST.update(original)


def _plex_now(item_id: str = "i1") -> dict:
    return {"provider": "plex", "plex_item_id": item_id, "history_id": "h1"}


def test_a_repeat_stopped_report_is_dropped(monkeypatch, timeline_registry) -> None:
    """Several paths can end an item; only the first one has news.

    Being idempotent means play_item can report the outgoing item stopped
    without having to know whether auto-advance already did.
    """
    sent: list[str] = []
    monkeypatch.setattr(
        plex_service.catalog_service,
        "report_timeline",
        lambda now, **kw: sent.append(kw["playback_state"]),
    )

    first = plex_service.emit_timeline_hint(_plex_now(), playback_state="stopped")
    second = plex_service.emit_timeline_hint(_plex_now(), playback_state="stopped")

    assert first is True
    assert second is False


def test_a_stop_after_playing_still_reports(monkeypatch, timeline_registry) -> None:
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", lambda now, **kw: None)

    assert plex_service.emit_timeline_hint(_plex_now(), playback_state="playing") is True
    assert plex_service.emit_timeline_hint(_plex_now(), playback_state="stopped") is True


def test_each_item_is_tracked_separately(monkeypatch, timeline_registry) -> None:
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", lambda now, **kw: None)

    assert plex_service.emit_timeline_hint(_plex_now("a"), playback_state="stopped") is True
    assert plex_service.emit_timeline_hint(_plex_now("b"), playback_state="stopped") is True


# --- paging strides by what the server returned -----------------------------


def test_the_next_page_starts_after_every_record_the_server_sent(service, monkeypatch) -> None:
    """A record the normalizer drops must not shorten the stride.

    Advancing by the surviving count made the next request overlap this page,
    so "Load more" repeated rows — and a page whose every record was dropped
    returned the same cursor it was given, so it never advanced at all.
    """
    catalog, _auth = service
    library_id = catalog.libraries()["libraries"][0]["id"]

    kept = catalog.library_items(library_id, start=0, limit=1, sort="title")
    assert len(kept["items"]) == 1
    assert kept["next_start"] == 1

    monkeypatch.setattr(catalog, "_item", lambda session, raw: None)
    dropped = catalog.library_items(library_id, start=0, limit=1, sort="title")

    assert dropped["items"] == []
    # The server still sent a record, so the cursor moves past it.
    assert dropped["next_start"] == 1


@pytest.mark.parametrize("retire_during_resolve", [False, True])
def test_supervisor_resolves_fresh_plex_conversion(
    service, stalled_qt_playback, monkeypatch, retire_during_resolve
):
    import threading
    from relaytv_app import playback_service, player, state, x11_overlay

    catalog, auth = service
    monkeypatch.setattr(state, "get_settings", lambda: {"plex_playback_mode": "transcode"})
    monkeypatch.setattr(plex_service, "catalog_service", catalog)
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    resolved = catalog.resolve_playback_item(catalog.durable_item(item_id), start_pos=60.0)
    stalled_qt_playback.update(resolved)
    stalled_qt_playback["stream"] = resolved["url"]
    stalled_qt_playback["_resolved_stream"] = resolved["url"]
    old_id = resolved["url"].rsplit("/", 1)[-1]
    response = catalog.media_stream(old_id, range_header="")
    entered, release = threading.Event(), threading.Event()
    prepared, opened, starts, results, errors = [], [], [], [], []
    resolve = catalog.resolve_playback_item

    def blocked_resolve(item, *, start_pos=None):
        fresh = resolve(item, start_pos=start_pos)
        prepared.append(fresh["url"].rsplit("/", 1)[-1])
        entered.set()
        assert release.wait(5)
        return fresh

    def spawn(stream, **kwargs):
        starts.append(kwargs.get("start_pos"))
        opened.append(catalog.media_stream(stream.rsplit("/", 1)[-1], range_header=""))

    def recover():
        try:
            results.append(player._qt_shell_supervisor_tick(now_mono=112.0))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(catalog, "resolve_playback_item", blocked_resolve)
    # Exercise real start_mpv -> stop_mpv; replace only the process boundary.
    monkeypatch.setattr(player, "_stop_qt_shell", response.close)
    monkeypatch.setattr(player, "_start_qt_shell", spawn)
    monkeypatch.setattr(player, "stop_splash_screen", lambda: None)
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player, "wait_for_ipc_ready", lambda **kw: True)
    monkeypatch.setattr(player, "_apply_startup_mpv_runtime_settings", lambda *a: None)
    monkeypatch.setattr(player, "_recover_audio_output_if_needed", lambda *a: None)
    monkeypatch.setattr(player, "MPV_PROC", None)
    monkeypatch.setattr(x11_overlay, "stop_overlay", lambda: None)
    assert player._qt_shell_supervisor_tick(now_mono=100.0) is False
    worker = threading.Thread(target=recover, daemon=True)
    worker.start()
    try:
        assert entered.wait(5), "fresh conversion must be prepared before recovery starts"
        if retire_during_resolve:
            monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
            monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
            monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)
            monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: True)
            playback_service.stop_current()
    finally:
        release.set()
        worker.join(5)
    try:
        assert not worker.is_alive()
        assert errors == []
        assert prepared and prepared[0] != old_id
        if retire_during_resolve:
            assert results == [False]
            assert opened == []
            assert state.SESSION_STATE == "closed"
            assert prepared[0] not in plex_service._TRANSCODE_SESSIONS
            assert old_id in plex_service._TRANSCODE_SESSIONS
        else:
            assert results == [True]
            assert len(opened) == 1
            assert starts == [None], "PMS applied the offset; mpv must not seek it again"
            assert old_id not in plex_service._TRANSCODE_SESSIONS
            assert state.NOW_PLAYING["stream"].endswith(prepared[0])
            assert state.NOW_PLAYING["resume_pos"] == 120.0
            assert state.NOW_PLAYING["_playback_started_pos"] == 120.0
            assert "_resolved_stream" not in state.NOW_PLAYING
            reference = catalog._resolve(
                auth.session, prepared[0], expected_kind="transcode_stream"
            )
            query = dict(
                plex_service.urllib.parse.parse_qsl(
                    plex_service.urllib.parse.urlsplit(reference["path"]).query
                )
            )
            assert query["offset"] == "120.0"
    finally:
        response.close()
        for stream in opened:
            stream.close()
        for stream_id in prepared:
            plex_service.stop_transcode_stream(stream_id)


@pytest.mark.parametrize("phase", ["resolve", "start"])
@pytest.mark.parametrize(
    "endpoint, initial_paused",
    [
        ("/pause", False),
        ("/resume", True),
        ("/toggle_pause", False),
        ("/toggle_pause", True),
        ("/playback/play", False),
        ("/playback/play", True),
        ("/playback/toggle", False),
        ("/playback/toggle", True),
    ],
)
def test_pause_commands_survive_plex_recovery(
    service, stalled_qt_playback, monkeypatch, phase, endpoint, initial_paused
):
    import threading
    from fastapi.testclient import TestClient
    from relaytv_app import playback_service, player, state
    from relaytv_app.main import create_app

    catalog, _auth = service
    monkeypatch.setattr(plex_service, "catalog_service", catalog)
    monkeypatch.setattr(state, "get_settings", lambda: {"plex_playback_mode": "transcode"})
    item_id = catalog.home()["rows"][0]["items"][0]["id"]
    now = catalog.resolve_playback_item(catalog.durable_item(item_id), start_pos=60.0)
    stalled_qt_playback.update(now)
    stalled_qt_playback["stream"] = now["url"]
    monkeypatch.setattr(state, "SESSION_STATE", "paused" if initial_paused else "playing")
    runtime = {"pause": initial_paused}
    monkeypatch.setattr(
        player, "mpv_get", lambda prop: 120.0 if prop == "time-pos" else runtime.get(prop)
    )
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)

    def set_property(prop, value):
        runtime[prop] = value
        return {"error": "success"}

    monkeypatch.setattr(player, "mpv_set_result", set_property)
    entered, release, requested, done = (threading.Event() for _ in range(4))
    prepared, results, responses, errors = [], [], [], []
    resolve = catalog.resolve_playback_item
    set_paused = playback_service.set_paused

    def slow_resolve(item, *, start_pos=None):
        fresh = resolve(item, start_pos=start_pos)
        prepared.append(fresh["url"])
        if phase == "resolve":
            entered.set()
            assert release.wait(5)
        return fresh

    def start(*a, **kw):
        if phase == "start":
            entered.set()
            assert release.wait(5)
        runtime["pause"] = False  # A new libmpv runtime starts unpaused.

    def command(*a, **kw):
        requested.set()
        return set_paused(*a, **kw)

    def recover():
        try:
            results.append(player._restart_active_qt_shell_playback("active_audio_without_video"))
        except BaseException as exc:
            errors.append(exc)

    def send():
        try:
            responses.append(TestClient(create_app(testing=True)).post(endpoint))
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    monkeypatch.setattr(catalog, "resolve_playback_item", slow_resolve)
    monkeypatch.setattr(player, "start_mpv", start)
    monkeypatch.setattr(playback_service, "set_paused", command)
    recovery = threading.Thread(target=recover, daemon=True)
    request = threading.Thread(target=send, daemon=True)
    recovery.start()
    try:
        assert entered.wait(5), "recovery must be in flight"
        request.start()
        assert requested.wait(5), "the real HTTP pause command must reach the service"
        if phase == "resolve":
            assert done.wait(5), "pause commands must remain available during resolution"
        else:
            assert not done.wait(0.1), "pause command bypassed the in-flight restart"
    finally:
        release.set()
        recovery.join(5)
        if request.ident is not None:
            request.join(5)
        plex_service.stop_transcode_stream(now["url"])
        for stream in prepared:
            plex_service.stop_transcode_stream(stream)
    assert not recovery.is_alive() and not request.is_alive()
    assert errors == []
    assert results == [True]
    assert len(responses) == 1 and responses[0].status_code == 200
    target = not initial_paused
    assert responses[0].json()["paused"] is target
    assert runtime["pause"] is target
    assert state.SESSION_STATE == ("paused" if target else "playing")


def test_replacing_plex_item_flushes_outgoing_stop_before_loading_new_stream(
    service,
    monkeypatch,
) -> None:
    from relaytv_app import player, state

    catalog, _auth = service
    events: list[tuple[str, str]] = []
    outgoing = {
        "provider": "plex",
        "plex_item_id": "plex-item-old",
        "history_id": "hist-old",
        "url": "http://127.0.0.1:8787/plex/stream/old",
        "stream": "http://127.0.0.1:8787/plex/stream/old",
        "title": "Old Movie",
        "resume_pos": 14.0,
        "duration_sec": 6000.0,
    }
    incoming = {
        "provider": "plex",
        "plex_item_id": "plex-item-new",
        "url": "http://127.0.0.1:8787/plex/stream/new",
        "title": "New 4K Movie",
        "duration_sec": 5400.0,
    }

    def fake_report_timeline(now, *, playback_state, position_sec=None, duration_sec=None):
        events.append(("timeline", f"{now.get('plex_item_id')}:{playback_state}"))
        return True

    def fake_load(*_args, **_kwargs):
        events.append(("load", "plex-item-new"))
        return True

    monkeypatch.setattr(state, "NOW_PLAYING", dict(outgoing))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        plex_service.catalog_service, "resolve_playback_item", lambda item, start_pos=None: dict(item)
    )
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", fake_report_timeline)
    monkeypatch.setattr(plex_service, "stop_transcode_for_now", lambda now: events.append(("stop_tc", str(now.get("plex_item_id") or ""))))
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", fake_load)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda *a, **kw: None)
    monkeypatch.setattr(player, "note_playback_started", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(state, "update_session", lambda *a, **kw: None)
    monkeypatch.setattr(state, "persist_session", lambda *a, **kw: None)

    player.play_item(incoming, use_resolver=False, cec=False, clear_queue=True, mode="plex_play")

    assert ("timeline", "plex-item-old:stopped") in events
    assert ("load", "plex-item-new") in events
    assert events.index(("timeline", "plex-item-old:stopped")) < events.index(("load", "plex-item-new"))
    assert events.count(("timeline", "plex-item-old:stopped")) == 1


def test_sync_timeline_hint_drains_inflight_async_stop(service, monkeypatch) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_report(now, *, playback_state, position_sec=None, duration_sec=None):
        started.set()
        release.wait(5)
        finished.set()
        return True

    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", slow_report)
    now = {
        "provider": "plex",
        "plex_item_id": "plex-drain-1",
        "history_id": "hist-drain-1",
        "resume_pos": 10.0,
        "duration_sec": 3600.0,
    }
    assert plex_service.emit_timeline_hint(now, playback_state="stopped") is True
    assert started.wait(5)

    drain_done = threading.Event()

    def drain_caller():
        plex_service.emit_timeline_hint(now, playback_state="stopped", sync=True)
        drain_done.set()

    t = threading.Thread(target=drain_caller, daemon=True)
    t.start()
    try:
        assert not drain_done.wait(0.1), "sync=True returned while async stop was still in flight"
        release.set()
        assert drain_done.wait(5)
        assert finished.is_set()
    finally:
        release.set()
        t.join(5)


def test_flush_pending_timelines_waits_for_queued_worker_before_send_lock(
    service, monkeypatch
) -> None:
    import threading

    worker_created = threading.Event()
    allow_worker = threading.Event()
    worker_ran = threading.Event()
    orig_thread = plex_service.threading.Thread

    class _DelayedThread(orig_thread):
        def __init__(self, *args, target=None, **kwargs):
            def _wrapped():
                worker_created.set()
                allow_worker.wait(5)
                if target is not None:
                    target()

            super().__init__(*args, target=_wrapped, **kwargs)

    def record_report(now, *, playback_state, position_sec=None, duration_sec=None):
        worker_ran.set()
        return True

    monkeypatch.setattr(plex_service.threading, "Thread", _DelayedThread)
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", record_report)

    now = {
        "provider": "plex",
        "plex_item_id": "plex-queued-1",
        "history_id": "hist-queued-1",
        "resume_pos": 15.0,
        "duration_sec": 3600.0,
    }
    assert plex_service.emit_timeline_hint(now, playback_state="stopped") is True
    assert worker_created.wait(5)

    # Even though the queued worker has NOT yet acquired _TIMELINE_SEND_LOCK,
    # flush_pending_timelines() must still block until it completes.
    flush_done = threading.Event()

    def _run_flush():
        plex_service.emit_timeline_hint(now, playback_state="stopped", sync=True)
        plex_service.flush_pending_timelines(timeout=5.0)
        flush_done.set()

    flusher = orig_thread(target=_run_flush, daemon=True)
    flusher.start()
    try:
        assert not flush_done.wait(0.12), "flush returned before queued worker acquired send lock"
        assert not worker_ran.is_set()
        allow_worker.set()
        assert flush_done.wait(5)
        assert worker_ran.is_set()
    finally:
        allow_worker.set()
        flusher.join(5)


def test_flush_pending_timelines_retires_stale_worker_on_timeout(
    service, monkeypatch
) -> None:
    import threading

    worker_created = threading.Event()
    allow_worker = threading.Event()
    worker_exited = threading.Event()
    reported: list[str] = []
    orig_thread = plex_service.threading.Thread

    class _StalledThread(orig_thread):
        def __init__(self, *args, target=None, **kwargs):
            def _wrapped():
                worker_created.set()
                allow_worker.wait(5)
                try:
                    if target is not None:
                        target()
                finally:
                    worker_exited.set()

            super().__init__(*args, target=_wrapped, **kwargs)

    monkeypatch.setattr(plex_service.threading, "Thread", _StalledThread)
    monkeypatch.setattr(
        plex_service.catalog_service,
        "report_timeline",
        lambda now, *, playback_state, **kw: reported.append(f"{now.get('plex_item_id')}:{playback_state}") or True,
    )

    now = {
        "provider": "plex",
        "plex_item_id": "plex-timeout-1",
        "history_id": "hist-timeout-1",
        "resume_pos": 25.0,
        "duration_sec": 3600.0,
    }
    assert plex_service.emit_timeline_hint(now, playback_state="stopped") is True
    assert worker_created.wait(5)

    try:
        assert plex_service.flush_pending_timelines(timeout=0.05) is False
        allow_worker.set()
        assert worker_exited.wait(5)
        # The timed-out worker was retired atomically so it cannot fire after load B.
        assert reported == []
    finally:
        allow_worker.set()


@pytest.mark.parametrize("active_plex", [True, False])
def test_play_item_blocks_replacement_when_inflight_plex_stop_fails_to_drain(
    service, monkeypatch, active_plex, timeline_registry
) -> None:
    import threading
    from fastapi import HTTPException
    from relaytv_app import player, state

    in_report = threading.Event()
    release_report = threading.Event()
    loads: list[str] = []
    stopped_prepared: list[str] = []

    def stuck_report(now, *, playback_state, position_sec=None, duration_sec=None):
        in_report.set()
        release_report.wait(5)
        return True

    outgoing = {
        "provider": "plex",
        "plex_item_id": "plex-stuck-old",
        "history_id": "hist-stuck-old",
        "url": "http://127.0.0.1:8787/plex/stream/old",
        "stream": "http://127.0.0.1:8787/plex/stream/old",
        "title": "Old",
    }
    incoming = {
        "provider": "plex",
        "plex_item_id": "plex-stuck-new",
        "url": "http://127.0.0.1:8787/plex/stream/new",
        "title": "New",
    }
    active = outgoing if active_plex else {"provider": "youtube", "title": "Still playing"}
    monkeypatch.setattr(state, "NOW_PLAYING", dict(active))
    monkeypatch.setattr(player, "_PLAYBACK_LOAD_STARTED_INTENT", 10)
    monkeypatch.setattr(player, "_PLAYBACK_PUBLISHED_INTENT", 10)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: loads.append("stopped"))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", stuck_report)
    monkeypatch.setattr(
        plex_service.catalog_service, "resolve_playback_item", lambda item, start_pos=None: dict(item)
    )
    monkeypatch.setattr(
        plex_service,
        "stop_transcode_stream",
        lambda url: stopped_prepared.append(str(url)) or True,
    )
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player, "_load_stream_in_existing_mpv", lambda *a, **kw: loads.append("loaded") or True
    )
    monkeypatch.setattr(player, "start_mpv", lambda *a, **kw: loads.append("started"))

    # Use a short timeout so the test runs fast while driving the real send-lock stall.
    orig_emit = plex_service.emit_timeline_hint
    orig_flush = plex_service.flush_pending_timelines
    monkeypatch.setattr(
        plex_service,
        "emit_timeline_hint",
        lambda now, **kw: orig_emit(now, **{**kw, "sync_timeout": 0.05}),
    )
    monkeypatch.setattr(
        plex_service,
        "flush_pending_timelines",
        lambda timeout=5.0: orig_flush(timeout=0.05),
    )

    # Start an async stop for A and wait until it ALREADY holds _TIMELINE_SEND_LOCK.
    assert orig_emit(outgoing, playback_state="stopped") is True
    assert in_report.wait(5)
    try:
        with pytest.raises(HTTPException) as exc_info:
            player.play_item(
                incoming, use_resolver=False, cec=False, clear_queue=True, mode="plex_play"
            )
        assert exc_info.value.status_code == 503
        assert loads == []
        assert state.NOW_PLAYING == active
        assert state.SESSION_STATE == "playing"
        assert not player.has_uncommitted_playback_load()
        assert incoming["url"] in stopped_prepared
    finally:
        release_report.set()
        orig_flush(timeout=5.0)


def test_play_item_allows_replacement_after_completed_plex_timeline_error(
    service, monkeypatch
) -> None:
    from relaytv_app import player, state

    loads: list[str] = []
    outgoing = {
        "provider": "plex",
        "plex_item_id": "plex-404-old",
        "history_id": "hist-404-old",
        "url": "http://127.0.0.1:8787/plex/stream/old",
        "stream": "http://127.0.0.1:8787/plex/stream/old",
        "title": "Old",
    }
    incoming = {
        "provider": "plex",
        "plex_item_id": "plex-404-new",
        "url": "http://127.0.0.1:8787/plex/stream/new",
        "title": "New",
    }

    def fail_404(now, *, playback_state, position_sec=None, duration_sec=None):
        raise plex_service.PlexError("plex_not_found", "404", status_code=404)

    monkeypatch.setattr(state, "NOW_PLAYING", dict(outgoing))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline", fail_404)
    monkeypatch.setattr(
        plex_service.catalog_service, "resolve_playback_item", lambda item, start_pos=None: dict(item)
    )
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player, "_load_stream_in_existing_mpv", lambda *a, **kw: loads.append("loaded") or True
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda *a, **kw: None)
    monkeypatch.setattr(player, "note_playback_started", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(state, "update_session", lambda *a, **kw: None)
    monkeypatch.setattr(state, "persist_session", lambda *a, **kw: None)

    result = player.play_item(
        incoming, use_resolver=False, cec=False, clear_queue=True, mode="plex_play"
    )
    assert loads == ["loaded"]
    assert result["plex_item_id"] == "plex-404-new"


def test_play_item_aborts_if_superseded_during_sync_plex_teardown(service, monkeypatch) -> None:
    from relaytv_app import player, state

    monkeypatch.setattr(player, "_PLAYBACK_LOAD_STARTED_INTENT", None)
    monkeypatch.setattr(player, "_PLAYBACK_PUBLISHED_INTENT", None)
    loads: list[str] = []
    outgoing = {
        "provider": "plex",
        "plex_item_id": "plex-old",
        "url": "http://127.0.0.1:8787/plex/stream/old",
        "stream": "http://127.0.0.1:8787/plex/stream/old",
        "title": "Old",
    }
    incoming = {
        "provider": "plex",
        "plex_item_id": "plex-new",
        "url": "http://127.0.0.1:8787/plex/stream/new",
        "title": "New",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(outgoing))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        plex_service.catalog_service, "resolve_playback_item", lambda item, start_pos=None: dict(item)
    )
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)

    def retire_during_teardown(now, playback_state, **kw):
        player.retire_playback_intents("stop_during_plex_flush")

    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", retire_during_teardown)
    monkeypatch.setattr(
        player, "_load_stream_in_existing_mpv", lambda *a, **kw: loads.append("loaded") or True
    )
    monkeypatch.setattr(player, "start_mpv", lambda *a, **kw: loads.append("started"))

    player.play_item(incoming, use_resolver=False, cec=False, clear_queue=True, mode="plex_play")
    assert loads == []
    assert not player.has_uncommitted_playback_load()


def test_plex_conversion_without_library_duration_derives_absolute_duration_for_seek(
    monkeypatch,
) -> None:
    from relaytv_app import player, state

    now = {
        "provider": "plex",
        "plex_item_id": "plex-nodur-1",
        "plex_stream_mode": "transcode",
        "url": "http://127.0.0.1:8787/plex/stream/nodur",
        "stream": "http://127.0.0.1:8787/plex/stream/nodur",
        "_playback_started_pos": 2400.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    assert player._project_plex_conversion_property("time-pos", 30.0) == 2430.0
    # Remainder 1200s from offset 2400s -> absolute duration 3600s, never clamping seek 2460s to 1200s.
    assert player._project_plex_conversion_property("duration", 1200.0) == 3600.0
    assert player._project_plex_conversion_property("duration", None) is None


def test_plex_conversion_preserves_library_duration_and_projects_status(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from relaytv_app import player, state
    from relaytv_app.main import create_app

    now = {
        "provider": "plex",
        "plex_item_id": "plex-dur-1",
        "plex_stream_mode": "transcode",
        "url": "http://127.0.0.1:8787/plex/stream/dur",
        "stream": "http://127.0.0.1:8787/plex/stream/dur",
        "duration_sec": 3600.0,
        "_playback_started_pos": 2400.0,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    assert player._project_plex_conversion_property("time-pos", 30.0) == 2430.0
    assert player._project_plex_conversion_property("duration", 1200.0) == 3600.0
    assert player._project_plex_conversion_property("duration", None) == 3600.0
    projected = player._project_plex_conversion_properties({"time-pos": 30.0, "duration": 1200.0})
    assert projected == {"time-pos": 2430.0, "duration": 3600.0}

    # Both HTTP status routes must project position and known library duration
    # even when Qt runtime omits duration (None).
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda _keys: {"pause": False})
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **kw: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "mpv_runtime_playback_active": True,
            "mpv_runtime_stream_loaded": True,
            "mpv_runtime_playback_started": True,
            "mpv_runtime_paused": False,
            "mpv_runtime_time_pos": 30.0,
            "mpv_runtime_duration": None,
            "mpv_runtime_volume": 80.0,
            "mpv_runtime_mute": False,
        },
    )
    import importlib

    status_routes = importlib.import_module("relaytv_app.routes.status")

    monkeypatch.setattr(
        status_routes,
        "_runtime_capabilities",
        lambda **_kw: {
            "native_qt_mpv_runtime_paused": False,
            "native_qt_mpv_runtime_time_pos": 30.0,
            "native_qt_mpv_runtime_duration": None,
        },
    )
    client = TestClient(create_app(testing=True))
    fast_resp = client.get("/playback/state")
    assert fast_resp.status_code == 200
    fast_body = fast_resp.json()
    assert fast_body["position"] == 2430.0
    assert fast_body["duration"] == 3600.0

    status_resp = client.get("/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["position"] == 2430.0
    assert status_body["duration"] == 3600.0

    # Tracker tick with mpv's remainder duration (1200s) must NOT clobber 3600s,
    # and when initial duration_sec is missing with _playback_started_pos > 0 it
    # must NOT persist the conversion remainder as the authoritative duration.
    recorded: list[dict] = []
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda _props: False)
    monkeypatch.setattr(player, "_telemetry_matches_active_playback_path", lambda _p, _n: True)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda: None)
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(
        state,
        "update_session",
        lambda **kw: recorded.append(dict(kw.get("now_playing") or {})),
    )
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda _keys: {
            "path": now["stream"],
            "time-pos": 2430.0,
            "duration": 1200.0,
            "pause": False,
        },
    )
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    player._session_tracker_tick()
    assert recorded and recorded[-1]["duration_sec"] == 3600.0

    no_dur_now = dict(now)
    no_dur_now.pop("duration_sec", None)
    monkeypatch.setattr(state, "NOW_PLAYING", no_dur_now)
    player._session_tracker_tick()
    assert "duration_sec" not in recorded[-1]


def test_plex_home_stops_at_valid_limit_per_hub(service, monkeypatch):
    catalog, auth = service
    normalized = []
    item = catalog._item

    def counted(session, raw):
        normalized.append(raw["type"])
        return item(session, raw)

    def hubs(path, *, query):
        assert path == "/hubs"
        assert "count" not in query
        video = {"type": "movie", "key": "/library/metadata/1", "title": "Movie"}
        hub = {"Metadata": [None, {"type": "album"}, video, video], "more": True}
        return {"MediaContainer": {"Hub": [hub, hub]}}

    monkeypatch.setattr(catalog, "_item", counted)
    monkeypatch.setattr(auth.client, "get", hubs)
    rows = catalog.home(limit=1)["rows"]
    assert len(rows) == 2
    assert all(len(row["items"]) == 1 and row["more"] for row in rows)
    assert normalized == ["album", "movie", "album", "movie"]


def test_plex_reference_reuses_cipher_but_not_nonce_or_wrong_key(service, monkeypatch):
    from dataclasses import replace

    catalog, auth = service
    cipher = plex_service.AESGCMSIV
    keys = []

    def counted(key):
        keys.append(key)
        return cipher(key)

    monkeypatch.setattr(plex_service, "AESGCMSIV", counted)
    session = replace(auth.session, reference_key=cipher.generate_key(bit_length=256))
    path = "/library/metadata/1"
    first = catalog._reference(session, "item", path, "movie")
    second = catalog._reference(session, "item", path, "movie")
    assert first != second
    assert catalog._resolve(session, first, expected_kind="item")["path"] == path
    assert keys == [session.reference_key]
    for other in (auth.session, replace(session, machine_id="other"), replace(session, account_id="other")):
        with pytest.raises(PlexError) as error:
            catalog._resolve(other, second, expected_kind="item")
        assert error.value.code == "plex_invalid_reference"


def test_artwork_reference_limit_matches_resolver(service, monkeypatch):
    catalog, auth = service
    path = "/library/metadata/10/thumb/1"
    assert catalog._asset_url(auth.session, path + "a" * plex_service.MAX_REFERENCE_LENGTH) == ""
    ref = catalog._reference(auth.session, "asset", path, "image")
    monkeypatch.setattr(plex_service, "MAX_REFERENCE_LENGTH", len(ref))
    minted = catalog._asset_url(auth.session, path).removeprefix("/plex/artwork/")
    assert len(minted) == len(ref)
    assert catalog._resolve(auth.session, minted, expected_kind="asset")["path"] == path
    assert catalog._asset_url(auth.session, path + "a") == ""
