# SPDX-License-Identifier: GPL-3.0-only
"""Tests for Phase 2 TV idle localization, smoked-glass toasts, and container fonts."""

from __future__ import annotations

import ast
import base64
import json
import locale as posix_locale
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from relaytv_app import i18n, player, qt_shell_app, routes, state
from relaytv_app.config import runtime_config
from relaytv_app.main import create_app
from relaytv_app.routes import playback as playback_routes
from relaytv_app.routes import queue as queue_routes
from relaytv_app.routes import uploads as upload_routes

REPO_ROOT = Path(__file__).resolve().parent.parent
EN_CATALOG_PATH = REPO_ROOT / "app" / "relaytv_app" / "static" / "locales" / "en.json"


def _extract_inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, re.S)


def _extract_bootstrap_json(script: str) -> dict[str, object]:
    match = re.search(r"window\.RELAYTV_I18N\s*=\s*(\{.*?\});\s*\n", script, re.S)
    assert match is not None, "window.RELAYTV_I18N bootstrap assignment not found"
    return json.loads(match.group(1))


def test_idle_and_overlay_pages_inject_locale_dir_bootstrap_and_pass_node_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = shutil.which("node")
    assert node is not None, "node is required by the JavaScript quality gates"

    client = TestClient(create_app(testing=True))

    # Default (auto -> en, ltr)
    idle_res = client.get("/idle")
    assert idle_res.status_code == 200
    assert '<html lang="en" dir="ltr">' in idle_res.text
    idle_scripts = _extract_inline_scripts(idle_res.text)
    assert len(idle_scripts) == 1
    idle_boot = _extract_bootstrap_json(idle_scripts[0])
    assert idle_boot["locale"] == "en"
    assert idle_boot["dir"] == "ltr"
    assert idle_boot["clock_format"] == "auto"
    assert idle_boot["messages"]["tv.idle.status_idle"] == "Idle"
    assert idle_boot["messages"]["tv.idle.dashboard_subtitle"] == "RelayTV Idle Dashboard"

    chk_idle = subprocess.run(
        [node, "--check", "-"],
        input=idle_scripts[0],
        text=True,
        capture_output=True,
        check=False,
    )
    assert chk_idle.returncode == 0, chk_idle.stderr

    overlay_res = client.get("/x11/overlay")
    assert overlay_res.status_code == 200
    assert '<html lang="en" dir="ltr">' in overlay_res.text
    overlay_scripts = _extract_inline_scripts(overlay_res.text)
    assert len(overlay_scripts) == 1
    overlay_boot = _extract_bootstrap_json(overlay_scripts[0])
    assert overlay_boot["locale"] == "en"
    assert overlay_boot["dir"] == "ltr"

    chk_overlay = subprocess.run(
        [node, "--check", "-"],
        input=overlay_scripts[0],
        text=True,
        capture_output=True,
        check=False,
    )
    assert chk_overlay.returncode == 0, chk_overlay.stderr

    # Explicit RTL TV locale + 24h clock format via settings
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"locale": "ar", "clock_format": "24h"},
    )
    rtl_idle = client.get("/idle")
    assert '<html lang="ar" dir="rtl">' in rtl_idle.text
    rtl_boot = _extract_bootstrap_json(_extract_inline_scripts(rtl_idle.text)[0])
    assert rtl_boot["locale"] == "ar"
    assert rtl_boot["dir"] == "rtl"
    assert rtl_boot["clock_format"] == "24h"

    rtl_overlay = client.get("/x11/overlay")
    assert '<html lang="ar" dir="rtl">' in rtl_overlay.text
    rtl_overlay_boot = _extract_bootstrap_json(_extract_inline_scripts(rtl_overlay.text)[0])
    assert rtl_overlay_boot["locale"] == "ar"
    assert rtl_overlay_boot["dir"] == "rtl"

    # Hebrew is RTL too, and legacy Android "iw" resolves to "he".
    for configured in ("he", "iw-IL"):
        monkeypatch.setattr(
            state,
            "get_settings",
            lambda configured=configured: {"locale": configured, "clock_format": "24h"},
        )
        for path in ("/idle", "/x11/overlay"):
            page = client.get(path)
            assert re.search(r'<html lang="he(-IL)?" dir="rtl">', page.text), (configured, path)
            boot = _extract_bootstrap_json(_extract_inline_scripts(page.text)[0])
            assert boot["locale"].split("-")[0] == "he"
            assert boot["dir"] == "rtl"
            assert boot["messages"]["tv.idle.status_idle"] == "במצב המתנה"

    # Pseudo-locale server first-paint localization when enabled
    monkeypatch.setenv("RELAYTV_I18N_PSEUDO", "1")
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"locale": "x-pseudo", "clock_format": "12h"},
    )
    pseudo_idle = client.get("/idle")
    assert '<html lang="x-pseudo" dir="ltr">' in pseudo_idle.text
    pseudo_boot = _extract_bootstrap_json(_extract_inline_scripts(pseudo_idle.text)[0])
    assert pseudo_boot["locale"] == "x-pseudo"
    assert pseudo_boot["clock_format"] == "12h"
    assert pseudo_boot["messages"]["tv.idle.status_idle"] != "Idle"
    assert pseudo_boot["messages"]["tv.idle.dashboard_subtitle"] in pseudo_idle.text


def test_idle_inline_script_formats_clock_date_weather_and_live_switches_locale() -> None:
    node = shutil.which("node")
    assert node is not None, "node is required by the JavaScript quality gates"

    html = routes.idle_page().body.decode("utf-8")
    script = _extract_inline_scripts(html)[0]
    # Replace server-now/offset constants so clock math is 100% deterministic:
    # 2026-11-28T19:05:00Z with -300 min (-5h) offset => 2026-11-28 14:05 local TV time!
    fixed_utc_ms = 1795892700000  # 2026-11-28T19:05:00.000Z (Saturday)
    script_under_test = re.sub(
        r"const CLOCK_OFFSET_MINUTES = Number\([^)]+\) \|\| 0;",
        "const CLOCK_OFFSET_MINUTES = -300;",
        script,
    )
    script_under_test = re.sub(
        r"const SERVER_NOW_MS = Number\([^)]+\) \|\| Date\.now\(\);",
        f"const SERVER_NOW_MS = {fixed_utc_ms};",
        script_under_test,
    )

    harness = (
        f"""
const FIXED_NOW = {fixed_utc_ms};
Date.now = () => FIXED_NOW;
const setInterval = () => 1;
const setTimeout = () => 1;
class FakeNode {{
  constructor(id='') {{
    this.id = id;
    this.textContent = '';
    this.innerHTML = '';
    this.src = '';
    this.className = '';
    this.attrs = {{}};
    this.style = {{ setProperty(k, v) {{ this[k] = v; }} }};
    this.classList = {{
      add: () => {{}},
      remove: () => {{}},
      toggle: () => {{}},
    }};
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] || null; }}
  appendChild() {{}}
}}
const nodes = {{
  clock: new FakeNode('clock'),
  date: new FakeNode('date'),
  urls: new FakeNode('urls'),
  weatherHeroPanel: new FakeNode('weatherHeroPanel'),
  forecastStrip: new FakeNode('forecastStrip'),
  idleDeviceName: new FakeNode('idleDeviceName'),
  now: new FakeNode('now'),
  idleFooterMeta: new FakeNode('idleFooterMeta'),
  idleDismissBtn: new FakeNode('idleDismissBtn'),
  idleQrWrap: new FakeNode('idleQrWrap'),
  idleQrImg: new FakeNode('idleQrImg'),
  idleQrLabel: new FakeNode('idleQrLabel'),
  timePanel: new FakeNode('timePanel'),
}};
const docEl = {{ lang: 'en', dir: 'ltr', style: {{ setProperty() {{}} }} }};
const document = {{
  documentElement: docEl,
  body: new FakeNode('body'),
  getElementById: (id) => nodes[id] || null,
  querySelector: (sel) => (sel === '.timePanel' ? nodes.timePanel : null),
  createElement: () => new FakeNode(),
}};
const window = globalThis;
window.document = document;
window.matchMedia = () => ({{ matches: false }});

let currentSettings = {{
  device_name: 'Wohnzimmer TV',
  locale: 'auto',
  clock_format: 'auto',
  idle_qr_enabled: false,
  idle_panels: {{ weather: {{ enabled: true, layout: 'split' }} }},
  weather: {{ units: 'metric', forecast_days: 3, location_name: '' }},
}};
let currentStatus = {{
  state: 'playing',
  playing: true,
  paused: false,
  now_playing: {{ title: 'Alpen Dokumentation' }},
}};
const deCatalog = {{
  'tv.idle.dashboard_subtitle': 'RelayTV Ruhebildschirm',
  'tv.idle.dismiss_screen': 'Ruhebildschirm schließen und deaktivieren',
  'tv.idle.scan_qr_alt': 'QR-Code für Fernbedienung scannen',
  'tv.idle.status_idle': 'Bereit',
  'tv.idle.status_now_playing': 'Läuft gerade: {{title}}',
  'tv.idle.status_paused': 'Pausiert: {{title}}',
  'tv.idle.status_ended': 'Beendet: {{title}}',
  'tv.weather.clear': 'Klar',
  'tv.weather.feels_like': 'Gefühlt {{temp}}',
  'tv.weather.wind': 'Wind {{speed}} {{unit}}',
  'tv.weather.rain_chance': 'Regen {{percent}}%',
  'tv.weather.local_forecast': 'Lokale Vorhersage',
  'tv.weather.live_forecast_unavailable': 'Live-Vorhersage nicht verfügbar',
}};
const fetchedUrls = [];
globalThis.fetch = async (url) => {{
  fetchedUrls.push(String(url));
  if (String(url).startsWith('/settings')) {{
    return {{ ok: true, json: async () => currentSettings }};
  }}
  if (String(url).startsWith('/status')) {{
    return {{ ok: true, json: async () => currentStatus }};
  }}
  if (String(url).startsWith('/x11/host_urls')) {{
    return {{ ok: true, json: async () => ({{ public_urls: [] }}) }};
  }}
  if (String(url).includes('/static/locales/de.json')) {{
    return {{ ok: true, json: async () => deCatalog }};
  }}
  if (String(url).includes('api.open-meteo.com')) {{
    return {{
      ok: true,
      json: async () => ({{
        current: {{
          temperature_2m: 18.2,
          apparent_temperature: 17.0,
          wind_speed_10m: 12.4,
          weather_code: 0,
          is_day: 1,
        }},
        daily: {{
          time: ['2026-11-28', '2026-11-29', '2026-11-30'],
          temperature_2m_max: [19, 16, 14],
          temperature_2m_min: [10, 8, 6],
          weather_code: [0, 0, 0],
          precipitation_probability_max: [15, 40, 10],
          wind_speed_10m_max: [14, 20, 12],
        }},
      }}),
    }};
  }}
  return {{ ok: false, status: 404, json: async () => ({{}}) }};
}};
"""
        + script_under_test
        + """
(async () => {
  // Register 'de' and 'ar' in supported; 'de.json' succeeds while 'ar.json' returns 404
  // to verify failed-fetch live switching resets stale German messages back to English!
  __i18nState.supported.push({ code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' });
  __i18nState.supported.push({ code: 'ar', native_name: 'العربية', dir: 'rtl', plural_rule: 'ar' });
  await refresh();
  const enSnap = {
    clock: nodes.clock.textContent,
    date: nodes.date.textContent,
    now: nodes.now.textContent,
    heroHtml: nodes.weatherHeroPanel.innerHTML,
  };

  // Switch live to German + 24h clock + paused state
  __cachedSettingsAt = 0;
  currentSettings = Object.assign({}, currentSettings, { locale: 'de', clock_format: '24h' });
  currentStatus = { state: 'paused', playing: false, paused: true, now_playing: { title: 'Alpen Dokumentation' } };
  await refresh();
  const deSnap = {
    lang: docEl.lang,
    dir: docEl.dir,
    clock: nodes.clock.textContent,
    date: nodes.date.textContent,
    now: nodes.now.textContent,
    subtitle: nodes.idleFooterMeta.textContent,
    qrAlt: nodes.idleQrImg.getAttribute('alt'),
    dismissLabel: nodes.idleDismissBtn.getAttribute('aria-label'),
    dismissTitle: nodes.idleDismissBtn.getAttribute('title'),
    heroHtml: nodes.weatherHeroPanel.innerHTML,
    forecastHtml: nodes.forecastStrip.innerHTML,
  };

  // Switch live to Arabic + ended state
  __cachedSettingsAt = 0;
  currentSettings = Object.assign({}, currentSettings, { locale: 'ar', clock_format: '24h' });
  currentStatus = { state: 'closed', playing: false, paused: false, now_playing: { title: 'Alpen Dokumentation' } };
  await refresh();
  const arSnap = {
    lang: docEl.lang,
    dir: docEl.dir,
    clock: nodes.clock.textContent,
    now: nodes.now.textContent,
    subtitle: nodes.idleFooterMeta.textContent,
    catalogLocale: __i18nState.catalogLocale,
  };

  console.log(JSON.stringify({ enSnap, deSnap, arSnap, fetchedUrls }));
})();
"""
    )
    proc = subprocess.run(
        [node, "-"],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])

    # Offset -300 min from 19:05 UTC => 2:05 PM in English 12h, Saturday November 28
    assert "2:05" in result["enSnap"]["clock"]
    assert "Saturday" in result["enSnap"]["date"] and "November" in result["enSnap"]["date"]
    assert result["enSnap"]["now"] == "Now Playing: Alpen Dokumentation"
    assert "Feels 17°C" in result["enSnap"]["heroHtml"]
    assert "Local forecast" in result["enSnap"]["heroHtml"]

    # Live switch to German fetched /static/locales/de.json and updated DOM in place
    assert any("/static/locales/de.json" in u for u in result["fetchedUrls"])
    assert result["deSnap"]["lang"] == "de"
    assert result["deSnap"]["dir"] == "ltr"
    assert result["deSnap"]["clock"] == "14:05"
    assert "Samstag" in result["deSnap"]["date"] and "November" in result["deSnap"]["date"]
    assert result["deSnap"]["now"] == "Pausiert: Alpen Dokumentation"
    assert result["deSnap"]["subtitle"] == "RelayTV Ruhebildschirm"
    assert result["deSnap"]["qrAlt"] == "QR-Code für Fernbedienung scannen"
    assert result["deSnap"]["dismissLabel"] == "Ruhebildschirm schließen und deaktivieren"
    assert result["deSnap"]["dismissTitle"] == result["deSnap"]["dismissLabel"]
    assert "Klar" in result["deSnap"]["heroHtml"]
    assert "Gefühlt 17°C" in result["deSnap"]["heroHtml"]
    assert "Lokale Vorhersage" in result["deSnap"]["heroHtml"]
    assert "Regen 15%" in result["deSnap"]["forecastHtml"]

    # Live switch to Arabic flips document direction to RTL and, because ar.json
    # returns 404, resets stale German catalog strings back to English fallback.
    assert any("/static/locales/ar.json" in u for u in result["fetchedUrls"])
    assert result["arSnap"]["lang"] == "ar"
    assert result["arSnap"]["dir"] == "rtl"
    assert result["arSnap"]["catalogLocale"] == "en"
    assert result["arSnap"]["now"] == "Ended: Alpen Dokumentation"
    assert result["arSnap"]["subtitle"] == "RelayTV Idle Dashboard"


def test_x11_overlay_script_handles_unicode_prefixes_rtl_and_image_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = shutil.which("node")
    assert node is not None
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"locale": "ar", "clock_format": "auto"},
    )
    html = routes.x11_overlay_page().body.decode("utf-8")
    script = _extract_inline_scripts(html)[0]
    boot_line = script.splitlines()[1]
    toast_fn_block = script[
        script.index("let _toastSvgSeq = 0;") : script.index(
            "async function loadOverlayRealtimeCapabilities"
        )
    ]
    helpers_start = toast_fn_block.index("const _knownPrefixTitles")
    svg_block = toast_fn_block[: toast_fn_block.index("const overlayAllowToastImages")]
    add_toast_block = toast_fn_block[helpers_start:]

    harness = (
        """
const window = globalThis;
const setTimeout = () => 1;
const clearTimeout = () => {};
class FakeEl {
  constructor() { this.children = []; this.className = ''; this.textContent = ''; this.innerHTML = ''; this.dir = ''; this.classList = { add(){}, remove(){} }; }
  append(...els) { this.children.push(...els); }
  appendChild(el) { this.children.push(el); return el; }
  prepend(el) { this.children.unshift(el); }
}
const rootEl = new FakeEl();
const document = {
  documentElement: { dir: 'rtl' },
  createElement: () => new FakeEl(),
  getElementById: (id) => (id === 'toasts' ? rootEl : null),
};
const overlayAllowToastImages = false;
const _overlayToastCount = () => rootEl.children.length;
const reportOverlayState = () => {};
const $ = (id) => document.getElementById(id);
"""
        + boot_line
        + "\n"
        + svg_block
        + "\n"
        + add_toast_block
        + """
window.RELAYTV_I18N.messages['tv.toast.image_fallback'] = '[صورة]';
const esSplit = resolveToastCopy({ text: 'Añadido a la cola: Película Uno' });
const jaSplit = resolveToastCopy({ text: '再生中：テスト動画' });
const imgOnly = resolveToastCopy({ text: '', image_url: '/thumbs/a.jpg' });
addToast({ text: 'قيد التشغيل الآن: فيلم', position: 'top-left' });
console.log(JSON.stringify({
  esSplit,
  jaSplit,
  imgOnly,
  toastDir: rootEl.children[0].dir,
  rootClass: rootEl.className,
}));
"""
    )
    proc = subprocess.run([node, "-"], input=harness, text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    assert out["esSplit"] == {"title": "Añadido a la cola", "body": "Película Uno"}
    assert out["jaSplit"] == {"title": "再生中", "body": "テスト動画"}
    assert out["imgOnly"] == {"title": "[صورة]", "body": ""}
    assert out["toastDir"] == "rtl"
    assert out["rootClass"] == "toasts top-left"


def test_qt_shell_clock_date_weekday_and_rtl_helpers_across_locales(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guardrail: TV formatting must NEVER call POSIX locale.setlocale().
    monkeypatch.setattr(
        posix_locale,
        "setlocale",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("POSIX locale.setlocale() must never be called")
        ),
    )

    sample = datetime(2026, 11, 28, 14, 5, 0)  # Saturday, November 28, 14:05
    midnight = datetime(2026, 11, 28, 0, 5, 0)

    # Clock formatting across en, de, es, ja, ar and auto / 12h / 24h
    # Native QLocale uses a narrow space before AM/PM and Arabic-Indic digits.
    # The pure Python fallback uses ASCII spacing and digits.
    native = qt_shell_app._qt_locale_classes() is not None
    en_auto = qt_shell_app.format_native_idle_clock(sample, locale="en", clock_format="auto")
    assert en_auto == ("2:05\u202fPM" if native else "2:05 PM")
    assert qt_shell_app.format_native_idle_clock(sample, locale="en", clock_format="12h") == "2:05 PM"
    assert qt_shell_app.format_native_idle_clock(sample, locale="en", clock_format="24h") == "14:05"
    assert qt_shell_app.format_native_idle_clock(midnight, locale="en", clock_format="12h") == "12:05 AM"
    assert qt_shell_app.format_native_idle_clock(midnight, locale="en", clock_format="24h") == "00:05"

    assert qt_shell_app.format_native_idle_clock(sample, locale="de", clock_format="auto") == "14:05"
    assert "2:05" in qt_shell_app.format_native_idle_clock(sample, locale="de", clock_format="12h")
    assert qt_shell_app.format_native_idle_clock(sample, locale="de", clock_format="24h") == "14:05"

    assert qt_shell_app.format_native_idle_clock(sample, locale="es", clock_format="auto") == "14:05"
    assert "2:05" in qt_shell_app.format_native_idle_clock(sample, locale="es", clock_format="12h")
    assert qt_shell_app.format_native_idle_clock(sample, locale="es", clock_format="24h") == "14:05"

    assert qt_shell_app.format_native_idle_clock(sample, locale="ja", clock_format="auto") == "14:05"
    ja_12h = qt_shell_app.format_native_idle_clock(sample, locale="ja", clock_format="12h")
    assert "2:05" in ja_12h and "午後" in ja_12h
    assert qt_shell_app.format_native_idle_clock(sample, locale="ja", clock_format="24h") == "14:05"

    ar_auto = qt_shell_app.format_native_idle_clock(sample, locale="ar", clock_format="auto")
    assert ("٢:٠٥" if native else "2:05") in ar_auto and "م" in ar_auto
    ar_24h = qt_shell_app.format_native_idle_clock(sample, locale="ar", clock_format="24h")
    assert ar_24h == ("١٤:٠٥" if native else "14:05")

    # Date formatting across en, de, es, ja, ar (no English word-order assumptions)
    assert qt_shell_app.format_native_idle_date(sample, locale="en") == "Saturday, November 28"
    assert qt_shell_app.format_native_idle_date(sample, locale="de") == "Samstag, 28. November"
    assert qt_shell_app.format_native_idle_date(sample, locale="es") == "sábado, 28 de noviembre"
    assert qt_shell_app.format_native_idle_date(sample, locale="ja") == "11月28日(土曜日)"
    ar_date = qt_shell_app.format_native_idle_date(sample, locale="ar")
    assert ar_date == ("السبت، ٢٨ نوفمبر" if native else "السبت، 28 نوفمبر")

    # Forecast weekday formatting
    assert qt_shell_app.format_native_idle_weekday("2026-11-28", locale="en") == "Sat"
    assert qt_shell_app.format_native_idle_weekday("2026-11-28", locale="de").startswith("Sa")
    assert "sáb" in qt_shell_app.format_native_idle_weekday("2026-11-28", locale="es").lower()
    assert qt_shell_app.format_native_idle_weekday("2026-11-28", locale="ja") == "土"
    assert qt_shell_app.format_native_idle_weekday("2026-11-28", locale="ar") == "السبت"
    assert qt_shell_app.format_native_idle_weekday("bad-date", locale="en") == "--"
    assert qt_shell_app.format_native_idle_weekday("", locale="en") == "--"

    # RTL detection
    assert qt_shell_app.native_qt_is_rtl("ar") is True
    assert qt_shell_app.native_qt_is_rtl("ar-EG") is True
    assert qt_shell_app.native_qt_is_rtl("he") is True
    assert qt_shell_app.native_qt_is_rtl("en") is False
    assert qt_shell_app.native_qt_is_rtl("de") is False
    assert qt_shell_app.native_qt_is_rtl("es") is False
    assert qt_shell_app.native_qt_is_rtl("ja") is False
    assert qt_shell_app.native_qt_is_rtl("x-pseudo") is False


def test_qt_shell_qlocale_bridge_and_weather_signature_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Exercise the QLocale-backed code path even when PySide6 is absent in headless CI.
    calls: list[tuple[str, str]] = []

    class FakeQDate:
        def __init__(self, y: int, m: int, d: int):
            self.y, self.m, self.d = y, m, d

        def dayOfWeek(self) -> int:  # noqa: N802
            return 6

    class FakeQTime:
        def __init__(self, h: int, m: int, s: int = 0):
            self.h, self.m, self.s = h, m, s

    class FakeQLocale:
        class FormatType:
            LongFormat = 0
            ShortFormat = 1

        def __init__(self, name: str):
            self.name = name

        def toString(self, obj, fmt) -> str:  # noqa: N802
            calls.append((self.name, str(fmt)))
            if isinstance(obj, FakeQTime):
                if fmt == "HH:mm":
                    return f"{obj.h:02d}:{obj.m:02d}"
                if fmt == "h:mm AP":
                    return f"{(obj.h % 12) or 12}:{obj.m:02d} PM"
                return f"SHORT:{self.name}:{obj.h:02d}:{obj.m:02d}"
            return f"DATE:{self.name}:{fmt}"

        def dateFormat(self, _fmt) -> str:  # noqa: N802
            return "dddd, d. MMMM yyyy"

        def dayName(self, dow: int, _fmt) -> str:  # noqa: N802
            return f"DOW:{self.name}:{dow}"

    monkeypatch.setattr(
        qt_shell_app,
        "_qt_locale_classes",
        lambda: (FakeQLocale, FakeQDate, FakeQTime),
    )
    sample = datetime(2026, 11, 28, 14, 5, 0)
    assert (
        qt_shell_app.format_native_idle_clock(sample, locale="de-DE", clock_format="auto")
        == "SHORT:de_DE:14:05"
    )
    assert (
        qt_shell_app.format_native_idle_clock(sample, locale="de-DE", clock_format="24h")
        == "14:05"
    )
    assert (
        qt_shell_app.format_native_idle_clock(sample, locale="de-DE", clock_format="12h")
        == "2:05 PM"
    )
    assert (
        qt_shell_app.format_native_idle_date(sample, locale="de-DE")
        == "DATE:de_DE:dddd, d. MMMM"
    )
    assert (
        qt_shell_app.format_native_idle_date(sample, locale="nl-NL")
        == "DATE:nl_NL:dddd, d. MMMM"
    )
    assert qt_shell_app.format_native_idle_weekday("2026-11-28", locale="ja-JP") == "DOW:ja_JP:6"

    # Weather signature invalidates immediately when locale or clock_format changes.
    base_settings = {
        "idle_panels": {"weather": {"enabled": True}},
        "weather": {"latitude": 40.7128, "longitude": -74.006, "units": "metric", "forecast_days": 7},
        "locale": "auto",
        "clock_format": "auto",
    }
    sig_default = qt_shell_app._native_idle_weather_signature(base_settings)
    sig_de = qt_shell_app._native_idle_weather_signature({**base_settings, "locale": "de"})
    sig_es = qt_shell_app._native_idle_weather_signature({**base_settings, "locale": "es"})
    sig_24h = qt_shell_app._native_idle_weather_signature({**base_settings, "clock_format": "24h"})
    assert len({sig_default, sig_de, sig_es, sig_24h}) == 4

    # Weather code labels and [image] toast fallback honor custom catalogs & pseudo-locale.
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "default_locale": "en",
                "locales": [
                    {"code": "en", "native_name": "English", "dir": "ltr", "plural_rule": "en"},
                    {"code": "de", "native_name": "Deutsch", "dir": "ltr", "plural_rule": "de"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "en.json").write_text(EN_CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "de.json").write_text(
        json.dumps(
            {
                "tv.weather.freezing_rain": "Gefrierender Regen",
                "tv.weather.weather_unavailable": "Wetter nicht verfügbar",
                "tv.toast.image_fallback": "[Bild]",
            }
        ),
        encoding="utf-8",
    )
    i18n.clear_caches()
    monkeypatch.setattr(i18n, "default_locales_dir", lambda: tmp_path)

    assert qt_shell_app._native_idle_weather_code_label(66, locale="en") == "Freezing rain"
    assert (
        qt_shell_app._native_idle_weather_code_label(66, locale="de-DE")
        == "Gefrierender Regen"
    )
    assert (
        qt_shell_app._native_idle_weather_code_label(None, locale="de")
        == "Wetter nicht verfügbar"
    )
    assert qt_shell_app._native_toast_image_fallback("en") == "[image]"
    assert qt_shell_app._native_toast_image_fallback("de") == "[Bild]"

    qt_widgets_path = Path(qt_shell_app.__file__).with_name("qt_shell_widgets.py")
    qt_source = qt_widgets_path.read_text(encoding="utf-8")
    assert "rail.setMaximumWidth(680)" in qt_source
    assert "self._date_label.setWordWrap(True)" in qt_source


def test_qt_native_idle_and_toast_layers_apply_rtl_and_live_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Instantiate _NativeToastLayer and _NativeIdleLayer with lightweight Qt stubs."""
    qt_widgets_path = Path(qt_shell_app.__file__).with_name("qt_shell_widgets.py")
    tree = ast.parse(qt_widgets_path.read_text(encoding="utf-8"))
    class_defs = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in ("_NativeToastLayer", "_NativeIdleLayer")
    }
    assert set(class_defs) == {"_NativeToastLayer", "_NativeIdleLayer"}

    class FakeSignal:
        def connect(self, _cb) -> None:
            pass

    class FakeTimer:
        def __init__(self, *_a, **_kw):
            self.timeout = FakeSignal()

        def setInterval(self, _ms: int) -> None:  # noqa: N802
            pass

        def setSingleShot(self, _single: bool) -> None:  # noqa: N802
            pass

        def start(self, *_a) -> None:
            pass

        def stop(self) -> None:
            pass

        @staticmethod
        def singleShot(_ms: int, _cb) -> None:  # noqa: N802
            pass

    class FakeLayoutItem:
        def __init__(self, widget):
            self._widget = widget

        def widget(self):
            return self._widget

    class FakeLayout:
        def __init__(self, parent=None):
            self.items: list[object] = []
            if parent is not None:
                parent._own_layout = self

        def setContentsMargins(self, *_a) -> None:  # noqa: N802
            pass

        def setSpacing(self, *_a) -> None:  # noqa: N802
            pass

        def setAlignment(self, *_a) -> None:  # noqa: N802
            pass

        def addStretch(self, *_a) -> None:  # noqa: N802
            pass

        def addSpacing(self, *_a) -> None:  # noqa: N802
            pass

        def addWidget(self, w, *_a) -> None:  # noqa: N802
            self.items.append(w)

        def insertWidget(self, idx: int, w, *_a) -> None:  # noqa: N802
            self.items.insert(idx, w)

        def removeWidget(self, w) -> None:  # noqa: N802
            if w in self.items:
                self.items.remove(w)

        def addLayout(self, lay, *_a) -> None:  # noqa: N802
            self.items.append(lay)

        def count(self) -> int:
            return len(self.items)

        def takeAt(self, idx: int):  # noqa: N802
            return FakeLayoutItem(self.items.pop(idx))

        def activate(self) -> None:
            pass

    class FakeWidget:
        def __init__(self, parent=None):
            self.parent = parent
            self.children_widgets: list[FakeWidget] = []
            if isinstance(parent, FakeWidget):
                parent.children_widgets.append(self)
            self.object_name = ""
            self.max_width = None
            self.min_width = None
            self.word_wrap = False
            self.layout_direction = None
            self.text = ""
            self.visible = True
            self._own_layout = FakeLayout()

        def setAttribute(self, *_a) -> None:  # noqa: N802
            pass

        def setStyleSheet(self, *_a) -> None:  # noqa: N802
            pass

        def setObjectName(self, name: str) -> None:  # noqa: N802
            self.object_name = name

        def setMaximumWidth(self, w: int) -> None:  # noqa: N802
            self.max_width = w

        def setMinimumWidth(self, w: int) -> None:  # noqa: N802
            self.min_width = w

        def setMinimumSize(self, *_a) -> None:  # noqa: N802
            pass

        def setFixedSize(self, *_a) -> None:  # noqa: N802
            pass

        def setFixedWidth(self, *_a) -> None:  # noqa: N802
            pass

        def setFixedHeight(self, *_a) -> None:  # noqa: N802
            pass

        def setSizePolicy(self, *_a) -> None:  # noqa: N802
            pass

        def setAlignment(self, *_a) -> None:  # noqa: N802
            pass

        def setWordWrap(self, wrap: bool) -> None:  # noqa: N802
            self.word_wrap = bool(wrap)

        def setTextInteractionFlags(self, *_a) -> None:  # noqa: N802
            pass

        def setLayoutDirection(self, direction) -> None:  # noqa: N802
            self.layout_direction = direction

        def setPixmap(self, *_a) -> None:  # noqa: N802
            pass

        def setText(self, text: str) -> None:  # noqa: N802
            self.text = str(text)

        def setVisible(self, vis: bool) -> None:  # noqa: N802
            self.visible = bool(vis)

        def isVisible(self) -> bool:  # noqa: N802
            return self.visible

        def show(self) -> None:
            self.visible = True

        def hide(self) -> None:
            self.visible = False

        def raise_(self) -> None:
            pass

        def deleteLater(self) -> None:  # noqa: N802
            pass

        def layout(self):
            return self._own_layout

        def updateGeometry(self) -> None:  # noqa: N802
            pass

        def update(self) -> None:
            pass

    class FakeLabel(FakeWidget):
        def __init__(self, first=None, second=None):
            if isinstance(first, FakeWidget) and second is None:
                super().__init__(first)
            else:
                super().__init__(second)
                if first is not None:
                    self.text = str(first)

    class FakePixmap:
        def __init__(self, *_a):
            pass

        def isNull(self) -> bool:  # noqa: N802
            return True

    class FakeReply:
        def __init__(self):
            self.finished = FakeSignal()

        def abort(self) -> None:
            pass

        def deleteLater(self) -> None:  # noqa: N802
            pass

        def error(self) -> bool:
            return True

    class FakeNet:
        def __init__(self, *_a):
            pass

        def get(self, *_a):
            return FakeReply()

    qt_enum = SimpleNamespace(
        WA_TranslucentBackground=1,
        WA_TransparentForMouseEvents=2,
        LeftToRight="LTR",
        RightToLeft="RTL",
        AlignTop=1,
        AlignBottom=2,
        AlignLeft=4,
        AlignRight=8,
        AlignHCenter=16,
        AlignVCenter=32,
        AlignCenter=48,
        AlignLeading=64,
        NoTextInteraction=0,
        KeepAspectRatio=1,
        KeepAspectRatioByExpanding=2,
        SmoothTransformation=1,
        white="white",
        black="black",
    )
    ns = dict(qt_shell_app.__dict__)
    ns.update(
        {
            "base64": base64,
            "QWidget": FakeWidget,
            "QFrame": FakeWidget,
            "QLabel": FakeLabel,
            "QVBoxLayout": FakeLayout,
            "QHBoxLayout": FakeLayout,
            "QSizePolicy": SimpleNamespace(
                Maximum=1, MinimumExpanding=2, Fixed=3, Expanding=4, Preferred=5
            ),
            "QNetworkAccessManager": FakeNet,
            "QNetworkRequest": lambda url: url,
            "QUrl": lambda s: s,
            "QTimer": FakeTimer,
            "QPixmap": FakePixmap,
            "QPainter": SimpleNamespace,
            "Qt": qt_enum,
        }
    )
    mod = ast.Module(
        body=[class_defs["_NativeToastLayer"], class_defs["_NativeIdleLayer"]],
        type_ignores=[],
    )
    exec(compile(mod, "<qt_layers>", "exec"), ns)
    ToastLayer = ns["_NativeToastLayer"]
    IdleLayer = ns["_NativeIdleLayer"]

    monkeypatch.setenv("RELAYTV_I18N_PSEUDO", "1")
    toast_layer = ToastLayer(None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle_layer = IdleLayer(
        None,
        overlay_url="http://127.0.0.1:8787/x11/overlay",
        on_locale_changed=toast_layer.set_locale,
    )
    # Prevent network fetch inside _refresh_weather so cached weather re-render is tested directly
    idle_layer._request_json = lambda *_a, **_kw: None

    # Verify rail max-width 680 and wordWrap on date label
    rails = [w for w in idle_layer.children_widgets if w.object_name == "qt-native-idle-rail"]
    assert len(rails) == 1 and rails[0].max_width == 680
    assert idle_layer._date_label.word_wrap is True
    assert idle_layer.layout_direction == "LTR"

    # Seed weather data in English, then live-switch settings to Arabic + 24h clock
    weather_data = {
        "current": {
            "temperature_2m": 22.0,
            "apparent_temperature": 21.0,
            "wind_speed_10m": 10.0,
            "weather_code": 0,
        },
        "daily": {
            "time": ["2026-11-28", "2026-11-29"],
            "temperature_2m_min": [12.0, 11.0],
            "temperature_2m_max": [23.0, 20.0],
            "weather_code": [0, 61],
            "precipitation_probability_max": [10, 80],
            "wind_speed_10m_max": [12, 18],
        },
    }
    idle_layer._apply_weather(
        weather_data,
        {"idle_panels": {"weather": {"enabled": True}}, "weather": {"units": "metric"}},
    )
    assert idle_layer._forecast_box.items[0]._own_layout.items[0].text == "Sat"

    idle_layer._apply_settings(
        {
            "locale": "ar",
            "clock_format": "24h",
            "device_name": "غرفة المعيشة",
            "idle_panels": {"weather": {"enabled": True}},
            "weather": {"units": "metric"},
        }
    )
    assert idle_layer._locale == "ar"
    assert idle_layer._clock_format == "24h"
    assert idle_layer.layout_direction == "RTL"
    assert toast_layer._locale == "ar"
    # Forecast weekday immediately updated from "Sat" to Arabic "السبت"
    assert idle_layer._forecast_box.items[0]._own_layout.items[0].text == "السبت"
    # Numeric clock, hero temp, and forecast high/low remain LTR even in RTL Arabic mode
    assert idle_layer._time_label.layout_direction == "LTR"
    assert idle_layer._weather_temp.layout_direction == "LTR"
    assert idle_layer._forecast_box.items[0]._own_layout.items[2].layout_direction == "LTR"

    # Transient /settings failure (payload=None) must preserve live-switched locale & clock_format
    idle_layer._apply_settings(None)
    assert idle_layer._locale == "ar"
    assert idle_layer._clock_format == "24h"
    assert idle_layer.layout_direction == "RTL"

    # Native toast frame inherits RTL while toast layer container stays LTR for physical anchors
    toast_layer.show_toast({"text": "قيد التشغيل", "position": "top-left"})
    assert toast_layer.layout_direction == "LTR"
    assert toast_layer._toasts[0].layout_direction == "RTL"

    # Out-of-order stale /idle/weather response from an older locale must not overwrite newer locale
    pending_weather_cbs: list[object] = []

    def _capture_weather(path, cb):
        if path == "/idle/weather":
            pending_weather_cbs.append(cb)

    idle_layer._request_json = _capture_weather
    idle_layer._apply_settings(
        {
            "locale": "de",
            "clock_format": "24h",
            "idle_panels": {"weather": {"enabled": True}},
            "weather": {"units": "metric"},
        }
    )
    idle_layer._apply_settings(
        {
            "locale": "es",
            "clock_format": "24h",
            "idle_panels": {"weather": {"enabled": True}},
            "weather": {"units": "metric"},
        }
    )
    assert len(pending_weather_cbs) == 2
    # Newer Spanish weather arrives first, then older German weather arrives late:
    pending_weather_cbs[1](weather_data)
    assert idle_layer._forecast_box.items[0]._own_layout.items[0].text == "sáb"
    pending_weather_cbs[0](weather_data)
    assert idle_layer._forecast_box.items[0]._own_layout.items[0].text == "sáb"

    # Image-only toast localizes [image] via i18n
    toast_layer.set_locale("x-pseudo")
    toast_layer.show_toast({"text": "", "image_url": "https://example.com/pic.jpg"})
    msg_labels = [
        w for w in toast_layer._toasts[0].children_widgets if isinstance(w, FakeLabel) and "[" in w.text
    ]
    assert msg_labels and msg_labels[-1].text != "[image]"


def test_server_pushed_tv_toasts_honor_tv_locale_and_plurals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Build a temporary catalog with Polish 4-form plurals and Spanish strings.
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "default_locale": "en",
                "locales": [
                    {"code": "en", "native_name": "English", "dir": "ltr", "plural_rule": "en"},
                    {"code": "pl", "native_name": "Polski", "dir": "ltr", "plural_rule": "pl"},
                    {"code": "es", "native_name": "Español", "dir": "ltr", "plural_rule": "es"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "en.json").write_text(EN_CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "pl.json").write_text(
        json.dumps(
            {
                "tv.toast.queue_added": "Dodano do kolejki: {title}",
                "tv.toast.peer_unknown_device": "Inne urządzenie RelayTV",
                "tv.toast.peer_sent_one": "{device} wysłał {count} element",
                "tv.toast.peer_sent_few": "{device} wysłał {count} elementy",
                "tv.toast.peer_sent_many": "{device} wysłał {count} elementów",
                "tv.toast.peer_sent_other": "{device} wysłał {count} elementu",
                "tv.toast.peer_continuing": "Kontynuacja z {device}",
                "tv.toast.playlist_imported_one": "Dodano {count} element z listy",
                "tv.toast.playlist_imported_few": "Dodano {count} elementy z listy",
                "tv.toast.playlist_imported_many": "Dodano {count} elementów z listy",
                "tv.toast.playlist_imported_other": "Dodano {count} elementu z listy",
                "tv.toast.playlist_skipped_suffix_one": "{message}; pominięto {count} niedostępny wpis",
                "tv.toast.playlist_skipped_suffix_few": "{message}; pominięto {count} niedostępne wpisy",
                "tv.toast.playlist_skipped_suffix_many": "{message}; pominięto {count} niedostępnych wpisów",
                "tv.toast.playlist_skipped_suffix_other": "{message}; pominięto {count} niedostępnego wpisu",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "es.json").write_text(
        json.dumps(
            {
                "tv.toast.playing_now": "Reproduciendo ahora: {title}",
                "tv.toast.temporary_playback": "Reproducción temporal: {title}",
                "tv.toast.cant_play_bot_check_titled": "No se puede reproducir (verificación de YouTube): {title}",
                "tv.toast.upload_waiting_full_file": "Subida en curso. Esperando archivo completo.",
                "tv.toast.skipped_bot_check_titled": "Omitido (verificación de YouTube): {title}",
                "tv.toast.skipped_unplayable_titled": "Omitido (no reproducible): {title}",
                "tv.toast.skipped_upcoming_titled": "Omitido ({reason}): {title}",
                "tv.toast.post_live_processing_titled": "YouTube está procesando esta transmisión.\n\n{title}",
                "tv.toast.post_live_relay_playing": "La repetición aún se procesa — reproduciendo desde el inicio.",
                "tv.toast.post_live_seek_ready": "Descarga completa — ya se puede avanzar.",
            }
        ),
        encoding="utf-8",
    )
    i18n.clear_caches()
    monkeypatch.setattr(i18n, "default_locales_dir", lambda: tmp_path)

    captured: list[dict[str, object]] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kw: captured.append(dict(kw)))
    monkeypatch.setattr(queue_routes, "_push_overlay_toast", lambda **kw: captured.append(dict(kw)))
    monkeypatch.setattr(
        playback_routes, "_push_overlay_toast", lambda **kw: captured.append(dict(kw))
    )
    monkeypatch.setattr(upload_routes, "_push_overlay_toast", lambda **kw: captured.append(dict(kw)))

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **_kwargs):
            self._target = target

        def start(self) -> None:
            if self._target is not None:
                self._target()

    monkeypatch.setattr(player.threading, "Thread", _SyncThread)

    # 1. Polish TV locale: queue added, peer pluralization (1 / 3 / 5), unknown sender, handoff, playlist import
    monkeypatch.setattr(state, "get_settings", lambda: {"locale": "pl"})
    runtime_config.set_value("RELAYTV_LOCALE", "pl")

    routes._push_queue_added_toast({"title": "Film Testowy", "url": "https://example.com/a.mp4"}, "a")
    assert captured[-1]["text"] == "Dodano do kolejki: Film Testowy"

    queue_routes._push_peer_import_toast("Salon", 1)
    assert captured[-1]["text"] == "Salon wysłał 1 element"
    queue_routes._push_peer_import_toast("Salon", 3)
    assert captured[-1]["text"] == "Salon wysłał 3 elementy"
    queue_routes._push_peer_import_toast("", 5)
    assert captured[-1]["text"] == "Inne urządzenie RelayTV wysłał 5 elementów"

    monkeypatch.setattr(
        queue_routes, "_play_now_from_history", lambda _payload: {"status": "playing"}
    )
    client = TestClient(create_app(testing=True))
    handoff_res = client.post(
        "/queue/handoff",
        json={
            "now_playing": {"url": "https://example.com/movie.mp4", "title": "Movie"},
            "resume_pos": 42.0,
            "items": [],
            "from": {"device_id": "peer-1", "name": "Kuchnia"},
        },
    )
    assert handoff_res.status_code == 200
    assert captured[-1]["text"] == "Kontynuacja z Kuchnia"

    monkeypatch.setattr(queue_routes, "_ui_event_push_queue", lambda *_a, **_kw: None)
    queue_routes._playlist_import_completed(
        {"status": "completed", "added": 3, "skipped": 2, "queue_length": 3, "outcome": "queued"},
        [],
    )
    assert captured[-1]["text"] == "Dodano 3 elementy z listy; pominięto 2 niedostępne wpisy"

    # 2. Spanish TV locale: playback, uploads, and player skip/relay notifications
    monkeypatch.setattr(state, "get_settings", lambda: {"locale": "es"})
    runtime_config.set_value("RELAYTV_LOCALE", "es")

    playback_routes._toast_playback_failure(
        player.YouTubeBotCheckError(status_code=400, detail="bot check"),
        "Mi Vídeo",
    )
    assert captured[-1]["text"] == "No se puede reproducir (verificación de YouTube): Mi Vídeo"

    upload_routes._progressive_fallback_toast()
    assert captured[-1]["text"] == "Subida en curso. Esperando archivo completo."

    player._notify_bot_check_skip({"title": "Clip 1", "url": "https://youtu.be/abc12345678"})
    assert captured[-1]["text"] == "Omitido (verificación de YouTube): Clip 1"

    player._notify_unplayable_skip({"title": "Clip 2", "url": "https://youtu.be/def12345678"})
    assert captured[-1]["text"] == "Omitido (no reproducible): Clip 2"

    player._notify_upcoming_skip({"title": "Estreno"}, "En 2 horas")
    assert captured[-1]["text"] == "Omitido (En 2 horas): Estreno"

    player._notify_post_live_processing({"title": "Directo"})
    assert captured[-1]["text"] == "YouTube está procesando esta transmisión.\n\nDirecto"

    player._notify_post_live_relay({"title": "Directo"})
    assert captured[-1]["text"] == "La repetición aún se procesa — reproduciendo desde el inicio."

    player._notify_post_live_seek_ready()
    assert captured[-1]["text"] == "Descarga completa — ya se puede avanzar."

    # Reset bus to auto so later tests see clean default
    runtime_config.set_value("RELAYTV_LOCALE", "auto")


def test_all_referenced_tv_i18n_keys_exist_in_en_catalog() -> None:
    en_catalog = json.loads(EN_CATALOG_PATH.read_text(encoding="utf-8"))
    plural_stems = {
        key.rsplit("_", 1)[0]
        for key in en_catalog
        if key.endswith(tuple(f"_{c}" for c in i18n.PLURAL_CATEGORIES))
    }

    target_files = [
        REPO_ROOT / "app" / "relaytv_app" / "qt_shell_app.py",
        REPO_ROOT / "app" / "relaytv_app" / "qt_shell_widgets.py",
        REPO_ROOT / "app" / "relaytv_app" / "routes" / "__init__.py",
        REPO_ROOT / "app" / "relaytv_app" / "routes" / "playback.py",
        REPO_ROOT / "app" / "relaytv_app" / "routes" / "queue.py",
        REPO_ROOT / "app" / "relaytv_app" / "routes" / "uploads.py",
        REPO_ROOT / "app" / "relaytv_app" / "player.py",
    ]
    key_pattern = re.compile(r"""["'](tv\.[a-z0-9_.]+)["']""")
    found_keys: set[str] = set()
    for path in target_files:
        for match in key_pattern.finditer(path.read_text(encoding="utf-8")):
            key = match.group(1)
            if not key.endswith("."):
                found_keys.add(key)

    assert len(found_keys) >= 25
    missing = [k for k in sorted(found_keys) if k not in en_catalog and k not in plural_stems]
    assert missing == [], f"Missing tv.* keys in en.json: {missing}"


def test_dockerfile_and_operator_docs_include_fonts_and_locale_controls() -> None:
    dockerfile = (REPO_ROOT / "app" / "Dockerfile").read_text(encoding="utf-8")
    assert "fonts-noto-core" in dockerfile
    assert "fonts-noto-color-emoji" in dockerfile
    # Compact pan-CJK fallback ships in the stock image, guarded for release resilience.
    assert 'pkg_is_installable fonts-droid-fallback' in dockerfile
    assert 'pkgs="$pkgs fonts-droid-fallback"' in dockerfile
    assert "ARG RELAYTV_INSTALL_CJK_FONTS=0" in dockerfile
    assert 'if [ "${RELAYTV_INSTALL_CJK_FONTS}" = "1" ]' in dockerfile
    assert "fonts-noto-cjk" in dockerfile
    assert "/etc/fonts/conf.d/99-relaytv-data-fonts.conf" in dockerfile
    assert "chmod 0644 /etc/fonts/conf.d/99-relaytv-data-fonts.conf" in dockerfile
    assert "chmod 0755 /data/fonts" in dockerfile
    assert "<dir>/data/fonts</dir>" in dockerfile

    # Extract and parse the generated fontconfig XML snippet to ensure well-formed XML.
    xml_lines = re.findall(r"'\s*(<[^']+)'", dockerfile)
    xml_doc = "\n".join(line for line in xml_lines if "fontconfig" in line or "/data/fonts" in line or "<?xml" in line)
    root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]+>", "", xml_doc))
    assert root.tag == "fontconfig"
    dirs = [elem.text for elem in root.findall("dir")]
    assert "/data/fonts" in dirs

    install_doc = (REPO_ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    ops_doc = (REPO_ROOT / "docs" / "NATIVE_RUNTIME_OPERATIONS.md").read_text(encoding="utf-8")
    for token in (
        "RELAYTV_LOCALE",
        "RELAYTV_CLOCK_FORMAT",
        "/data/fonts",
        "RELAYTV_INSTALL_CJK_FONTS",
    ):
        assert token in install_doc, f"{token} missing from docs/INSTALL.md"
        assert token in ops_doc, f"{token} missing from docs/NATIVE_RUNTIME_OPERATIONS.md"


def test_inline_script_json_escapes_script_breakout_across_all_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.routes import _inline_script_json, idle_page, ui, x11_overlay_page

    hostile = "</script><!--<script>alert(1)</script>\u2028\u2029&"
    encoded = _inline_script_json({"v": hostile})
    for forbidden in ("<", ">", "&", "\u2028", "\u2029"):
        assert forbidden not in encoded
    assert json.loads(encoded) == {"v": hostile}

    orig_bootstrap = i18n.bootstrap_payload

    def _poisoned_bootstrap(*args, **kwargs):
        payload = orig_bootstrap(*args, **kwargs)
        payload["messages"] = dict(payload.get("messages") or {})
        payload["messages"]["tv.idle.status_idle"] = hostile
        return payload

    monkeypatch.setattr(i18n, "bootstrap_payload", _poisoned_bootstrap)

    for html in (
        ui().body.decode("utf-8"),
        idle_page().body.decode("utf-8"),
        x11_overlay_page().body.decode("utf-8"),
    ):
        assert "</script><!--<script>" not in html
        assert "<!--<script>" not in html
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        i18n_scripts = [s for s in scripts if "window.RELAYTV_I18N" in s]
        assert len(i18n_scripts) == 1
        i18n_block = i18n_scripts[0]
        assert "alert(1)" in i18n_block
        assert "\u2028" not in i18n_block
        assert "\u2029" not in i18n_block
        # Verify the embedded script parses cleanly in Node without syntax error.
        proc = subprocess.run(
            ["node", "--check", "-"],
            input=i18n_block,
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr


def test_idle_sync_locale_ignores_out_of_order_fetches_and_coalesces_same_target() -> None:
    from relaytv_app.routes import idle_page

    html = idle_page().body.decode("utf-8")
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    harness = r"""
const vm = require('vm');
const assert = require('assert');

class FakeEl {
  constructor(id) {
    this.id = id;
    this.textContent = '';
    this.innerHTML = '';
    this.attrs = {};
    this.style = { setProperty() {} };
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  getAttribute(k) { return this.attrs[k] || null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
}

const byId = {};
for (const id of ['clock','date','urls','now','idleDeviceName','idleFooterMeta','idleQrWrap','idleQrImg','idleQrLabel','weatherHeroPanel','forecastStrip']) {
  byId[id] = new FakeEl(id);
}
const docEl = { lang: 'en', dir: 'ltr', style: { setProperty() {} } };
const document = {
  documentElement: docEl,
  body: { classList: { toggle() {}, remove() {} } },
  getElementById: (id) => byId[id] || null,
  querySelector: () => new FakeEl('timePanel'),
  createElement: (tag) => new FakeEl(tag),
};

const pendingFetches = [];
const fetchCounts = { de: 0, es: 0, fr: 0 };
const sandbox = {
  window: { matchMedia: () => ({ matches: false }) },
  document,
  Intl,
  Date,
  Map,
  Set,
  Number,
  String,
  Object,
  Array,
  Math,
  Promise,
  Error,
  encodeURIComponent,
  setInterval: () => 1,
  setTimeout: () => 1,
  clearTimeout: () => {},
  fetch: (url) => {
    const u = String(url);
    if (u.startsWith('/static/locales/de.json')) {
      fetchCounts.de += 1;
      return new Promise((resolve) => pendingFetches.push({ code: 'de', resolve }));
    }
    if (u.startsWith('/static/locales/es.json')) {
      fetchCounts.es += 1;
      return new Promise((resolve) => pendingFetches.push({ code: 'es', resolve }));
    }
    if (u.startsWith('/static/locales/fr.json')) {
      fetchCounts.fr += 1;
      return new Promise((resolve) => pendingFetches.push({ code: 'fr', resolve }));
    }
    return Promise.resolve({ ok: true, json: async () => ({}) });
  },
};
sandbox.globalThis = sandbox;
sandbox.window.document = document;
vm.createContext(sandbox);
vm.runInContext(SCRIPT_SOURCE, sandbox, { filename: 'idle_race.js' });

(async () => {
  // 1. Out-of-order race: de (slow) -> es (slow) -> en (already active no-op)
  const pDe = sandbox._syncIdleLocale({ locale: 'de', clock_format: 'auto' });
  const pEs = sandbox._syncIdleLocale({ locale: 'es', clock_format: 'auto' });
  await sandbox._syncIdleLocale({ locale: 'en', clock_format: 'auto' });

  // Resolve slow es and de AFTER en has already been requested.
  for (const item of pendingFetches.splice(0)) {
    const msg = item.code === 'de'
      ? { 'tv.idle.dashboard_subtitle': 'RelayTV Ruhebildschirm' }
      : { 'tv.idle.dashboard_subtitle': 'Panel en espera de RelayTV' };
    item.resolve({ ok: true, json: async () => msg });
  }
  await Promise.all([pDe, pEs]);
  assert.strictEqual(docEl.lang, 'en');
  assert.strictEqual(byId.idleFooterMeta.textContent, 'RelayTV Idle Dashboard');

  // 2. Duplicate 4s refresh poll for same in-flight target coalesces instead of livelocking
  const pFr1 = sandbox._syncIdleLocale({ locale: 'fr', clock_format: '24h' });
  const pFr2 = sandbox._syncIdleLocale({ locale: 'fr', clock_format: '24h' });
  assert.strictEqual(fetchCounts.fr, 1);
  pendingFetches.shift().resolve({
    ok: true,
    json: async () => ({ 'tv.idle.dashboard_subtitle': 'Tableau de veille RelayTV' }),
  });
  await Promise.all([pFr1, pFr2]);
  assert.strictEqual(docEl.lang, 'fr');
  assert.strictEqual(byId.idleFooterMeta.textContent, 'Tableau de veille RelayTV');
  console.log('RACE_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    runner = f"const SCRIPT_SOURCE = {json.dumps(script)};\n{harness}"
    proc = subprocess.run(["node", "-e", runner], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "RACE_OK" in proc.stdout


def test_push_overlay_toast_syncs_x11_overlay_locale_dir_and_image_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pushed: list[dict[str, object]] = []
    monkeypatch.setattr(routes, "_overlay_prefers_native_qt_toast", lambda _img=None: False)
    monkeypatch.setattr(routes, "_x11_overlay_push", lambda ev: pushed.append(dict(ev)))
    monkeypatch.setattr(routes.state, "get_settings", lambda: {"locale": "ar"})
    runtime_config.set_value("RELAYTV_LOCALE", "ar")

    try:
        mode = routes._push_overlay_toast(text="", image_url="https://example.com/cam.jpg")
        assert mode == "overlay"
        assert len(pushed) == 1
        ev = pushed[0]
        assert ev["locale"] == "ar"
        assert ev["dir"] == "rtl"
        assert ev["image_fallback"] == i18n.t("tv.toast.image_fallback", locale="ar")

        # Verify _X11_OVERLAY_HTML applies event locale/dir and image_fallback dynamically.
        html = routes.x11_overlay_page().body.decode("utf-8")
        # Extract the main inline overlay script (the one defining addToast).
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        overlay_script = next(s for s in scripts if "function addToast" in s)
        # Stub out realtime transport network connect for isolated Node DOM execution.
        overlay_script = overlay_script.replace(
            "connectEvents();", "// skipped connectEvents"
        ).replace("refreshNowPlaying();", "// skipped refreshNowPlaying")

        harness = r"""
const vm = require('vm');
const assert = require('assert');
function mkEl(tag) {
  const attrs = {};
  const classes = new Set();
  const children = [];
  const el = {
    tagName: String(tag).toUpperCase(),
    className: '',
    textContent: '',
    innerHTML: '',
    dir: '',
    children,
    style: { setProperty() {} },
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    appendChild: (c) => { children.push(c); return c; },
    append: (...cs) => cs.forEach((c) => children.push(c)),
    prepend: (c) => children.unshift(c),
    remove: () => {},
  };
  Object.defineProperty(el, 'lastElementChild', { get: () => children[children.length - 1] || null });
  return el;
}
const toastsRoot = mkEl('div');
toastsRoot.id = 'toasts';
const docEl = { lang: 'en', dir: 'ltr', style: { setProperty() {} } };
const body = mkEl('body');
const sandbox = {
  window: { innerWidth: 1920, innerHeight: 1080, addEventListener() {}, WebSocket: null },
  document: {
    documentElement: docEl,
    body,
    getElementById: (id) => (id === 'toasts' ? toastsRoot : null),
    querySelector: () => null,
    querySelectorAll: () => toastsRoot.children,
    createElement: mkEl,
  },
  RelayTVRealtime: { createPolicy: () => ({ select: () => 'sse' }) },
  Intl,
  Date,
  Map,
  Set,
  Number,
  String,
  Object,
  Array,
  Math,
  RegExp,
  Promise,
  Error,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  fetch: () => Promise.resolve({ ok: true, json: async () => ({}) }),
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(SCRIPT_SOURCE, sandbox, { filename: 'x11_overlay.js' });
sandbox.addToast(EVENT_PAYLOAD);
assert.strictEqual(docEl.lang, 'ar');
assert.strictEqual(docEl.dir, 'rtl');
assert.strictEqual(toastsRoot.children.length, 1);
assert.strictEqual(toastsRoot.children[0].dir, 'rtl');
const titleEl = toastsRoot.children[0].children[0].children[1].children[0];
assert.strictEqual(titleEl.textContent, EVENT_PAYLOAD.image_fallback);
console.log('OVERLAY_SYNC_OK');
"""
        runner = (
            f"const SCRIPT_SOURCE = {json.dumps(overlay_script)};\n"
            f"const EVENT_PAYLOAD = {json.dumps(ev)};\n"
            f"{harness}"
        )
        proc = subprocess.run(["node", "-"], input=runner, check=False, capture_output=True, text=True)
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "OVERLAY_SYNC_OK" in proc.stdout
    finally:
        runtime_config.set_value("RELAYTV_LOCALE", "auto")


def test_overlay_bottom_clearance_for_both_corners():
    html = routes.x11_overlay_page().body.decode()
    for side in ("left", "right"):
        assert re.search(r"\.toasts\.bottom-" + side + r"\{\s*bottom:var\(--toast-bottom\)", html)
    assert "--toast-bottom:calc(var(--toast-edge-y) + var(--controls-clearance-bottom))" in html
    script = _extract_inline_scripts(html)[0]
    start = script.index("window.relaySetControlsClearance =")
    setter = script[start:script.index("};", start) + 2]
    result = subprocess.check_output(["node", "-e", """
        const window = {}, document = {documentElement: {style: {setProperty(k,v){console.log(k,v)}}}};
    """ + setter + """
        window.relaySetControlsClearance(126);
        window.relaySetControlsClearance(0);
    """], text=True)
    assert result.splitlines() == ["--controls-clearance-bottom 126px", "--controls-clearance-bottom 0px"]
