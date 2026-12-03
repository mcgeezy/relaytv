# SPDX-License-Identifier: GPL-3.0-only
"""Tests for versioned persisted state envelopes, migrations, and recovery guards."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from relaytv_app import state, state_schema, upload_store


@pytest.fixture
def isolated_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json", raising=False)
    monkeypatch.setattr(state, "HISTORY_STATE_FILE", "history.json", raising=False)
    monkeypatch.setattr(state, "SESSION_STATE_FILE", "session.json", raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue(), raising=False)
    monkeypatch.setattr(state, "HISTORY", [], raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", None, raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None, raising=False)
    monkeypatch.setattr(state, "SETTINGS", {}, raising=False)
    # Clear env vars that could otherwise mask disk-loaded defaults.
    for env_key in (
        "RELAYTV_JELLYFIN_API_KEY",
        "RELAYTV_JELLYFIN_USERNAME",
        "RELAYTV_JELLYFIN_PASSWORD",
        "RELAYTV_SEERR_ENABLED",
        "RELAYTV_SEERR_REQUEST_MODE",
        "RELAYTV_SEERR_SHARED_REQUESTS_ENABLED",
    ):
        monkeypatch.delenv(env_key, raising=False)
    state.reset_persistence_health_for_tests()
    yield tmp_path
    state.reset_persistence_health_for_tests()


@pytest.fixture
def isolated_uploads_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(root), raising=False)
    upload_store.reset_forward_backup_cache_for_tests()
    yield root
    upload_store.reset_forward_backup_cache_for_tests()


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


# --- Migration table registration & first-boot cleanliness -------------------


def test_migration_table_registers_all_v0_to_v1_migrators() -> None:
    assert state_schema.MIGRATION_TABLE["queue"][0] is state_schema.migrate_queue_v0_to_v1
    assert state_schema.MIGRATION_TABLE["history"][0] is state_schema.migrate_history_v0_to_v1
    assert state_schema.MIGRATION_TABLE["session"][0] is state_schema.migrate_session_v0_to_v1
    assert state_schema.MIGRATION_TABLE["settings"][0] is state_schema.migrate_settings_v0_to_v1
    assert (
        state_schema.MIGRATION_TABLE["upload_meta"][0]
        is state_schema.migrate_upload_meta_v0_to_v1
    )
    assert (
        state_schema.MIGRATION_TABLE["upload_session"][0]
        is state_schema.migrate_upload_session_v0_to_v1
    )


def test_first_boot_missing_files_produce_no_warnings_or_quarantines(
    isolated_state_dir: Path,
) -> None:
    state.load_state_from_disk()

    assert state.persistence_health() == {"ok": True, "failing": {}}
    assert list(isolated_state_dir.iterdir()) == []


# --- v0 -> v1 round-trips for queue, history, session, settings --------------


@pytest.mark.parametrize("legacy_shape", ["bare_list", "legacy_dict"])
def test_queue_v0_round_trips_to_v1_preserving_sentinels_ids_and_resolved_cache(
    isolated_state_dir: Path,
    legacy_shape: str,
) -> None:
    qid_iptv = "0123456789abcdef0123456789abcdef"
    qid_plex = "fedcba9876543210fedcba9876543210"
    qid_yt = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    items = [
        {
            "url": "https://iptv.invalid/src-1/chan-9",
            "title": "World News HD",
            "provider": "iptv",
            "iptv_source_id": "src-1",
            "iptv_channel_id": "chan-9",
            "_relaytv_queue_id": qid_iptv,
        },
        {
            "url": "https://plex.invalid/item",
            "title": "Space Movie",
            "provider": "plex",
            "plex_item_id": "opaque-plex-item-1",
            "plex_server_machine_id": "plex-srv-1",
            "_relaytv_queue_id": qid_plex,
        },
        {
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Clip",
            "provider": "youtube",
            "_relaytv_queue_id": qid_yt,
            "_resolved_source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "_resolved_stream": "https://rr1.googlevideo.com/videoplayback?id=1",
            "_resolved_audio": "https://rr1.googlevideo.com/audioplayback?id=1",
            "_resolved_at": 1700000123.5,
        },
    ]
    raw_v0: object = items if legacy_shape == "bare_list" else {"queue": items, "saved_at": 100}
    qpath = isolated_state_dir / "queue.json"
    qpath.write_text(json.dumps(raw_v0), encoding="utf-8")

    state._load_persisted_state()

    assert state.persistence_health() == {"ok": True, "failing": {}}
    assert len(state.QUEUE) == 3
    assert state.QUEUE[0]["url"] == "https://iptv.invalid/src-1/chan-9"
    assert state.QUEUE[0]["_relaytv_queue_id"] == qid_iptv
    assert state.QUEUE[1]["url"] == "https://plex.invalid/item"
    assert state.QUEUE[1]["plex_item_id"] == "opaque-plex-item-1"
    assert state.QUEUE[1]["_relaytv_queue_id"] == qid_plex
    assert state.QUEUE[2]["_relaytv_queue_id"] == qid_yt
    assert state.QUEUE[2]["_resolved_stream"] == "https://rr1.googlevideo.com/videoplayback?id=1"
    assert state.QUEUE[2]["_resolved_audio"] == "https://rr1.googlevideo.com/audioplayback?id=1"
    assert state.QUEUE[2]["_resolved_at"] == 1700000123.5

    assert state.persist_queue() is True
    on_disk = _read_json(qpath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "items" not in on_disk
    assert isinstance(on_disk["queue"], list)
    assert [it["_relaytv_queue_id"] for it in on_disk["queue"]] == [qid_iptv, qid_plex, qid_yt]
    assert on_disk["queue"][0]["url"] == "https://iptv.invalid/src-1/chan-9"
    assert on_disk["queue"][1]["url"] == "https://plex.invalid/item"
    assert on_disk["queue"][2]["_resolved_stream"] == "https://rr1.googlevideo.com/videoplayback?id=1"
    assert stat.S_IMODE(qpath.stat().st_mode) == 0o600


@pytest.mark.parametrize("legacy_shape", ["bare_list", "legacy_dict"])
def test_history_v0_round_trips_to_v1_envelope(
    isolated_state_dir: Path,
    legacy_shape: str,
) -> None:
    items = [
        {
            "url": "https://iptv.invalid/src-2/chan-5",
            "title": "Sports Live",
            "provider": "iptv",
            "iptv_source_id": "src-2",
            "iptv_channel_id": "chan-5",
            "history_id": "hist-1",
            "ts": 1700000001,
            "mode": "iptv",
        },
        {
            "url": "https://plex.invalid/item",
            "title": "Documentary",
            "provider": "plex",
            "plex_item_id": "opaque-plex-2",
            "history_id": "hist-2",
            "ts": 1700000002,
            "duration_sec": 3600.0,
            "completed": True,
        },
    ]
    raw_v0: object = items if legacy_shape == "bare_list" else {"history": items, "saved_at": 200}
    hpath = isolated_state_dir / "history.json"
    hpath.write_text(json.dumps(raw_v0), encoding="utf-8")

    state._load_persisted_state()

    assert state.persistence_health() == {"ok": True, "failing": {}}
    assert len(state.HISTORY) == 2
    assert state.HISTORY[0]["url"] == "https://iptv.invalid/src-2/chan-5"
    assert state.HISTORY[1]["url"] == "https://plex.invalid/item"
    assert state.HISTORY[1]["completed"] is True

    assert state.persist_history() is True
    on_disk = _read_json(hpath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "items" not in on_disk
    assert len(on_disk["history"]) == 2
    assert on_disk["history"][0]["history_id"] == "hist-1"
    assert on_disk["history"][1]["plex_item_id"] == "opaque-plex-2"
    assert stat.S_IMODE(hpath.stat().st_mode) == 0o600


def test_session_v0_bare_dict_round_trips_to_v1_envelope(isolated_state_dir: Path) -> None:
    spath = isolated_state_dir / "session.json"
    spath.write_text(
        json.dumps(
            {
                "session_state": "closed",
                "pause_reason": "user",
                "session_position": 412.5,
                "now_playing": {
                    "url": "https://example.com/movie.mp4",
                    "title": "Movie Night",
                    "provider": "direct",
                    "closed": True,
                },
                "playback_runtime": {
                    "state": "closed",
                    "reason": "user_closed",
                },
            }
        ),
        encoding="utf-8",
    )

    state._load_persisted_session()

    assert state.persistence_health() == {"ok": True, "failing": {}}
    assert state.SESSION_STATE == "closed"
    assert state.SESSION_PAUSE_REASON == "user"
    assert state.SESSION_POSITION == 412.5
    assert state.NOW_PLAYING is not None
    assert state.NOW_PLAYING["title"] == "Movie Night"

    assert state.persist_session() is True
    on_disk = _read_json(spath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "session" not in on_disk
    assert on_disk["session_state"] == "closed"
    assert on_disk["session_position"] == 412.5
    assert on_disk["now_playing"]["title"] == "Movie Night"
    assert stat.S_IMODE(spath.stat().st_mode) == 0o600


def test_settings_v0_migrates_legacy_seerr_and_jellyfin_auth_mode_and_writes_v1(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    spath.write_text(
        json.dumps(
            {
                "device_name": "Den TV",
                "volume": 82,
                "seerr_shared_requests_enabled": True,
                "jellyfin_api_key": "legacy-shared-key",
            }
        ),
        encoding="utf-8",
    )

    state.load_settings()

    loaded = state.get_settings()
    assert state.persistence_health() == {"ok": True, "failing": {}}
    assert loaded["device_name"] == "Den TV"
    assert loaded["volume"] == 82.0
    assert loaded["seerr_request_mode"] == "shared_admin"
    assert loaded["seerr_shared_requests_enabled"] is True
    assert loaded["jellyfin_auth_mode"] == "shared_api_key"

    updated = state.update_settings({"volume": 77})
    assert updated["volume"] == 77.0

    on_disk = _read_json(spath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "settings" not in on_disk
    assert on_disk["device_name"] == "Den TV"
    assert on_disk["volume"] == 77.0
    assert on_disk["seerr_request_mode"] == "shared_admin"
    assert on_disk["jellyfin_auth_mode"] == "shared_api_key"
    assert stat.S_IMODE(spath.stat().st_mode) == 0o600


def test_settings_v0_infers_user_login_when_only_username_present_and_preserves_http_alias(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    spath.write_text(
        json.dumps(
            {
                "jellyfin_username": "alice",
                "seerr_shared_requests_enabled": False,
            }
        ),
        encoding="utf-8",
    )

    state.load_settings()

    loaded = state.get_settings()
    assert loaded["jellyfin_auth_mode"] == "user_login"
    assert loaded["seerr_request_mode"] == "disabled"
    assert loaded["seerr_shared_requests_enabled"] is False

    # External HTTP patch callers still use seerr_shared_requests_enabled alias.
    patched = state.update_settings({"seerr_shared_requests_enabled": True})
    assert patched["seerr_request_mode"] == "shared_admin"
    assert patched["seerr_shared_requests_enabled"] is True


def test_settings_v1_preserves_explicit_jellyfin_auth_mode_without_re_inferring(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    spath.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "settings": {
                    "jellyfin_api_key": "stored-key",
                    "jellyfin_auth_mode": "user_login",
                },
            }
        ),
        encoding="utf-8",
    )

    state.load_settings()

    assert state.get_settings()["jellyfin_auth_mode"] == "user_login"


# --- upload_store v0 read / v1 write / quarantine / forward backup -----------


def test_upload_store_reads_v0_and_writes_v1_with_schema_version(
    isolated_uploads_dir: Path,
) -> None:
    upload_id = upload_store.new_upload_id()
    udir = isolated_uploads_dir / upload_id
    udir.mkdir()

    meta_v0 = {
        "id": upload_id,
        "filename": "clip.mp4",
        "public_name": "clip.mp4",
        "stored_name": "clip.mp4",
        "mime_type": "video/mp4",
        "size_bytes": 1234,
        "created_unix": 1700000000.0,
    }
    session_v0 = {
        "id": upload_id,
        "status": "uploading",
        "bytes_received": 512,
    }
    (udir / "meta.json").write_text(json.dumps(meta_v0), encoding="utf-8")
    (udir / "session.json").write_text(json.dumps(session_v0), encoding="utf-8")

    assert upload_store.load_metadata(upload_id) == meta_v0
    assert upload_store.load_session(upload_id) == session_v0

    # Writing upgrades to v1 on disk without mutating caller dicts.
    upload_store.write_metadata(upload_id, meta_v0)
    upload_store.write_session(upload_id, session_v0)
    assert "schema_version" not in meta_v0
    assert "schema_version" not in session_v0

    raw_meta = _read_json(udir / "meta.json")
    raw_session = _read_json(udir / "session.json")
    assert isinstance(raw_meta, dict) and raw_meta["schema_version"] == 1
    assert isinstance(raw_session, dict) and raw_session["schema_version"] == 1
    assert stat.S_IMODE((udir / "meta.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((udir / "session.json").stat().st_mode) == 0o600
    assert upload_store.load_metadata(upload_id) == meta_v0
    assert upload_store.load_session(upload_id) == session_v0


def test_upload_store_quarantines_corrupt_metadata_and_backs_up_forward_version(
    isolated_uploads_dir: Path,
) -> None:
    upload_id = upload_store.new_upload_id()
    udir = isolated_uploads_dir / upload_id
    udir.mkdir()

    corrupt_bytes = b'{"id": "truncated'
    meta_path = udir / "meta.json"
    meta_path.write_bytes(corrupt_bytes)

    assert upload_store.load_metadata(upload_id) is None
    quarantines = sorted(udir.glob("meta.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == corrupt_bytes
    assert stat.S_IMODE(quarantines[0].stat().st_mode) == 0o600

    # Forward-version session.json writes .v99.bak before first overwrite.
    session_path = udir / "session.json"
    future_bytes = json.dumps(
        {"schema_version": 99, "id": upload_id, "status": "uploading", "future_field": "keep"}
    ).encode("utf-8")
    session_path.write_bytes(future_bytes)

    loaded_session = upload_store.load_session(upload_id)
    assert loaded_session is not None
    assert loaded_session["status"] == "uploading"

    upload_store.write_session(upload_id, {"id": upload_id, "status": "completed"})
    backup = udir / "session.json.v99.bak"
    assert backup.exists()
    assert backup.read_bytes() == future_bytes
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert _read_json(session_path)["schema_version"] == 1


# --- Corrupt JSON quarantine & cap at 3 --------------------------------------


def test_corrupt_settings_quarantines_0600_copy_and_survives_subsequent_update(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    corrupt_bytes = b'{"device_name": "Living Room", "volume": '
    spath.write_bytes(corrupt_bytes)

    state.load_settings()

    quarantines = sorted(isolated_state_dir.glob("settings.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == corrupt_bytes
    assert stat.S_IMODE(quarantines[0].stat().st_mode) == 0o600

    health = state.persistence_health()
    assert health["ok"] is True
    assert health["failing"] == {}
    assert health["warnings"]["settings.json"]["kind"] == "corrupt_quarantined"
    assert health["warnings"]["settings.json"]["reason"] == "invalid_json"
    assert health["warnings"]["settings.json"]["quarantine_file"] == quarantines[0].name

    # Next update writes a clean v1 file without losing the quarantined bytes.
    state.update_settings({"device_name": "Recovered TV"})
    on_disk = _read_json(spath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "settings" not in on_disk
    assert on_disk["device_name"] == "Recovered TV"
    assert quarantines[0].exists()
    assert quarantines[0].read_bytes() == corrupt_bytes


def test_corrupt_queue_quarantines_0600_copy_and_survives_queue_mutation(
    isolated_state_dir: Path,
) -> None:
    qpath = isolated_state_dir / "queue.json"
    corrupt_bytes = b'[{"url": "https://example.com/broken'
    qpath.write_bytes(corrupt_bytes)

    state._load_persisted_state()

    quarantines = sorted(isolated_state_dir.glob("queue.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == corrupt_bytes
    assert stat.S_IMODE(quarantines[0].stat().st_mode) == 0o600

    health = state.persistence_health()
    assert health["ok"] is True
    assert health["warnings"]["queue.json"]["kind"] == "corrupt_quarantined"

    state.QUEUE.append({"url": "https://example.com/fresh.mp4", "title": "Fresh"})
    assert state.persist_queue() is True

    on_disk = _read_json(qpath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert len(on_disk["queue"]) == 1
    assert on_disk["queue"][0]["url"] == "https://example.com/fresh.mp4"
    assert quarantines[0].exists()
    assert quarantines[0].read_bytes() == corrupt_bytes


def test_corrupt_quarantine_is_capped_at_three_backups_per_file(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    payloads = [f'{{"corrupt_attempt": {i}'.encode("utf-8") for i in range(5)]

    for raw in payloads:
        spath.write_bytes(raw)
        state.load_settings()

    quarantines = sorted(
        isolated_state_dir.glob("settings.json.corrupt-*"),
        key=lambda p: int(p.name.rsplit(".corrupt-", 1)[1]),
    )
    assert len(quarantines) == 3
    assert [p.read_bytes() for p in quarantines] == payloads[-3:]
    for q in quarantines:
        assert stat.S_IMODE(q.stat().st_mode) == 0o600


def test_invalid_root_type_is_quarantined_as_invalid_structure(
    isolated_state_dir: Path,
) -> None:
    spath = isolated_state_dir / "settings.json"
    bad_bytes = b'["not", "a", "settings", "dict"]'
    spath.write_bytes(bad_bytes)

    state.load_settings()

    quarantines = sorted(isolated_state_dir.glob("settings.json.corrupt-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == bad_bytes
    assert stat.S_IMODE(quarantines[0].stat().st_mode) == 0o600
    health = state.persistence_health()
    assert health["ok"] is True
    assert health["warnings"]["settings.json"]["kind"] == "corrupt_quarantined"
    assert health["warnings"]["settings.json"]["reason"] == "invalid_structure"


# --- Forward-version (downgrade protection) ----------------------------------


def test_forward_version_settings_preserves_fields_and_writes_one_time_v99_backup(
    isolated_state_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    spath = isolated_state_dir / "settings.json"
    future_doc = {
        "schema_version": 99,
        "settings": {
            "device_name": "Future Living Room",
            "volume": 65,
            "future_release_feature": {"enabled": True},
        },
    }
    future_bytes = json.dumps(future_doc, indent=2).encode("utf-8")
    spath.write_bytes(future_bytes)

    with caplog.at_level("WARNING"):
        state.load_settings()

    assert state.get_settings()["device_name"] == "Future Living Room"
    assert state.get_settings()["volume"] == 65.0
    assert any("state_forward_schema_version" in rec.message for rec in caplog.records)

    health = state.persistence_health()
    assert health["ok"] is True
    assert health["failing"] == {}
    assert health["warnings"]["settings.json"]["kind"] == "forward_schema_version"
    assert health["warnings"]["settings.json"]["schema_version"] == 99
    assert health["warnings"]["settings.json"]["supported_version"] == 1

    # No backup exists yet until first overwrite.
    backup_path = isolated_state_dir / "settings.json.v99.bak"
    assert not backup_path.exists()

    # First overwrite writes one-time 0600 .v99.bak before replacing settings.json with v1.
    state.update_settings({"volume": 72})
    assert backup_path.exists()
    assert backup_path.read_bytes() == future_bytes
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600

    on_disk = _read_json(spath)
    assert isinstance(on_disk, dict)
    assert on_disk["schema_version"] == 1
    assert "settings" not in on_disk
    assert on_disk["volume"] == 72.0

    health_after = state.persistence_health()
    assert health_after["warnings"]["settings.json"]["backup_file"] == "settings.json.v99.bak"

    # Subsequent overwrite must leave the original .v99.bak untouched.
    original_mtime_ns = backup_path.stat().st_mtime_ns
    state.update_settings({"volume": 75})
    assert backup_path.read_bytes() == future_bytes
    assert backup_path.stat().st_mtime_ns == original_mtime_ns


def test_forward_version_queue_preserves_items_and_writes_v99_backup_before_overwrite(
    isolated_state_dir: Path,
) -> None:
    qpath = isolated_state_dir / "queue.json"
    future_doc = {
        "schema_version": 99,
        "items": [
            {
                "url": "https://example.com/future.mp4",
                "title": "Future Video",
                "provider": "direct",
            }
        ],
        "future_metadata": "do-not-lose",
    }
    future_bytes = json.dumps(future_doc).encode("utf-8")
    qpath.write_bytes(future_bytes)

    state._load_persisted_state()

    assert len(state.QUEUE) == 1
    assert state.QUEUE[0]["url"] == "https://example.com/future.mp4"
    health = state.persistence_health()
    assert health["ok"] is True
    assert health["warnings"]["queue.json"]["kind"] == "forward_schema_version"
    assert health["warnings"]["queue.json"]["schema_version"] == 99

    assert state.persist_queue() is True
    backup = isolated_state_dir / "queue.json.v99.bak"
    assert backup.exists()
    assert backup.read_bytes() == future_bytes
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert _read_json(qpath)["schema_version"] == 1
    assert os.path.basename(str(backup)) == state.persistence_health()["warnings"]["queue.json"][
        "backup_file"
    ]


# --- H2 / L1 / L2 remediation regression tests -------------------------------


def test_v1_envelopes_are_rollback_safe_and_redact_secrets_under_v0_13_2(
    isolated_state_dir: Path,
) -> None:
    """Rolling back to v0.13.2 must preserve settings/queue/history/session and never leak secrets."""
    from relaytv_app.routes.settings import _settings_for_client

    state.load_settings()
    state.update_settings(
        {
            "device_name": "Living Room TV",
            "volume": 64,
            "jellyfin_password": "jf-super-secret-password",
            "jellyfin_api_key": "jf-super-secret-api-key",
            "seerr_api_key": "seerr-super-secret-api-key",
        }
    )
    state.QUEUE.append({"url": "https://example.com/q1.mp4", "title": "Queued 1"})
    assert state.persist_queue() is True
    state.history_add({"url": "https://example.com/h1.mp4", "title": "Watched 1", "ts": 1700000001})
    state.update_session(
        session_state="paused",
        pause_reason="user",
        session_position=123.5,
        now_playing={"url": "https://example.com/np.mp4", "title": "Now Playing"},
    )

    # Simulate v0.13.2 load_settings(): flat defaults.update(raw) + top-level _settings_for_client().
    raw_settings = _read_json(isolated_state_dir / "settings.json")
    assert isinstance(raw_settings, dict)
    assert raw_settings["schema_version"] == 1
    assert "settings" not in raw_settings

    v0132_loaded = state._default_settings()
    v0132_loaded.update({k: v for k, v in raw_settings.items() if v is not None})
    assert v0132_loaded["device_name"] == "Living Room TV"
    assert v0132_loaded["volume"] == 64.0

    # v0.13.2 _settings_for_client only blanks top-level secret keys.
    client_view = _settings_for_client(v0132_loaded)
    assert client_view["jellyfin_password"] == ""
    assert client_view["jellyfin_api_key"] == ""
    assert client_view["seerr_api_key"] == ""
    assert client_view["jellyfin_password_configured"] is True
    assert client_view["jellyfin_api_key_configured"] is True
    assert client_view["seerr_api_key_configured"] is True
    serialized_client = json.dumps(client_view)
    assert "jf-super-secret-password" not in serialized_client
    assert "jf-super-secret-api-key" not in serialized_client
    assert "seerr-super-secret-api-key" not in serialized_client

    # Simulate v0.13.2 queue.json / history.json / session.json readers.
    raw_queue = _read_json(isolated_state_dir / "queue.json")
    assert isinstance(raw_queue, dict)
    assert isinstance(raw_queue.get("queue"), list)
    assert raw_queue["queue"][0]["url"] == "https://example.com/q1.mp4"

    raw_history = _read_json(isolated_state_dir / "history.json")
    assert isinstance(raw_history, dict)
    assert isinstance(raw_history.get("history"), list)
    assert raw_history["history"][0]["url"] == "https://example.com/h1.mp4"

    raw_session = _read_json(isolated_state_dir / "session.json")
    assert isinstance(raw_session, dict)
    assert raw_session.get("session_state") == "paused"
    assert raw_session.get("session_position") == 123.5
    assert raw_session.get("now_playing", {}).get("title") == "Now Playing"


def test_decode_state_envelope_accepts_both_flat_and_legacy_nested_v1_shapes() -> None:
    nested_settings = state_schema.decode_state_envelope(
        "settings", {"schema_version": 1, "settings": {"device_name": "Nested TV"}}
    )
    assert nested_settings.payload == {"device_name": "Nested TV"}

    nested_session = state_schema.decode_state_envelope(
        "session", {"schema_version": 1, "session": {"session_state": "closed"}}
    )
    assert nested_session.payload == {"session_state": "closed"}

    legacy_items_queue = state_schema.decode_state_envelope(
        "queue", {"schema_version": 1, "items": [{"url": "https://example.com/1.mp4"}]}
    )
    assert legacy_items_queue.payload == [{"url": "https://example.com/1.mp4"}]

    legacy_items_history = state_schema.decode_state_envelope(
        "history", {"schema_version": 1, "items": [{"url": "https://example.com/2.mp4"}]}
    )
    assert legacy_items_history.payload == [{"url": "https://example.com/2.mp4"}]


def test_env_jellyfin_api_key_wins_auth_mode_over_v0_disk_with_only_username(
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L1: RELAYTV_JELLYFIN_API_KEY env + legacy v0 settings with only jellyfin_username -> shared_api_key."""
    monkeypatch.setenv("RELAYTV_JELLYFIN_API_KEY", "env-shared-api-key")
    spath = isolated_state_dir / "settings.json"
    spath.write_text(json.dumps({"jellyfin_username": "alice"}), encoding="utf-8")

    state.load_settings()

    loaded = state.get_settings()
    assert loaded["jellyfin_username"] == "alice"
    assert loaded["jellyfin_api_key"] == "env-shared-api-key"
    assert loaded["jellyfin_auth_mode"] == "shared_api_key"


def test_forward_backup_check_runs_at_most_once_per_path_across_repeated_writes(
    isolated_state_dir: Path,
    isolated_uploads_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L2: Frequent session/upload writes do not re-read and re-parse JSON on every tick."""
    state_backup_calls: list[str] = []
    real_state_backup = state.backup_forward_version_file

    def _counting_state_backup(path: str, *, supported_version: int):
        state_backup_calls.append(path)
        return real_state_backup(path, supported_version=supported_version)

    monkeypatch.setattr(state, "backup_forward_version_file", _counting_state_backup)

    for tick in range(5):
        state.update_session(session_position=float(tick * 5))

    assert len(state_backup_calls) == 1

    upload_backup_calls: list[str] = []
    real_upload_backup = upload_store.backup_forward_version_file

    def _counting_upload_backup(path: str, *, supported_version: int):
        upload_backup_calls.append(path)
        return real_upload_backup(path, supported_version=supported_version)

    monkeypatch.setattr(upload_store, "backup_forward_version_file", _counting_upload_backup)

    upload_id = upload_store.new_upload_id()
    for chunk in range(5):
        upload_store.write_session(upload_id, {"id": upload_id, "bytes_received": chunk * 1024})

    assert len(upload_backup_calls) == 1
