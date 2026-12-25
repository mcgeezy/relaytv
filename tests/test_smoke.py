# SPDX-License-Identifier: GPL-3.0-only
"""Core RelayTV app boot, health, static assets, docs, and test-suite hygiene smoke checks."""

from pathlib import Path
import re
import pytest
from fastapi.testclient import TestClient
from relaytv_app.main import create_app
from relaytv_app import container_entrypoint
from relaytv_app.routes import app_info as app_info_routes
from smoke_support import ROOT_DIR
from smoke_support import TESTS_DIR

pytestmark = pytest.mark.native


def test_ui_smoke() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/ui")
    css_response = client.get("/static/ui/app.css")
    jellyfin_css_response = client.get("/static/ui/jellyfin.css")
    plex_css_response = client.get("/static/ui/plex.css")
    realtime_policy_response = client.get("/static/ui/realtime_transport.js")
    playlist_js_response = client.get("/static/ui/playlist_queue.js")
    js_response = client.get("/static/ui/app.js")
    jellyfin_js_response = client.get("/static/ui/jellyfin.js")
    plex_js_response = client.get("/static/ui/plex.js")
    iptv_css_response = client.get("/static/ui/iptv.css")
    iptv_js_response = client.get("/static/ui/iptv.js")
    seerr_css_response = client.get("/static/ui/seerr.css")
    seerr_js_response = client.get("/static/ui/seerr.js")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert re.search(r'<link rel="stylesheet" href="/static/ui/app\.css\?v=\d+" />', response.text)
    assert re.search(
        r'<link rel="stylesheet" href="/static/ui/jellyfin\.css\?v=\d+" />', response.text
    )
    assert re.search(r'<link rel="stylesheet" href="/static/ui/plex\.css\?v=\d+" />', response.text)
    realtime_policy_tag = re.search(
        r'<script src="/static/ui/realtime_transport\.js\?v=\d+" defer></script>',
        response.text,
    )
    assert realtime_policy_tag
    assert re.search(r'<script src="/static/ui/app\.js\?v=\d+" defer></script>', response.text)
    assert realtime_policy_tag.start() < response.text.index('<script src="/static/ui/app.js')
    assert re.search(r'<script src="/static/ui/playlist_queue\.js\?v=\d+" defer></script>', response.text)
    assert playlist_js_response.status_code == 200
    assert "javascript" in playlist_js_response.headers["content-type"]
    scripts = re.findall(r'<script src="/static/ui/([\w.]+)\?v=\d+" defer></script>', response.text)
    previous = scripts.index("api_client.js")
    for asset in ("tv_remote_state.js", "tv_remote.js"):
        assert previous < scripts.index(asset) < scripts.index("app.js")
        previous = scripts.index(asset)
        script = client.get(f"/static/ui/{asset}")
        assert script.status_code == 200
        assert "javascript" in script.headers["content-type"]
    assert 'id="addPlaylistBtn"' in response.text
    assert re.search(r'<script src="/static/ui/jellyfin\.js\?v=\d+" defer></script>', response.text)
    assert re.search(r'<script src="/static/ui/plex\.js\?v=\d+" defer></script>', response.text)
    assert re.search(r'<link rel="stylesheet" href="/static/ui/iptv\.css\?v=\d+" />', response.text)
    assert re.search(r'<script src="/static/ui/iptv\.js\?v=\d+" defer></script>', response.text)
    assert re.search(
        r'<link rel="stylesheet" href="/static/ui/seerr\.css\?v=\d+" />', response.text
    )
    assert re.search(r'<script src="/static/ui/seerr\.js\?v=\d+" defer></script>', response.text)
    assert response.headers.get("cache-control") == "no-cache"
    assert "window.RELAYTV_IDLE_PANEL_CATALOG = " in response.text
    assert "<style>" not in response.text
    assert css_response.status_code == 200
    assert "text/css" in css_response.headers["content-type"]
    css = css_response.text
    assert jellyfin_css_response.status_code == 200
    assert plex_css_response.status_code == 200
    assert iptv_css_response.status_code == 200
    assert iptv_js_response.status_code == 200
    assert seerr_css_response.status_code == 200
    assert seerr_js_response.status_code == 200
    assert realtime_policy_response.status_code == 200
    assert "javascript" in realtime_policy_response.headers["content-type"]
    assert "createPolicy" in realtime_policy_response.text
    assert "text/css" in jellyfin_css_response.headers["content-type"]
    assert js_response.status_code == 200
    assert "javascript" in js_response.headers["content-type"]
    js = js_response.text
    assert jellyfin_js_response.status_code == 200
    assert "javascript" in jellyfin_js_response.headers["content-type"]
    assert plex_js_response.status_code == 200
    assert "javascript" in plex_js_response.headers["content-type"]
    assert "const IDLE_PANEL_CATALOG = window.RELAYTV_IDLE_PANEL_CATALOG || {};" in js
    assert "RelayTV" in response.text
    assert 'id="nowLangBtn"' in response.text
    assert 'id="nowSubLangBtn"' in response.text
    assert 'id="aboutBtn"' in response.text
    assert 'id="aboutBackdrop"' in response.text
    assert 'id="setIdleNotificationsEnabled"' in response.text
    assert 'id="setCecEnabled"' in response.text
    assert 'id="setCecStatus"' in response.text
    assert 'id="setCecAvailabilityHint"' in response.text
    assert 'id="setTvTakeoverEnabled"' in response.text
    assert 'id="setTvPauseOnInputChange"' in response.text
    assert 'id="setTvAutoResumeOnReturn"' in response.text
    assert "fetch('/tv/status')" in js
    assert "SETTINGS_TV_CONTROL_BASELINE" in js
    assert "Object.entries(tvControl).forEach" in js
    assert 'id="aboutGithubLink"' in response.text
    assert 'id="aboutVersionValue"' in response.text
    assert 'id="aboutRevisionValue"' in response.text
    assert 'id="aboutUpdateValue"' in response.text
    assert 'id="aboutChangelogLink"' in response.text
    assert 'id="aboutReleaseLink"' in response.text
    assert "https://github.com/mcgeezy/relaytv" in response.text
    assert 'id="aboutSupportLink"' in response.text
    assert "https://buymeacoffee.com/relaytv" in response.text
    assert "img.buymeacoffee.com/button-api" in response.text
    assert "function openAbout" in js
    assert "async function loadAboutInfo" in js
    assert "fetch('/app/info'" in js
    assert 'id="notifyBackdrop"' in response.text
    assert 'id="notifyOpenBtn"' in response.text
    assert 'id="notifyMenuBtn"' in response.text
    assert 'id="notifyCloseBtn"' in response.text
    assert '<span class="hdrActionLabel" data-i18n="header.browse">Browse</span>' in response.text
    assert '<span class="hdrActionLabel" data-i18n="header.add">Add</span>' in response.text
    assert '<span class="hdrActionLabel" data-i18n="header.tv">TV</span>' in response.text
    assert '<span class="hdrActionLabel" data-i18n="header.link">Link</span>' in response.text
    assert response.text.index('id="addBackdrop"') < response.text.index('id="notifyBackdrop"')
    assert response.text.index('id="notifyBackdrop"') < response.text.index('id="notifySection"')
    assert "function openNotifyModal()" in js
    assert "function closeNotifyModal(" in js
    assert "function syncBrowseLaunchButtons()" in js
    assert 'id="notifySection"' in response.text
    assert 'id="notifyTextInput"' in response.text
    assert 'id="notifyImageInput"' in response.text
    assert 'accept="image/*"' in response.text
    assert 'id="notifyImageUrlInput"' in response.text
    assert 'placeholder="Or paste image URL…"' in response.text
    assert 'id="notifyPositionSelect"' in response.text
    assert '<option value="top-left" selected data-i18n="notify.top_left">Top left</option>' in response.text
    assert 'id="notifyDurationInput"' in response.text
    assert 'id="notifySendBtn"' in response.text
    assert "async function submitNotificationToast()" in js
    assert (
        "const imageUrl = file ? await readNotifyImageDataUrl(file) : String(imageUrlEl?.value || '').trim();"
        in js
    )
    assert "await _fetchWithTimeout('/overlay'" in js
    assert "bindAboutUi();" in js
    assert 'class="nMetaRow"' in response.text
    assert 'id="nHeroArt"' in response.text
    assert 'id="nowStateDot"' in response.text
    assert "function _isNowPlayingLive(np)" in js
    assert "dvr && !dvrAtLive" in js
    assert 'id="nowUpNext"' in response.text
    assert 'id="upNextPlayBtn"' in response.text
    assert ".nowCard.isIdle .nIdleMsg{ display: block; }" in css
    assert ".nowCard.isLive:not(.hasDvr) .progress{ display: none; }" in css
    assert 'id="langBackdrop"' in response.text
    assert 'id="subLangBackdrop"' in response.text
    assert 'role="tablist"' in response.text
    assert 'role="tab"' in response.text
    assert 'id="remoteVolSlider"' in response.text
    assert 'id="remoteVolValue"' in response.text
    assert 'id="setUploadMaxSize"' in response.text
    assert 'id="setUploadRetentionHours"' in response.text
    assert 'id="setIdleDashboardEnabled"' in response.text
    assert 'id="setYtUseInvidious"' in response.text
    assert 'id="setIdleQrEnabled"' in response.text
    assert "_queueMenuItem(_t('common.remove', null, 'Remove')" in js
    assert "qDelBtn" not in js
    assert 'class="toggleSwitch"' in response.text
    assert 'data-idle-enable="${key}"' in js
    assert 'class="chk"' not in response.text
    assert ".settingsBody input.input:not([type])" in css
    assert ".settingsBody select.input{" in css
    assert ".settingsBody .btn," in css
    assert ".settingsBody .btn.sm{" in css
    assert "color:var(--txt)" not in css and "color: var(--txt)" not in css
    assert response.text.index('id="settingsBackdrop"') < response.text.index("</body>")
    assert 'class="settingsStickyHead"' in response.text
    assert 'class="secretFooterRow"' in response.text
    assert 'id="settingsCancelBtn"' in response.text
    assert "appearance:none;" in css
    assert "Show idle dashboard between plays" in response.text
    assert "Use Invidious server for YouTube playback" in response.text
    assert "Show connect QR in idle" in response.text
    assert "function _uploadBadge(item)" in js
    assert "function _uploadSummary(item)" in js
    assert "function _formatUploadSize(bytes)" in js
    assert "mediaBadge" in js
    assert "isUnavailable" in js
    assert "Upload removed" in js
    assert "onclick=\"post('/close')\"" in response.text
    assert "await post('/now_playing/clear');" in js
    assert "function _labelNowSubtitleLanguage" in js
    assert "function _renderNowSubtitleButton" in js
    assert "function _fetchNowSubtitleOptions" in js
    assert "function _renderNowSubtitleOptions" in js
    assert "function openNowSubtitleModal" in js
    assert "function bindNowSubtitleUi" in js
    assert "function _applyQueueSnapshot" in js
    assert "_applyQueueSnapshot(payload);" in js
    assert (
        "await post('/play_now', {url, playlist_mode:'video', preserve_current:true, preserve_to:'queue_front', resume_current:true, reason:'add_menu'});"
        in js
    )
    assert "play.disabled = !available;" in js
    assert "queue.disabled = !available;" in js
    assert 'id="setAboutGithubLink"' not in response.text
    assert 'id="setAboutSupportLink"' not in response.text


def test_health_endpoint() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_app_info_endpoint_reports_version_and_update_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_IMAGE_VERSION", "v0.1.0")
    monkeypatch.setenv("RELAYTV_IMAGE_REVISION", "abcdef1234567890")
    monkeypatch.setenv("RELAYTV_IMAGE_CREATED", "2026-06-28T00:00:00Z")
    monkeypatch.setenv("RELAYTV_IMAGE_SOURCE", "https://github.com/mcgeezy/relaytv")
    monkeypatch.setattr(
        app_info_routes,
        "_latest_release_from_github",
        lambda: (
            {
                "tag_name": "v0.2.0",
                "name": "v0.2.0",
                "html_url": "https://github.com/mcgeezy/relaytv/releases/tag/v0.2.0",
                "published_at": "2026-06-28T01:00:00Z",
            },
            "",
            123.0,
        ),
    )
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/app/info")

    assert response.status_code == 200
    payload = response.json()
    assert payload["name"] == "RelayTV"
    assert payload["version"] == "v0.1.0"
    assert payload["revision_short"] == "abcdef123456"
    assert payload["image_created"] == "2026-06-28T00:00:00Z"
    assert payload["changelog_url"] == "https://github.com/mcgeezy/relaytv/blob/main/CHANGELOG.md"
    assert (
        payload["current_release_url"] == "https://github.com/mcgeezy/relaytv/releases/tag/v0.1.0"
    )
    assert payload["latest_release"]["tag_name"] == "v0.2.0"
    assert payload["update_available"] is True


def test_entrypoint_enables_headless_remote_from_mode() -> None:
    env = {"RELAYTV_MODE": "headless"}

    container_entrypoint._normalize_runtime_defaults(env)

    assert env["RELAYTV_HEADLESS_REMOTE_ENABLED"] == "1"


def test_public_install_docs_offer_latest_without_full_image_variant() -> None:
    text = "\n".join(
        [
            (ROOT_DIR / "README.md").read_text(),
            (ROOT_DIR / "docs/INSTALL.md").read_text(),
        ]
    )

    assert "ghcr.io/mcgeezy/relaytv:latest" in text
    assert ":full" not in text
    assert "docker-image-full" not in text
    assert "suffix=-full" not in text


def test_main_ci_build_publishes_main_tag_not_release_latest() -> None:
    text = (ROOT_DIR / ".github/workflows/ci.yml").read_text()

    assert "ghcr.io/${{ github.repository }}:main" in text
    assert "ghcr.io/${{ github.repository }}:latest" not in text


def test_api_docs_include_app_info_endpoint() -> None:
    text = (ROOT_DIR / "docs/API.md").read_text()
    release_doc = (ROOT_DIR / "docs/RELEASE.md").read_text()

    assert "GET /app/info" in text
    assert "RELAYTV_UPDATE_CHECK_DISABLED=1" in release_doc


def test_first_party_source_files_have_spdx_headers() -> None:
    checked: list[Path] = []
    checked.extend((ROOT_DIR / "app/relaytv_app").glob("*.py"))
    checked.extend((ROOT_DIR / "app/relaytv_app/integrations").glob("*.py"))
    checked.extend((ROOT_DIR / "app/relaytv_app/routes").glob("*.py"))
    checked.extend((ROOT_DIR / "tests").glob("*.py"))
    checked.extend((ROOT_DIR / "scripts").glob("*.sh"))
    checked.append(ROOT_DIR / "install.sh")

    assert checked
    for path in checked:
        head = "\n".join(path.read_text().splitlines()[:3])
        assert "SPDX-License-Identifier: GPL-3.0-only" in head, str(path)


def test_api_docs_include_uploaded_media_endpoints() -> None:
    text = (ROOT_DIR / "docs/API.md").read_text()

    assert "POST /ingest/media" in text
    assert "POST /ingest/media/enqueue" in text
    assert "POST /ingest/media/play" in text
    assert "GET /media/uploads/{upload_id}/{filename}" in text
    assert "multipart/form-data" in text
    assert "uploads.max_size_gb" in text
    assert "uploads.retention_hours" in text


def test_pwa_brand_banner_png_asset_resolves_with_logo_fallback() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/pwa/brand/banner.png")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(("image/png", "image/svg+xml"))


def test_jellyfin_plugin_ingress_is_deprecated() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post(
        "/integrations/jellyfin/push", json={"item_id": "123", "play_command": "PlayNow"}
    )

    assert response.status_code == 410
    assert response.json() == {
        "detail": "jellyfin plugin ingress deprecated; use RelayTV native Jellyfin client or /integrations/jellyfin/command"
    }


def test_server_port_prefers_relaytv_port(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import config as app_config

    monkeypatch.setenv("RELAYTV_PORT", "8790")
    monkeypatch.setenv("PORT", "9000")
    assert app_config.server_port() == 8790
    monkeypatch.delenv("RELAYTV_PORT")
    assert app_config.server_port() == 9000
    monkeypatch.delenv("PORT")
    assert app_config.server_port() == 8787
    monkeypatch.setenv("RELAYTV_PORT", "bogus")
    assert app_config.server_port() == 8787


def test_container_entrypoint_binds_configured_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The bind port and every generated URL (mDNS, relay loopback) must come
    # from the same source: RELAYTV_PORT moving the URLs while uvicorn stays
    # on 8787 would point mpv at a dead /postlive port.
    from relaytv_app import container_entrypoint

    monkeypatch.setenv("RELAYTV_PORT", "8790")
    args = container_entrypoint._default_server_args()
    assert args[0] == "uvicorn"
    assert args[-2:] == ["--port", "8790"]
    monkeypatch.delenv("RELAYTV_PORT")
    monkeypatch.delenv("PORT", raising=False)
    assert container_entrypoint._default_server_args()[-2:] == ["--port", "8787"]


def test_notifications_capabilities_endpoint_includes_native_qt_deprecation_metadata() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/notifications/capabilities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["native_qt_idle_deprecated"] is True
    assert payload["native_qt_idle_status"] == "override_only"
    assert payload["native_qt_toasts_deprecated"] is True
    assert payload["native_qt_toasts_status"] == "override_only"


def test_status_endpoint_includes_native_qt_deprecation_metadata() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["native_qt_idle_deprecated"] is True
    assert payload["native_qt_idle_status"] == "override_only"
    assert payload["native_qt_toasts_deprecated"] is True
    assert payload["native_qt_toasts_status"] == "override_only"
    assert "qt_shell_supervisor_enabled" in payload
    assert "qt_shell_supervisor_last_action" in payload
    assert "qt_shell_display_boot_grace_remaining_sec" in payload


def test_pwa_weather_asset_resolves_google_icon_aliases() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/pwa/weather/partly_cloudy_day.svg?theme=dark")

    assert response.status_code == 200
    assert "image/svg+xml" in response.headers["content-type"]


def test_pwa_weather_asset_uses_theme_directory_when_available() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/pwa/weather/clear_day.svg?theme=light")

    assert response.status_code == 200
    assert "image/svg+xml" in response.headers["content-type"]


def test_smoke_suite_bounds_and_no_pr_grab_bags() -> None:
    smoke_file = TESTS_DIR / "test_smoke.py"
    smoke_line_count = len(smoke_file.read_text(encoding="utf-8").splitlines())
    assert smoke_line_count <= 600, (
        f"tests/test_smoke.py grew to {smoke_line_count} lines (max 600); "
        "add behavioral regressions to their owning test_<domain>.py module"
    )

    pr_grab_bags = sorted(
        path.name
        for path in TESTS_DIR.glob("*.py")
        if re.match(r"^test_pr[0-9].*\.py$", path.name)
    )
    assert pr_grab_bags == [], (
        f"PR-numbered grab-bag test files are forbidden ({pr_grab_bags}); "
        "place tests in behavioral test_<domain>.py modules"
    )
