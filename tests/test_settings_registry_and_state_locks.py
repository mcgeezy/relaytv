# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for the declarative settings registry, serialized settings apply,
mDNS rename refresh, routes boundary cleanup, and locked telemetry globals.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import threading

import pytest
from fastapi.testclient import TestClient

from relaytv_app import config, discovery_mdns, player, routes, state, video_profile
from relaytv_app.config import MIRRORED_TO_ENV, RuntimeConfig, runtime_config
from relaytv_app.integrations import plex_auth
from relaytv_app.main import create_app
from relaytv_app.routes import settings as settings_routes
from relaytv_app.settings_registry import sync_runtime_config_from_settings


REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _restore_environ_and_mdns():
    env_snapshot = dict(os.environ)
    yield
    for key in set(os.environ) - set(env_snapshot):
        del os.environ[key]
    for key, value in env_snapshot.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
    runtime_config.refresh_from_env()


# ---------------------------------------------------------------------------
# 1. Atomic RuntimeConfig.update_values & startup sync parity
# ---------------------------------------------------------------------------


def test_runtime_config_update_values_is_atomic_and_respects_mirror_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rc = RuntimeConfig()
    monkeypatch.delenv("RELAYTV_DEVICE_NAME", raising=False)
    monkeypatch.delenv("RELAYTV_LOCALE", raising=False)
    monkeypatch.delenv("RELAYTV_QUALITY_CAP", raising=False)

    before = rc.snapshot()
    after = rc.update_values(
        {
            "RELAYTV_DEVICE_NAME": "Batch TV",
            "RELAYTV_LOCALE": "es-419",
            "RELAYTV_QUALITY_CAP": "",
        }
    )

    assert before is not after
    assert before.raw("RELAYTV_DEVICE_NAME") is None
    assert after.raw("RELAYTV_DEVICE_NAME") == "Batch TV"
    assert after.raw("RELAYTV_LOCALE") == "es-419"
    assert after.raw("RELAYTV_QUALITY_CAP") == ""
    assert rc.snapshot() is after

    # Only MIRRORED_TO_ENV is mirrored to os.environ.
    assert "RELAYTV_DEVICE_NAME" in MIRRORED_TO_ENV
    assert os.environ.get("RELAYTV_DEVICE_NAME") == "Batch TV"
    assert "RELAYTV_LOCALE" not in os.environ
    assert "RELAYTV_QUALITY_CAP" not in os.environ


def test_startup_sync_clears_stale_quality_cap_and_syncs_quality_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json", raising=False)
    monkeypatch.setattr(state, "HISTORY_STATE_FILE", "history.json", raising=False)
    monkeypatch.setattr(state, "SESSION_STATE_FILE", "session.json", raising=False)
    monkeypatch.setenv("RELAYTV_QUALITY_MODE", "manual")
    monkeypatch.setenv("RELAYTV_QUALITY_CAP", "720")
    monkeypatch.setattr("relaytv_app.upload_store.cleanup_uploads", lambda _s: None)
    monkeypatch.setattr("relaytv_app.postlive_relay.sweep_spool_root", lambda: 0)

    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "quality_mode": "auto_profile",
                "quality_cap": "",
            }
        ),
        encoding="utf-8",
    )

    with TestClient(create_app(testing=True)):
        snap = runtime_config.snapshot()
        assert snap.raw("RELAYTV_QUALITY_MODE") == "auto_profile"
        assert snap.raw("RELAYTV_QUALITY_CAP") == ""


def test_clearing_audio_device_in_settings_survives_restart_with_container_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json", raising=False)
    monkeypatch.setattr(state, "HISTORY_STATE_FILE", "history.json", raising=False)
    monkeypatch.setattr(state, "SESSION_STATE_FILE", "session.json", raising=False)
    monkeypatch.setenv("MPV_AUDIO_DEVICE", "alsa/hdmi:CARD=vc4hdmi0")
    monkeypatch.setattr("relaytv_app.upload_store.cleanup_uploads", lambda _s: None)
    monkeypatch.setattr("relaytv_app.postlive_relay.sweep_spool_root", lambda: 0)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(settings_routes.jellyfin_receiver, "set_device_identity", lambda _n: None)
    monkeypatch.setattr(discovery_mdns, "refresh_advertise_async", lambda: {})

    state.reset_persistence_health_for_tests()
    state.load_settings()

    # Case (a): Unchanged default full-form save (device_name changed, audio_device="")
    # must preserve operator MPV_AUDIO_DEVICE both live and across restarts.
    with TestClient(create_app(testing=True)) as client:
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/hdmi:CARD=vc4hdmi0"
        unchanged_resp = client.post(
            "/settings",
            json={"device_name": "Den TV", "audio_device": ""},
        )
        assert unchanged_resp.status_code == 200
        assert state.get_settings()["audio_device"] == ""
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/hdmi:CARD=vc4hdmi0"

    with TestClient(create_app(testing=True)):
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/hdmi:CARD=vc4hdmi0"

    # Case (b): Pinning an explicit sink and then clearing audio_device="" overrides
    # operator MPV_AUDIO_DEVICE live, across restarts, and across subsequent full-form saves.
    with TestClient(create_app(testing=True)) as client:
        pin_resp = client.post("/settings", json={"audio_device": "alsa/usb"})
        assert pin_resp.status_code == 200
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/usb"

        clear_resp = client.post("/settings", json={"audio_device": ""})
        assert clear_resp.status_code == 200
        assert state.get_settings()["audio_device"] == "auto"
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "auto"

        # Subsequent unrelated full-form UI save (dropdown serializes "auto" as "")
        # keeps the explicit Auto override intact.
        followup_resp = client.post(
            "/settings",
            json={"device_name": "Den TV 2", "audio_device": ""},
        )
        assert followup_resp.status_code == 200
        assert state.get_settings()["audio_device"] == "auto"
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "auto"

    with TestClient(create_app(testing=True)):
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "auto"
        assert player._configured_explicit_audio_device() == ""
        assert player._audio_device_explicitly_configured() is False

    # Case (c): Explicitly submitting "auto" directly from default "" also overrides env.
    state.update_settings({"audio_device": ""})
    with TestClient(create_app(testing=True)) as client:
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "alsa/hdmi:CARD=vc4hdmi0"
        auto_resp = client.post("/settings", json={"audio_device": "auto"})
        assert auto_resp.status_code == 200
        assert state.get_settings()["audio_device"] == "auto"
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "auto"

    with TestClient(create_app(testing=True)):
        assert runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") == "auto"
        assert player._configured_explicit_audio_device() == ""


def test_main_does_not_import_routes_settings_and_cookies_helper_lives_in_config() -> None:
    assert settings_routes.is_allowed_youtube_cookies_path is config.is_allowed_youtube_cookies_path

    main_path = REPO_ROOT / "app" / "relaytv_app" / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "routes.settings", "main.py must not import routes.settings"
            assert node.module != "relaytv_app.routes.settings"


# ---------------------------------------------------------------------------
# 2. Serialized POST /settings side effects & narrowed PLEX_LIFECYCLE_LOCK
# ---------------------------------------------------------------------------


def test_concurrent_post_settings_serialize_side_effects_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, object] = {"volume": 50.0}
    applied_order: list[tuple[str, float]] = []
    first_in_side_effect = threading.Event()
    release_first = threading.Event()
    second_entered_persist = threading.Event()

    def fake_update_settings(patch: dict[str, object]) -> dict[str, object]:
        if patch.get("volume") == 85.0:
            second_entered_persist.set()
        stored.update(patch)
        return dict(stored)

    def fake_mpv_set(prop: str, val: object) -> bool:
        if prop == "volume" and float(val) == 25.0:
            first_in_side_effect.set()
            assert release_first.wait(timeout=2.0), "timed out waiting to release first request"
        applied_order.append((prop, float(val)))
        return True

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))
    monkeypatch.setattr(routes.state, "update_settings", fake_update_settings)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_set", fake_mpv_set)
    monkeypatch.setattr(routes.player, "note_settings_volume_synced", lambda _v: None)

    results: dict[str, dict[str, object]] = {}
    errors: list[BaseException] = []

    def run_req(label: str, vol: float) -> None:
        try:
            results[label] = settings_routes.update_settings(settings_routes.SettingsReq(volume=vol))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=run_req, args=("first", 25.0), daemon=True)
    t2 = threading.Thread(target=run_req, args=("second", 85.0), daemon=True)
    t1.start()
    assert first_in_side_effect.wait(timeout=2.0), "first request never reached mpv_set"

    t2.start()
    # Second request must wait on _SETTINGS_APPLY_LOCK rather than racing through
    # state persistence and mpv_set while first is still inside its side-effect tail.
    assert not second_entered_persist.wait(timeout=0.15)

    release_first.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert results["first"]["ok"] is True
    assert results["second"]["ok"] is True
    assert applied_order == [("volume", 25.0), ("volume", 85.0)]
    assert stored["volume"] == 85.0


def test_non_plex_settings_do_not_block_on_plex_lock_and_plex_lock_not_held_across_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, object] = {
        "plex_enabled": True,
        "plex_playback_mode": "auto",
        "jellyfin_enabled": False,
        "jellyfin_server_url": "",
    }
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: stored.update(patch) or dict(stored),
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(settings_routes.url_boundary, "has_forbidden_resolved_address", lambda _h: False)

    # Part 1: Holding PLEX_LIFECYCLE_LOCK in another thread must NOT block non-Plex POST /settings.
    plex_lock_acquired = threading.Event()
    release_plex_lock = threading.Event()

    def hold_plex_lock() -> None:
        with plex_auth.PLEX_LIFECYCLE_LOCK:
            plex_lock_acquired.set()
            release_plex_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_plex_lock, daemon=True)
    holder.start()
    assert plex_lock_acquired.wait(timeout=2.0)
    try:
        non_plex_done = threading.Event()
        non_plex_res: list[dict[str, object]] = []

        def run_non_plex() -> None:
            non_plex_res.append(
                settings_routes.update_settings(settings_routes.SettingsReq(volume=64.0))
            )
            non_plex_done.set()

        worker = threading.Thread(target=run_non_plex, daemon=True)
        worker.start()
        assert non_plex_done.wait(timeout=1.0), "non-Plex settings blocked on PLEX_LIFECYCLE_LOCK"
        worker.join(timeout=2.0)
        assert non_plex_res[0]["ok"] is True
    finally:
        release_plex_lock.set()
        holder.join(timeout=2.0)

    # Part 2: Even when Plex keys ARE present, PLEX_LIFECYCLE_LOCK must NOT be held
    # during unrelated side effects (such as Jellyfin reconnects).
    plex_lock_free_during_jf_connect: list[bool] = []

    def probe_plex_lock_from_other_thread() -> bool:
        acquired = False

        def _probe() -> None:
            nonlocal acquired
            if plex_auth.PLEX_LIFECYCLE_LOCK.acquire(blocking=False):
                acquired = True
                plex_auth.PLEX_LIFECYCLE_LOCK.release()

        t = threading.Thread(target=_probe, daemon=True)
        t.start()
        t.join(timeout=2.0)
        return acquired

    monkeypatch.setattr(
        settings_routes.jellyfin_receiver,
        "connect",
        lambda **_kwargs: plex_lock_free_during_jf_connect.append(
            probe_plex_lock_from_other_thread()
        ),
    )

    resp = settings_routes.update_settings(
        settings_routes.SettingsReq(
            plex_playback_mode="direct",
            jellyfin_enabled=True,
            jellyfin_server_url="https://jf.example",
            jellyfin_api_key="shared-key",
        )
    )
    assert resp["ok"] is True
    assert plex_lock_free_during_jf_connect == [True]


# ---------------------------------------------------------------------------
# 3. Live mDNS re-advertisement on device_name change
# ---------------------------------------------------------------------------


def test_device_name_change_refreshes_live_mdns_advertisement_without_stopping_browse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, str]] = []
    teardown_started = threading.Event()
    release_teardown = threading.Event()
    registered_new = threading.Event()

    class _FakeServiceInfo:
        def __init__(self, *, type_, name, addresses, port, properties, server) -> None:
            self.type = type_
            self.name = name
            self.addresses = addresses
            self.port = port
            self.properties = dict(properties)
            self.server = server

    class _FakeZeroconf:
        def __init__(self) -> None:
            self.closed = False

        def register_service(self, info) -> None:
            events.append(("register", info.name))
            if info.name.startswith("Theater TV."):
                registered_new.set()

        def unregister_service(self, info) -> None:
            events.append(("unregister", info.name))
            if info.name.startswith("Old TV."):
                teardown_started.set()
                assert release_teardown.wait(timeout=2.0)

        def close(self) -> None:
            self.closed = True
            events.append(("close", "zc"))

    stored: dict[str, object] = {"device_name": "Old TV"}
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: stored.update(patch) or dict(stored),
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(settings_routes.jellyfin_receiver, "set_device_identity", lambda _n: None)
    monkeypatch.setenv("RELAYTV_MDNS_ENABLED", "1")
    monkeypatch.delenv("RELAYTV_MDNS_INSTANCE_SUFFIX", raising=False)
    monkeypatch.setattr(discovery_mdns, "Zeroconf", _FakeZeroconf)
    monkeypatch.setattr(discovery_mdns, "ServiceInfo", _FakeServiceInfo)
    monkeypatch.setattr(discovery_mdns, "_detect_ipv4", lambda: "127.0.0.1")
    sync_runtime_config_from_settings(stored)

    browse_sentinel = discovery_mdns._BrowseSession(99)
    discovery_mdns.stop()
    try:
        with discovery_mdns._BROWSE_LOCK:
            discovery_mdns._BROWSE_SESSION = browse_sentinel
        discovery_mdns.start()
        assert events == [("register", "Old TV._relaytv._tcp.local.")]

        # POST /settings must return immediately without blocking on Zeroconf teardown!
        resp = settings_routes.update_settings(
            settings_routes.SettingsReq(device_name="Theater TV")
        )
        assert resp["ok"] is True
        assert teardown_started.wait(timeout=2.0), "mDNS refresh thread did not begin teardown"
        # Browse session must remain untouched during advertise refresh.
        assert not browse_sentinel.stop.is_set()

        release_teardown.set()
        assert registered_new.wait(timeout=2.0), "mDNS refresh thread did not register new name"
        refresh_thread = discovery_mdns._START_THREAD
        if refresh_thread is not None:
            refresh_thread.join(timeout=2.0)
            assert not refresh_thread.is_alive()

        assert ("unregister", "Old TV._relaytv._tcp.local.") in events
        assert ("register", "Theater TV._relaytv._tcp.local.") in events
        assert discovery_mdns._SERVICE_INFO is not None
        assert discovery_mdns._SERVICE_INFO.name == "Theater TV._relaytv._tcp.local."
        assert discovery_mdns._SERVICE_INFO.properties.get(b"name") == b"Theater TV"
        assert not browse_sentinel.stop.is_set()

        # Re-saving with unchanged device_name must NOT bounce mDNS again.
        refresh_calls: list[bool] = []
        monkeypatch.setattr(
            discovery_mdns,
            "refresh_advertise_async",
            lambda: refresh_calls.append(True) or {},
        )
        settings_routes.update_settings(
            settings_routes.SettingsReq(device_name="Theater TV", volume=55.0)
        )
        assert refresh_calls == []
    finally:
        with discovery_mdns._BROWSE_LOCK:
            discovery_mdns._BROWSE_SESSION = None
        release_teardown.set()
        discovery_mdns.stop()


def test_mdns_refresh_retires_cleanly_if_stop_races_during_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_entered = threading.Event()
    release_register = threading.Event()
    unregistered_names: list[str] = []

    class _FakeServiceInfo:
        def __init__(self, *, type_, name, addresses, port, properties, server) -> None:
            self.name = name
            self.properties = dict(properties)

    class _FakeZeroconf:
        def register_service(self, info) -> None:
            if info.name.startswith("Renamed TV."):
                register_entered.set()
                assert release_register.wait(timeout=2.0)

        def unregister_service(self, info) -> None:
            unregistered_names.append(info.name)

        def close(self) -> None:
            pass

    monkeypatch.setenv("RELAYTV_MDNS_ENABLED", "1")
    monkeypatch.delenv("RELAYTV_MDNS_INSTANCE_SUFFIX", raising=False)
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(discovery_mdns, "Zeroconf", _FakeZeroconf)
    monkeypatch.setattr(discovery_mdns, "ServiceInfo", _FakeServiceInfo)
    monkeypatch.setattr(discovery_mdns, "_detect_ipv4", lambda: "127.0.0.1")
    sync_runtime_config_from_settings({"device_name": "Initial TV"})

    discovery_mdns.stop()
    try:
        discovery_mdns.start()
        sync_runtime_config_from_settings({"device_name": "Renamed TV"})
        discovery_mdns.refresh_advertise_async()
        assert register_entered.wait(timeout=2.0)

        # stop() arrives while refresh is registering -> claims next generation.
        refresh_thread = discovery_mdns._START_THREAD
        discovery_mdns.stop()
        release_register.set()
        if refresh_thread is not None:
            refresh_thread.join(timeout=2.0)
            assert not refresh_thread.is_alive()

        # Refresh must NOT publish after stop() and must tear down what it registered.
        assert discovery_mdns._SERVICE_INFO is None
        assert discovery_mdns._ZEROCONF is None
        assert "Renamed TV._relaytv._tcp.local." in unregistered_names
    finally:
        release_register.set()
        discovery_mdns.stop()


# ---------------------------------------------------------------------------
# 4. Route package bounds & public video_profile.invalidate_cache()
# ---------------------------------------------------------------------------


def test_settings_router_enforced_in_route_package_bounds_and_uses_public_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import test_routes_package_bounds

    assert "settings.py" not in test_routes_package_bounds.TEMPORARY_REVERSE_IMPORT_ALLOWLIST
    test_routes_package_bounds.test_domain_routers_do_not_reverse_import_routes_init()

    settings_src = (REPO_ROOT / "app" / "relaytv_app" / "routes" / "settings.py").read_text(
        encoding="utf-8"
    )
    assert "_CACHE_LOCK" not in settings_src
    assert "_CACHE_PROFILE" not in settings_src

    # Public invalidate_cache() is called on drm_connector/drm_mode changes.
    invalidated: list[bool] = []
    monkeypatch.setattr(video_profile, "invalidate_cache", lambda: invalidated.append(True))
    monkeypatch.setattr(routes.state, "get_settings", lambda: {})
    monkeypatch.setattr(routes.state, "update_settings", lambda patch: dict(patch))
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)

    # Legacy monkeypatch on relaytv_app.routes still works through _routes_seam.
    idle_syncs: list[bool] = []
    monkeypatch.setattr(
        routes, "_sync_idle_visual_surfaces_after_settings", lambda: idle_syncs.append(True)
    )

    resp = settings_routes.update_settings(
        settings_routes.SettingsReq(drm_connector="HDMI-A-1", idle_dashboard_enabled=False)
    )
    assert resp["ok"] is True
    assert invalidated == [True]
    assert idle_syncs == [True]


# ---------------------------------------------------------------------------
# 5. Locked telemetry globals & get_now_playing() shallow copy
# ---------------------------------------------------------------------------


def test_playback_runtime_state_holds_session_lock_and_never_tears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state, "persist_session", lambda: True)

    # Part A (deterministic): holding SESSION_LOCK blocks both updates and reads.
    lock_held = threading.Event()
    release_lock = threading.Event()
    writer_done = threading.Event()
    reader_done = threading.Event()

    def hold_session_lock() -> None:
        with state.SESSION_LOCK:
            lock_held.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_session_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=2.0)
    try:
        writer = threading.Thread(
            target=lambda: (
                state.update_playback_runtime_state("playing", "lock_probe"),
                writer_done.set(),
            ),
            daemon=True,
        )
        reader = threading.Thread(
            target=lambda: (state.get_playback_runtime_state_info(), reader_done.set()),
            daemon=True,
        )
        writer.start()
        reader.start()
        assert not writer_done.wait(timeout=0.15)
        assert not reader_done.wait(timeout=0.15)
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    writer.join(timeout=2.0)
    reader.join(timeout=2.0)
    assert writer_done.is_set() and reader_done.is_set()

    # Part B: concurrent writer/reader pairs never observe a torn (state, reason) tuple.
    coherent_pairs = {("buffering", "reason_alpha"), ("playing", "reason_beta")}
    state.update_playback_runtime_state("buffering", "reason_alpha")
    stop_flag = threading.Event()
    torn: list[tuple[str, str]] = []

    def writer_loop() -> None:
        for i in range(400):
            if i % 2 == 0:
                state.update_playback_runtime_state("playing", "reason_beta")
            else:
                state.update_playback_runtime_state("buffering", "reason_alpha")
        stop_flag.set()

    def reader_loop() -> None:
        while not stop_flag.is_set():
            snap = state.get_playback_runtime_state_info()
            pair = (snap["playback_runtime_state"], snap["playback_runtime_state_reason"])
            if pair not in coherent_pairs:
                torn.append(pair)
                break
            with state.SESSION_LOCK:
                sess_pr = state._session_payload()["playback_runtime"]
                sess_pair = (sess_pr["state"], sess_pr["reason"])
            if sess_pair not in coherent_pairs:
                torn.append(sess_pair)
                break

    tw = threading.Thread(target=writer_loop, daemon=True)
    tr = threading.Thread(target=reader_loop, daemon=True)
    tw.start()
    tr.start()
    tw.join(timeout=2.0)
    stop_flag.set()
    tr.join(timeout=2.0)
    assert not tw.is_alive() and not tr.is_alive()
    assert torn == []


def test_overlay_delivery_state_holds_dedicated_lock_and_never_tears() -> None:
    assert hasattr(state, "_OVERLAY_DELIVERY_LOCK")

    # Part A (deterministic): holding _OVERLAY_DELIVERY_LOCK blocks both updates and reads.
    lock_held = threading.Event()
    release_lock = threading.Event()
    writer_done = threading.Event()
    reader_done = threading.Event()

    def hold_overlay_lock() -> None:
        with state._OVERLAY_DELIVERY_LOCK:
            lock_held.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_overlay_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=2.0)
    try:
        writer = threading.Thread(
            target=lambda: (
                state.update_overlay_delivery_state("connected", "overlay_alpha"),
                writer_done.set(),
            ),
            daemon=True,
        )
        reader = threading.Thread(
            target=lambda: (state.get_overlay_delivery_state_info(), reader_done.set()),
            daemon=True,
        )
        writer.start()
        reader.start()
        assert not writer_done.wait(timeout=0.15)
        assert not reader_done.wait(timeout=0.15)
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    writer.join(timeout=2.0)
    reader.join(timeout=2.0)
    assert writer_done.is_set() and reader_done.is_set()

    # Part B: concurrent writer/reader pairs never observe a torn (state, reason) tuple.
    coherent_pairs = {("connected", "overlay_alpha"), ("displaying", "overlay_beta")}
    state.update_overlay_delivery_state("connected", "overlay_alpha")
    stop_flag = threading.Event()
    torn: list[tuple[str, str]] = []

    def writer_loop() -> None:
        for i in range(400):
            if i % 2 == 0:
                state.update_overlay_delivery_state("displaying", "overlay_beta")
            else:
                state.update_overlay_delivery_state("connected", "overlay_alpha")
        stop_flag.set()

    def reader_loop() -> None:
        while not stop_flag.is_set():
            snap = state.get_overlay_delivery_state_info()
            pair = (snap["overlay_delivery_state"], snap["overlay_delivery_reason"])
            if pair not in coherent_pairs:
                torn.append(pair)
                break

    tw = threading.Thread(target=writer_loop, daemon=True)
    tr = threading.Thread(target=reader_loop, daemon=True)
    tw.start()
    tr.start()
    tw.join(timeout=2.0)
    stop_flag.set()
    tr.join(timeout=2.0)
    assert not tw.is_alive() and not tr.is_alive()
    assert torn == []


def test_get_now_playing_returns_shallow_copy_under_session_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state, "persist_session", lambda: True)
    original = {"provider": "youtube", "title": "Original Title"}
    state.update_session(now_playing=original, persist=False)

    snap = state.get_now_playing()
    assert snap == original
    assert snap is not state.NOW_PLAYING
    assert snap is not None
    snap["title"] = "Caller Mutated"
    assert state.get_now_playing() == {"provider": "youtube", "title": "Original Title"}

    # Verify get_now_playing() serializes on SESSION_LOCK.
    lock_held = threading.Event()
    release_lock = threading.Event()
    reader_done = threading.Event()

    def hold_session_lock() -> None:
        with state.SESSION_LOCK:
            lock_held.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_session_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=2.0)
    try:
        reader = threading.Thread(
            target=lambda: (state.get_now_playing(), reader_done.set()),
            daemon=True,
        )
        reader.start()
        assert not reader_done.wait(timeout=0.15)
    finally:
        release_lock.set()
        holder.join(timeout=2.0)
    reader.join(timeout=2.0)
    assert reader_done.is_set()


def test_update_session_skips_persistence_when_values_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes: list[dict] = []
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None, raising=False)
    monkeypatch.setattr(state, "SESSION_POSITION", 12.5, raising=False)
    now = {"title": "Sample"}
    monkeypatch.setattr(state, "NOW_PLAYING", now, raising=False)
    monkeypatch.setattr(
        state,
        "_persist_session_payload",
        lambda payload, version=None: writes.append(payload) or True,
    )

    state.set_session_state("playing")
    state.update_session(
        session_state="playing",
        pause_reason=None,
        session_position=12.5,
        now_playing={"title": "Sample"},
    )
    assert writes == []

    # In-place mutation of NOW_PLAYING passed back still persists.
    now["resume_pos"] = 25.0
    state.set_now_playing(now)
    assert len(writes) == 1

    # Actual field transition persists once.
    state.set_session_state("paused")
    assert len(writes) == 2
    assert writes[-1]["session_state"] == "paused"


def test_update_settings_rolls_back_in_memory_state_on_disk_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    initial = {"volume": 65.0, "device_name": "Living Room"}
    monkeypatch.setattr(state, "SETTINGS", dict(initial), raising=False)

    # Case 1: _atomic_write_json returns False (e.g. ENOSPC handled inside atomic write).
    monkeypatch.setattr(state, "_atomic_write_json", lambda *args, **kwargs: False)
    with pytest.raises(RuntimeError, match="settings persistence failed"):
        state.update_settings({"volume": 25, "device_name": "Corrupted"})
    assert state.get_settings() == initial

    # Case 2: underlying disk write raises OSError directly.
    def _raise_enospc(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state, "_atomic_write_json", _raise_enospc)
    with pytest.raises(OSError, match="No space left on device"):
        state.update_settings({"volume": 10})
    assert state.get_settings() == initial


def test_update_settings_failed_write_does_not_roll_back_already_published_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed concurrent write must not roll back an older write that already published."""
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    state.reset_persistence_health_for_tests()
    state.load_settings()

    baseline = state.update_settings({"volume": 50, "device_name": "Initial"})
    assert baseline["volume"] == 50.0

    pub = state._SETTINGS_PUBLISHER
    real_publish = state._Publisher.publish
    first_published = threading.Event()
    release_first = threading.Event()

    def wrapped_publish(self, version: int, envelope: dict) -> bool:
        if self is not pub:
            return real_publish(self, version, envelope)
        tname = threading.current_thread().name
        if tname == "second":
            return False
        result = real_publish(self, version, envelope)
        if tname == "first":
            first_published.set()
            assert release_first.wait(timeout=5.0), "timed out waiting to release first writer"
        return result

    monkeypatch.setattr(state._Publisher, "publish", wrapped_publish)

    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}

    def run_update(name: str, patch: dict[str, object]) -> None:
        try:
            results[name] = state.update_settings(patch)
        except BaseException as exc:  # pragma: no cover - verified explicitly below
            errors[name] = exc

    t1 = threading.Thread(target=run_update, args=("first", {"volume": 60}), name="first", daemon=True)
    t2 = threading.Thread(
        target=run_update, args=("second", {"device_name": "B"}), name="second", daemon=True
    )
    t3 = threading.Thread(
        target=run_update, args=("third", {"device_name": "C"}), name="third", daemon=True
    )

    try:
        t1.start()
        assert first_published.wait(timeout=5.0), "first update never completed disk publish"

        t2.start()
        t2.join(timeout=5.0)
        assert not t2.is_alive()

        t3.start()
        t3.join(timeout=5.0)
        assert not t3.is_alive()
    finally:
        release_first.set()
        t1.join(timeout=5.0)
        if t2.ident is not None:
            t2.join(timeout=2.0)
        if t3.ident is not None:
            t3.join(timeout=2.0)

    assert not t1.is_alive()
    assert "first" not in errors
    assert isinstance(errors.get("second"), RuntimeError)
    assert "settings persistence failed" in str(errors["second"])
    assert "third" not in errors

    assert results["first"]["volume"] == 60.0
    assert results["third"]["volume"] == 60.0
    assert results["third"]["device_name"] == "C"

    final_mem = state.get_settings()
    assert final_mem["volume"] == 60.0
    assert final_mem["device_name"] == "C"

    raw_disk = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    disk_settings = raw_disk.get("settings", raw_disk)
    assert disk_settings["volume"] == 60.0
    assert disk_settings["device_name"] == "C"


def test_persist_session_deep_copies_now_playing_and_upgraded_spool_replaces_dict_immutably(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-7: _session_payload deep-copies NOW_PLAYING; _record_upgraded_postlive_spool replaces dict."""
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    live_now = {
        "provider": "youtube",
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "stream": "http://127.0.0.1:8787/postlive/tok_core7.mkv",
        "http_headers": {"User-Agent": "RelayTV/1.0"},
        "audio_streams": [{"index": 1, "lang": "eng"}],
    }
    monkeypatch.setattr(state, "NOW_PLAYING", live_now, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)

    captured_payloads: list[dict] = []

    def spy_persist_payload(payload: dict, version: int | None = None) -> bool:
        del version
        # Mutate live_now and its nested structures outside SESSION_LOCK during serialization.
        live_now["concurrent_extra"] = "boom"
        live_now["http_headers"]["X-Mutated"] = "1"
        live_now["audio_streams"].append({"index": 2, "lang": "jpn"})
        serialized = json.dumps(payload)
        captured_payloads.append(json.loads(serialized))
        return True

    monkeypatch.setattr(state, "_persist_session_payload", spy_persist_payload)
    assert state.persist_session() is True
    snap_now = captured_payloads[0]["now_playing"]
    assert "concurrent_extra" not in snap_now
    assert "X-Mutated" not in snap_now["http_headers"]
    assert len(snap_now["audio_streams"]) == 1

    # _record_upgraded_postlive_spool must replace state.NOW_PLAYING with a new dict rather than
    # mutating an unlocked snapshot reference in place.
    clean_now = {
        "provider": "youtube",
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "stream": "http://127.0.0.1:8787/postlive/tok_core7.mkv",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", clean_now, raising=False)
    monkeypatch.setattr(state, "_persist_session_payload", lambda *_a, **_k: True)
    prior_ref = state.NOW_PLAYING

    player._record_upgraded_postlive_spool("tok_core7", "/tmp/upgraded_spool.mkv")

    assert "_postlive_spool_path" not in prior_ref, "NOW_PLAYING dict was mutated in place"
    assert state.NOW_PLAYING is not prior_ref
    assert state.NOW_PLAYING["_postlive_spool_path"] == "/tmp/upgraded_spool.mkv"


def test_update_settings_partial_patch_preserves_companion_context_and_canonicalizes_cec_tv_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-13: Partial update_settings preserves companion context and normalizes CEC/TV flags."""
    from relaytv_app.settings_registry import redact_settings_for_client

    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    state.reset_persistence_health_for_tests()
    state.load_settings()

    state.update_settings(
        {
            "jellyfin_api_key": "persisted-jf-key",
            "jellyfin_auth_mode": "shared_api_key",
            "seerr_shared_requests_enabled": True,
            "seerr_request_mode": "shared_admin",
        }
    )

    # Partial patches omitting jellyfin_api_key / seerr_shared_requests_enabled must see
    # existing SETTINGS rather than losing companion context.
    after_jf = state.update_settings({"jellyfin_auth_mode": ""})
    assert after_jf["jellyfin_auth_mode"] == "shared_api_key"
    assert after_jf["jellyfin_api_key"] == "persisted-jf-key"

    after_seerr = state.update_settings({"seerr_request_mode": ""})
    assert after_seerr["seerr_request_mode"] == "shared_admin"
    assert after_seerr["seerr_shared_requests_enabled"] is True

    # Explicit override to user_login still works when api_key is configured.
    after_explicit = state.update_settings({"jellyfin_auth_mode": "user_login"})
    assert after_explicit["jellyfin_auth_mode"] == "user_login"

    # Canonical '1'/'0' normalization for CEC/TV flags across bool, int, and string spellings.
    flags = state.update_settings(
        {
            "cec_enabled": True,
            "tv_takeover_enabled": "false",
            "tv_pause_on_input_change": 0,
            "tv_auto_resume_on_return": " YES ",
        }
    )
    assert flags["cec_enabled"] == "1"
    assert flags["tv_takeover_enabled"] == "0"
    assert flags["tv_pause_on_input_change"] == "0"
    assert flags["tv_auto_resume_on_return"] == "1"

    # Empty/None values fall back to each flag's canonical default ('0', '1', '1', '0').
    defaults = state.update_settings(
        {
            "cec_enabled": "",
            "tv_takeover_enabled": "",
            "tv_pause_on_input_change": None,
            "tv_auto_resume_on_return": None,
        }
    )
    assert defaults["cec_enabled"] == "0"
    assert defaults["tv_takeover_enabled"] == "1"
    assert defaults["tv_pause_on_input_change"] == "1"
    assert defaults["tv_auto_resume_on_return"] == "0"

    redacted = redact_settings_for_client(
        {
            "cec_enabled": "on",
            "tv_takeover_enabled": False,
            "tv_pause_on_input_change": "yes",
            "tv_auto_resume_on_return": "off",
        }
    )
    assert redacted["cec_enabled"] == "1"
    assert redacted["tv_takeover_enabled"] == "0"
    assert redacted["tv_pause_on_input_change"] == "1"
    assert redacted["tv_auto_resume_on_return"] == "0"
