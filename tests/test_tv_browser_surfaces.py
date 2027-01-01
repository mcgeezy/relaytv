# SPDX-License-Identifier: GPL-3.0-only
"""TV browser surfaces (/idle, /x11/overlay, X11 overlay runtime) and UI browse shells."""

from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import pytest
from fastapi.testclient import TestClient
from relaytv_app.main import create_app
from relaytv_app.config import runtime_config
from relaytv_app import api_auth, routes
from smoke_support import ROOT_DIR

pytestmark = pytest.mark.native


def test_ui_integration_shells_smoke() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/ui")
    js = client.get("/static/ui/app.js").text
    jellyfin_css = client.get("/static/ui/jellyfin.css").text
    jellyfin_js = client.get("/static/ui/jellyfin.js").text
    plex_css_response = client.get("/static/ui/plex.css")
    plex_js = client.get("/static/ui/plex.js").text
    seerr_js = client.get("/static/ui/seerr.js").text
    jellyfin_playwright = (ROOT_DIR / "scripts" / "jellyfin-ui-smoke.js").read_text(
        encoding="utf-8"
    )
    iptv_playwright = (ROOT_DIR / "scripts" / "iptv-ui-smoke.js").read_text(encoding="utf-8")
    seerr_playwright = (ROOT_DIR / "scripts" / "seerr-ui-smoke.js").read_text(encoding="utf-8")
    plex_playwright = (ROOT_DIR / "scripts" / "plex-ui-smoke.js").read_text(encoding="utf-8")

    assert 'id="jfActionStatus"' in response.text
    assert 'id="jellyfinOpenBtn"' in response.text
    assert 'id="jellyfinShell"' in response.text
    assert 'id="plexOpenBtn"' in response.text
    assert 'id="plexShell"' in response.text
    assert 'id="plexSearchInput"' in response.text
    assert 'id="seerrOpenBtn"' in response.text
    assert 'id="seerrShell"' in response.text
    assert 'id="seerrSearchInput"' in response.text
    assert 'id="seerrConnectBackdrop"' in response.text
    assert 'id="seerrConnectCode"' in response.text
    assert 'id="setSeerrEnabled"' in response.text
    assert 'id="setSeerrApiKey"' in response.text
    assert 'id="setSeerrClearApiKey"' in response.text
    assert 'id="setSeerrRequestMode"' in response.text
    assert "function loadPlexHome" in plex_js
    assert "function loadPlexLibraries" in plex_js
    assert "function openPlexDetail" in plex_js
    assert "function _plexMoveCardFocus" in plex_js
    assert "button.dataset.itemId = String(item.id || '');" in plex_js
    assert ".plexCard{display:flex;" in plex_css_response.text
    assert "flex-direction:column;" in plex_css_response.text
    assert "chromium.connect(wsEndpoint)" in plex_playwright
    assert "arrowMovedFocus" in plex_playwright
    assert "focusReturned" in plex_playwright
    assert "nestedInteractive" in plex_playwright
    assert '<option value="shared_admin" data-i18n="settings.shared_administrator_api">Shared administrator API</option>' in response.text
    assert '<option value="caller_session" data-i18n="settings.caller_specific_sign_in">Caller-specific sign-in</option>' in response.text
    assert "administrator API identity and may auto-approve" in js
    assert "function _seerrAbortBrowse" in seerr_js
    assert "new AbortController()" in seerr_js
    assert "const __SEERR_REQUEST_POLL_MS = 30000;" in seerr_js
    assert "document.visibilityState !== 'visible'" in seerr_js
    assert "image.loading = 'lazy';" in seerr_js
    assert "innerHTML" not in seerr_js
    assert "X-Api-Key" not in seerr_js
    assert "/integrations/seerr/session/quick-connect" in seerr_js
    assert "fetch('/seerr/playback'" in seerr_js
    assert "jellyfin_item_id" not in seerr_js
    assert "secret" not in seerr_js.lower()
    assert "chromium.connect(wsEndpoint)" in seerr_playwright
    assert "query === 'retired'" in seerr_playwright
    assert "nestedInteractive" in seerr_playwright
    assert 'id="jfSearchInput"' in response.text
    assert 'id="jfSwitchToPlexBtn"' in response.text
    assert 'id="plexSwitchToJfBtn"' in response.text
    assert 'id="jfDetailBackdrop"' in response.text
    assert (
        'role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="jfDetailTitle"'
        in response.text
    )
    assert 'id="jfSortSelect"' in response.text
    assert 'id="jfAlphaIndicator"' in response.text
    assert 'id="jfConnection"' in response.text
    assert 'class="jfWorkspace"' in response.text
    assert 'class="jfShellEyebrow" data-i18n="browse.jellyfin.relaytv_library">RelayTV library' in response.text
    assert 'id="setJfEnabled"' in response.text
    assert 'id="setJfSharedCastEnabled"' in response.text
    assert 'id="setJfClientHeading"' in response.text
    assert 'id="setJfCastHeading"' in response.text
    assert 'id="setJfApiKey"' in response.text
    assert 'id="setJfClearApiKey"' in response.text
    assert js.count("payload.jellyfin_api_key = jfClearApiKey ? '' : jfApiKey;") == 2
    assert js.count("jellyfin_auth_mode: jfAuthMode") == 2
    assert 'id="setJfClearPassword"' in response.text
    assert 'id="setJfStatus" class="sectionStatus unknown" data-i18n="common.disabled">Disabled</span>' in response.text
    assert (
        "_tt('settings.jf_status_shared_cast', null, 'Shared Cast')" in js
        and "_tt('settings.jf_status_cast_ready', null, 'Cast Ready')" in js
    )
    assert '<span data-i18n="settings.enable_prefix">Enable</span> <span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.integration_lower">integration</span>' in response.text
    assert 'id="jfSearchBtn"' not in response.text
    assert 'id="jfRefreshBtn"' not in response.text
    assert 'id="jfReconnectBtn"' not in response.text
    assert "function _jfSetActionStatus" in jellyfin_js
    assert "function _jfSetLaunchVisible" in jellyfin_js
    assert "function _jfCloseDetailPanel" in jellyfin_js
    assert 'class="jfShell jfModern hidden"' in response.text
    assert "function loadJellyfinMovies" in jellyfin_js
    assert "function loadJellyfinTvSeries" in jellyfin_js
    assert "function _jfPlayAllSeries" in jellyfin_js
    assert "function _jfSyncTabControls" in jellyfin_js
    assert "function _jfScheduleSearch" in jellyfin_js
    assert "function _jfBuildRowItemCard" in jellyfin_js
    assert "btn.classList.add(`jfType-${itemType.replace" in jellyfin_js
    assert "progressTrack.className = 'jfMediaProgress';" in jellyfin_js
    assert "function _jfBindImageFallback" in jellyfin_js
    assert "function _jfHasFiniteNumber" in jellyfin_js
    assert "id: 'tv_series_header'" in jellyfin_js
    assert "id: 'tv_season_chooser'" in jellyfin_js
    assert (
        "itTitle.textContent = itemType === 'episode' ? (subtitleText || _t('browse.jellyfin.type_episode', null, 'Episode')) : titleText;"
        in jellyfin_js
    )
    assert "itSub.textContent = itemType === 'episode' ? titleText : subtitleText;" in jellyfin_js
    assert "_jfBindImageFallback(thumb, [item.backdrop, item.poster_local" in jellyfin_js
    assert "mkBtn(_t('browse.jellyfin.queue_last', null, 'Queue Last'), 'play_last')" in jellyfin_js
    assert "params.get('jfui')" not in jellyfin_js
    assert "relaytv_jellyfin_ui" not in jellyfin_js
    assert "const __JF_CATALOG_PAGE_SIZE = 48;" in jellyfin_js
    assert "function _jfLoadNextCatalogPage" in jellyfin_js
    assert "new IntersectionObserver" in jellyfin_js
    assert "img.loading = 'lazy';" in jellyfin_js
    assert "qs.set('limit', String(__JF_CATALOG_PAGE_SIZE));" in jellyfin_js
    assert "qs.set('limit', String(__JF_CATALOG_LIMIT));" not in jellyfin_js
    assert "state.itemIds.has(itemId)" in jellyfin_js
    assert "function _jfAbortBrowseRequest" in jellyfin_js
    assert "const __JF_REQ_TIMEOUT_MS" in jellyfin_js
    assert "function _jfFetchWithTimeout" in jellyfin_js
    assert "touch-action: none;" in jellyfin_css
    assert ".jfCatalogSentinel{" in jellyfin_css
    assert ".jfModern .jfWorkspace{" in jellyfin_css
    assert ".jfModern .jfConnection{" in jellyfin_css
    assert ".jfModern .jfDetail{" in jellyfin_css
    assert ".jfMediaProgress{" in jellyfin_css
    assert ".jfSeriesHero{" in jellyfin_css
    assert ".jfSeasonModal{" in jellyfin_css
    assert ".jfModern .jfScroller:not(.jfCatalogScroller) .jfItem{" in jellyfin_css
    assert "chromium.connect(wsEndpoint)" in jellyfin_playwright
    assert "--${name}=" in jellyfin_playwright
    assert "nestedInteractive" in jellyfin_playwright
    assert "chromium.connect(wsEndpoint)" in iptv_playwright
    assert '[data-iptv-section="favorites"]' in iptv_playwright
    assert "nestedInteractive" in iptv_playwright
    assert "livePanel.position === 'LIVE'" in iptv_playwright
    assert "await fetch('/jellyfin/subtitle/select'" in js


def test_idle_page_uses_banner_brand_asset() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/idle")

    assert response.status_code == 200
    assert "/pwa/brand/banner.png" in response.text
    assert "/static/ui/i18n.js?v=" in response.text
    assert "__UI_ASSET_V__" not in response.text
    assert "html{font-size:clamp(12px,1.4815vmin,32px)}" in response.text
    assert ".time{font-size:8rem" in response.text
    assert "width:min(100%,70rem)" in response.text
    assert "root.style.setProperty('--idleQrSizePx', `${size / 16}rem`);" in response.text


@pytest.mark.parametrize("mode", ["autohide", "hidden", "visible"])
def test_idle_kiosk_capability_and_initial_cursor(monkeypatch, mode):
    secret = "operator-test-secret"
    monkeypatch.setenv("RELAYTV_PORT", "8787")
    monkeypatch.setenv("RELAYTV_API_TOKEN", secret)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", mode)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "765")
    monkeypatch.setattr(api_auth, "_DISMISS_TOKENS", {})
    runtime_config.refresh_from_env()
    app = create_app(testing=True)
    headers = {"Sec-Fetch-Dest": "document", "Host": "127.0.0.1:8787"}
    local = TestClient(app, client=("127.0.0.1", 1234), headers=headers)
    remote = TestClient(app, client=("192.168.1.5", 1234), headers=headers)
    kiosk = "/idle?kiosk=1"
    other = api_auth.issue_dismiss_token("qt_shell")
    token = api_auth.issue_dismiss_token("idle_browser")
    response = local.get(kiosk)
    assert response.status_code == 200
    html = response.text
    assert secret not in html and other not in html
    assert 'const managedKiosk = true;' in html
    assert f'const cursorMode = "{mode}";' in html
    assert "const cursorAutohideMs = 765;" in html
    assert ('<body class="cursor-hidden">' in html) == (mode != "visible")
    assert (token in html) == (mode != "hidden")
    assert ("const dismissEnabled = true;" in html) == (mode != "hidden")
    assert 'hidden aria-hidden="true" tabindex="-1"' in html
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    for host in ("localhost:8787", "[::1]:8787"):
        assert "const managedKiosk = true;" in local.get(kiosk, headers={"Host": host}).text
    previews = [
        local.get("/idle"), remote.get(kiosk), local.get("/idle?kiosk=0"),
        local.get(kiosk, headers={"Sec-Fetch-Dest": "iframe"}),
        local.get(kiosk, headers={"Host": "evil.example:8787"}),
        local.get(kiosk, headers={"Host": "localhost:9999"}),
        local.get(kiosk, headers={"Host": "127.0.0.1"}),
        TestClient(app, client=("127.0.0.1", 1234)).get(kiosk, headers={"Host": "localhost:8787"}),
    ]
    api_auth.revoke_dismiss_token("idle_browser")
    previews.append(local.get(kiosk))
    for preview in previews:
        assert preview.status_code == 200
        assert "content-security-policy" not in preview.headers
        assert "const managedKiosk = false;" in preview.text
        assert "const dismissEnabled = false;" in preview.text
        assert '<body class="">' in preview.text
        assert all(value not in preview.text for value in (secret, token, other))


def test_overlay_playback_visibility_prefers_session_and_transition_signals() -> None:
    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/x11/overlay")

    assert response.status_code == 200
    assert "function overlayPlaybackVisible(state)" in response.text
    assert "if (sessionState === 'closed') return false;" in response.text
    assert "j.native_qt_mpv_runtime_stream_loaded === true" in response.text
    assert "j.transition_in_progress === true" in response.text
    assert "return qtRuntimeActive || sessionActive;" in response.text
    assert "function updateOverlayToastScale()" in response.text
    assert "function idleDashboardEnabled(state)" in response.text
    assert "state.idle_dashboard_enabled === false" in response.text
    assert '<iframe class="idleFrame" src="about:blank"' in response.text
    assert "Math.min(vw / 1920, vh / 1080)" in response.text
    assert "--toast-width" in response.text
    assert "root.style.setProperty(name, `${Math.round(Number(base) * scale)}px`);" in response.text


def test_x11_overlay_enabled_by_idle_notifications_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import x11_overlay

    monkeypatch.delenv("RELAYTV_X11_OVERLAY", raising=False)
    monkeypatch.delenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(
        routes.state,
        "get_settings",
        lambda: {"idle_notifications_enabled": True, "idle_dashboard_enabled": False},
    )

    assert x11_overlay.overlay_enabled() is True


def test_x11_overlay_default_disabled_when_idle_dashboard_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import x11_overlay

    monkeypatch.delenv("RELAYTV_X11_OVERLAY", raising=False)
    monkeypatch.delenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", raising=False)
    runtime_config.refresh_from_env()
    monkeypatch.setattr(
        routes.state,
        "get_settings",
        lambda: {"idle_notifications_enabled": True, "idle_dashboard_enabled": True},
    )

    assert x11_overlay.overlay_enabled() is False


def test_x11_overlay_can_be_disabled_with_idle_notifications_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import x11_overlay

    monkeypatch.delenv("RELAYTV_X11_OVERLAY", raising=False)
    monkeypatch.setenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", "0")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(
        routes.state,
        "get_settings",
        lambda: {"idle_notifications_enabled": True, "idle_dashboard_enabled": False},
    )

    assert x11_overlay.overlay_enabled() is False


def test_x11_overlay_honors_explicit_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import x11_overlay

    monkeypatch.setenv("RELAYTV_X11_OVERLAY", "0")
    monkeypatch.setenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setattr(routes.state, "get_settings", lambda: {"idle_notifications_enabled": True})

    assert x11_overlay.overlay_enabled() is False


def test_x11_overlay_click_through_defaults_on() -> None:
    text = (ROOT_DIR / "app/relaytv_app/overlay_app.py").read_text()
    assert 'os.getenv("RELAYTV_OVERLAY_CLICKTHROUGH", "1")' in text


def test_x11_overlay_uses_qt_fallback_when_gtk_unavailable() -> None:
    text = (ROOT_DIR / "app/relaytv_app/overlay_app.py").read_text()
    assert "GTK/WebKitGTK overlay backend unavailable; trying Qt WebEngine fallback." in text
    assert "from PySide6.QtWebEngineWidgets import QWebEngineView" in text
    assert "Qt.WA_TransparentForMouseEvents" in text
    assert "view.page().setBackgroundColor(Qt.transparent)" in text
    assert "RELAYTV_QT_OVERLAY_SOFTWARE" in text
    assert "--disable-gpu-compositing" in text


def test_x11_overlay_launch_forces_xcb_with_clickthrough(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from relaytv_app import x11_overlay

    calls: list[dict] = []

    class DummyProc:
        def poll(self):
            return None

    def fake_popen(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return DummyProc()

    monkeypatch.setattr(x11_overlay, "_OVERLAY_PROC", None)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("RELAYTV_X11_OVERLAY", "1")
    monkeypatch.setenv("RELAYTV_API_TOKEN", "private")
    monkeypatch.setenv("RELAYTV_OVERLAY_LOG", str(tmp_path / "overlay.log"))

    x11_overlay.start_overlay()

    assert len(calls) == 1
    env = calls[0]["kwargs"]["env"]
    assert "RELAYTV_API_TOKEN" not in env and os.environ["RELAYTV_API_TOKEN"] == "private"
    assert env["QT_QPA_PLATFORM"] == "xcb"
    assert env["XDG_SESSION_TYPE"] == "x11"
    assert env["RELAYTV_OVERLAY_CLICKTHROUGH"] == "1"
    assert "WAYLAND_DISPLAY" not in env

    x11_overlay._OVERLAY_PROC = None


def test_x11_overlay_launch_repairs_stale_xauthority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from relaytv_app import x11_overlay

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    stale_xauthority = tmp_path / ".Xauthority"
    stale_xauthority.write_text("stale")
    valid_xauthority = runtime_dir / ".mutter-Xwaylandauth.TEST"
    valid_xauthority.write_text("auth")
    os.utime(stale_xauthority, (1000, 1000))
    os.utime(valid_xauthority, (2000, 2000))
    calls: list[dict] = []

    class DummyProc:
        def poll(self):
            return None

    def fake_popen(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return DummyProc()

    monkeypatch.setattr(x11_overlay, "_OVERLAY_PROC", None)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XAUTHORITY", str(stale_xauthority))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("RELAYTV_X11_OVERLAY", "1")
    monkeypatch.setenv("RELAYTV_OVERLAY_LOG", str(tmp_path / "overlay.log"))

    x11_overlay.start_overlay()

    assert calls[0]["kwargs"]["env"]["XAUTHORITY"] == str(valid_xauthority)

    x11_overlay._OVERLAY_PROC = None


def test_idle_settings_sync_starts_dashboard_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure_calls: list[dict[str, object]] = []
    notification_calls: list[bool] = []
    overlay_stops: list[bool] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes, "_idle_dashboard_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes, "_idle_notifications_enabled_for_player", lambda: False)
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        routes.player, "ensure_qt_shell_idle", lambda **kwargs: ensure_calls.append(dict(kwargs))
    )
    monkeypatch.setattr(
        routes,
        "_ensure_notification_surface",
        lambda wait_for_subscriber=False: notification_calls.append(bool(wait_for_subscriber)),
    )
    monkeypatch.setattr(routes.x11_overlay, "stop_overlay", lambda: overlay_stops.append(True))

    routes._sync_idle_visual_surfaces_after_settings()

    assert ensure_calls == [{"force": True}]
    assert notification_calls == [False]
    assert overlay_stops == [True]


def test_idle_dashboard_inline_script_is_valid_javascript() -> None:
    node = shutil.which("node")
    assert node is not None, "node is required by the JavaScript quality gates"
    scripts = re.findall(r"<script>(.*?)</script>", routes._idle_html(), re.S)
    assert scripts

    for script in scripts:
        result = subprocess.run(
            [node, "--check", "-"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_overlay_toast_glass_layout_copy_splitting_and_exit_lifecycle() -> None:
    node = shutil.which("node")
    assert node is not None, "node is required by the JavaScript quality gates"
    html = routes.x11_overlay_page().body.decode()
    assert "@keyframes toastEnter" in html
    assert "@keyframes toastExit" in html
    assert "backdrop-filter" not in html  # software-mode WebEngine 60fps guard

    script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    toast_fn_block = script[
        script.index("let _toastSvgSeq = 0;") : script.index("async function loadOverlayRealtimeCapabilities")
    ]
    helpers_start = toast_fn_block.index("const _knownPrefixTitles")
    svg_block = toast_fn_block[: toast_fn_block.index("const overlayAllowToastImages")]
    add_toast_block = toast_fn_block[helpers_start:]

    harness = (
        """
const timers = [];
const setTimeout = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
const clearTimeout = () => {};
class FakeEl {
  constructor(tag) {
    this.tagName = tag;
    this.className = '';
    this.textContent = '';
    this.innerHTML = '';
    this.children = [];
    this.attributes = {};
    this.classList = {
      add: (...cls) => {
        const set = new Set(this.className.split(/\\s+/).filter(Boolean));
        cls.forEach(c => set.add(c));
        this.className = Array.from(set).join(' ');
      },
      remove: (...cls) => {
        const drop = new Set(cls);
        this.className = this.className.split(/\\s+/).filter(c => c && !drop.has(c)).join(' ');
      }
    };
  }
  append(...els) { els.forEach(e => this.appendChild(e)); }
  appendChild(el) { el.parent = this; this.children.push(el); return el; }
  prepend(el) { el.parent = this; this.children.unshift(el); return el; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  removeAttribute(k) { delete this.attributes[k]; }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(c => c !== this);
    }
  }
}
const rootEl = new FakeEl('div');
const document = {
  createElement: (tag) => new FakeEl(tag),
  getElementById: (id) => (id === 'toasts' ? rootEl : null),
};
const overlayAllowToastImages = true;
const states = [];
const _overlayToastCount = () => rootEl.children.length;
const reportOverlayState = (state, reason) => states.push({state, reason, count: _overlayToastCount()});
const $ = (id) => document.getElementById(id);
"""
        + svg_block
        + "\n"
        + add_toast_block
        + """
addToast({title: 'Smart Home System', text: 'Front door camera detected motion.', icon: 'camera', image_url: '/thumbs/cam.jpg', duration: 4.5});
const first = rootEl.children[0];
const tile = first.children[0].children[0];
const content = first.children[0].children[1];
const mediaWrap = first.children[1];
const mediaImg = mediaWrap ? mediaWrap.children[0] : null;
if (mediaImg && mediaImg.onload) mediaImg.onload();
const explicitSnap = {
  rootClass: rootEl.className,
  toastClass: first.className,
  tileClass: tile.className,
  hasSvg: tile.innerHTML.includes('<svg'),
  mediaWrapClass: mediaWrap ? mediaWrap.className : '',
  mediaImgClass: mediaImg ? mediaImg.className : '',
  title: content.children[0] ? content.children[0].textContent : '',
  body: content.children[1] ? content.children[1].textContent : '',
};

const colonCopy = resolveToastCopy({text: 'Playing now: Big Buck Bunny'});
const singleCopy = resolveToastCopy({text: 'Doorbell motion detected'});

// Trigger dwell timer (not image 4000ms timer -> find 4500ms timer)
const dwellTimer = timers.find(t => t.ms === 4500);
dwellTimer.fn();
const exitingClass = first.className;
const removeTimer = timers[timers.length - 1];
removeTimer.fn();

console.log(JSON.stringify({
  explicitSnap,
  colonCopy,
  singleCopy,
  exitingClass,
  removeMs: removeTimer.ms,
  remainingChildren: rootEl.children.length,
  states,
}));
"""
    )
    result = subprocess.run(
        [node, "-"],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["explicitSnap"] == {
        "rootClass": "toasts top-left",
        "toastClass": "toast has-media",
        "tileClass": "toastTile",
        "hasSvg": True,
        "mediaWrapClass": "toastMedia ready",
        "mediaImgClass": "toastImg",
        "title": "Smart Home System",
        "body": "Front door camera detected motion.",
    }
    assert out["colonCopy"] == {"title": "Playing Now", "body": "Big Buck Bunny"}
    assert out["singleCopy"] == {"title": "Doorbell motion detected", "body": ""}
    assert "is-exiting" in out["exitingClass"]
    assert out["removeMs"] >= 560
    assert out["remainingChildren"] == 0
    assert [s["state"] for s in out["states"]] == ["displaying", "draining", "connected"]


def test_notification_surface_does_not_start_x11_overlay_when_qt_shell_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(routes, "_idle_notifications_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes, "_idle_dashboard_enabled_for_player", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(routes.x11_overlay, "start_overlay", lambda: calls.append("start_overlay"))
    monkeypatch.setattr(routes.x11_overlay, "stop_overlay", lambda: calls.append("stop_overlay"))
    monkeypatch.setattr(routes.x11_overlay, "overlay_running", lambda: False)
    monkeypatch.setattr(
        routes.player, "ensure_qt_shell_idle", lambda **kwargs: calls.append("ensure_qt")
    )

    routes._ensure_notification_surface(wait_for_subscriber=False)

    assert calls == ["stop_overlay"]
