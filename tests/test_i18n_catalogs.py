# SPDX-License-Identifier: GPL-3.0-only
"""Guardrail and unit tests for RelayTV's i18n runtime and static catalogs."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient

from relaytv_app import i18n, routes
from relaytv_app.config import runtime_config
from relaytv_app.main import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCALES_DIR = REPO_ROOT / "app" / "relaytv_app" / "static" / "locales"
PLURAL_SUFFIXES = tuple(f"_{cat}" for cat in i18n.PLURAL_CATEGORIES)


def _plural_stem(key: str) -> str | None:
    for suffix in PLURAL_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            return key[: -len(suffix)]
    return None


def validate_catalog_against_en(
    en_catalog: dict[str, str],
    locale_catalog: dict[str, object],
    *,
    locale_code: str,
) -> list[str]:
    """Validate a translation catalog against ``en.json`` and return any errors."""
    errors: list[str] = []
    en_plural_stems: dict[str, set[str]] = {}
    for key, val in en_catalog.items():
        stem = _plural_stem(key)
        if stem is not None:
            en_plural_stems.setdefault(stem, set()).update(i18n.extract_placeholders(val))

    for key, value in locale_catalog.items():
        if not isinstance(key, str) or not key.strip():
            errors.append(f"{locale_code}: invalid empty key")
            continue
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{locale_code}: key {key!r} must be a non-empty string")
            continue

        if key in en_catalog:
            expected_vars = i18n.extract_placeholders(en_catalog[key])
            actual_vars = i18n.extract_placeholders(value)
            if actual_vars != expected_vars:
                errors.append(
                    f"{locale_code}: placeholder mismatch for {key!r}: "
                    f"expected {sorted(expected_vars)}, got {sorted(actual_vars)}"
                )
            continue

        stem = _plural_stem(key)
        if stem is not None and stem in en_plural_stems:
            expected_vars = en_plural_stems[stem]
            actual_vars = i18n.extract_placeholders(value)
            if actual_vars != expected_vars:
                errors.append(
                    f"{locale_code}: plural placeholder mismatch for {key!r}: "
                    f"expected {sorted(expected_vars)}, got {sorted(actual_vars)}"
                )
            continue

        errors.append(f"{locale_code}: unknown key {key!r} not present in en.json")

    return errors


def test_manifest_and_all_locale_catalogs_are_valid() -> None:
    manifest_path = LOCALES_DIR / "manifest.json"
    assert manifest_path.is_file(), "static/locales/manifest.json is missing"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, dict)
    assert manifest.get("default_locale") == "en"
    locales = manifest.get("locales")
    assert isinstance(locales, list) and len(locales) >= 1

    en_path = LOCALES_DIR / "en.json"
    assert en_path.is_file(), "static/locales/en.json is missing"
    en_catalog = json.loads(en_path.read_text(encoding="utf-8"))
    assert isinstance(en_catalog, dict) and len(en_catalog) > 20

    # Verify required seed namespaces are populated.
    expected_prefixes = (
        "common.",
        "tv.idle.",
        "tv.weather.",
        "tv.toast.",
        "header.",
        "remote.",
        "queue.",
        "settings.",
        "errors.",
    )
    for prefix in expected_prefixes:
        assert any(k.startswith(prefix) for k in en_catalog), f"Missing {prefix}* seed keys"

    for key, val in en_catalog.items():
        assert isinstance(key, str) and "." in key
        assert isinstance(val, str) and val.strip()

    seen_codes: set[str] = set()
    for entry in locales:
        assert isinstance(entry, dict)
        code = entry.get("code")
        assert isinstance(code, str) and code == i18n.normalize_locale(code, allow_auto=False)
        assert code not in seen_codes, f"Duplicate manifest entry: {code}"
        seen_codes.add(code)
        assert entry.get("dir") in {"ltr", "rtl"}
        assert isinstance(entry.get("native_name"), str) and entry["native_name"].strip()

        catalog_path = LOCALES_DIR / f"{code}.json"
        assert catalog_path.is_file(), f"Manifest locale {code!r} is missing {catalog_path.name}"
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        assert isinstance(catalog, dict)
        errors = validate_catalog_against_en(en_catalog, catalog, locale_code=code)
        assert errors == [], "\n".join(errors)

    assert "en" in seen_codes

    # Every <locale>.json file on disk (other than manifest.json) must be registered.
    on_disk = {p.stem for p in LOCALES_DIR.glob("*.json") if p.name != "manifest.json"}
    assert on_disk == seen_codes


def test_catalog_validator_rejects_unknown_keys_and_placeholder_drift() -> None:
    en_catalog = {
        "common.close": "Close",
        "tv.toast.queue_added": "Added to queue: {title}",
        "queue.count_one": "{count} item",
        "queue.count_other": "{count} items",
    }

    bad_unknown = validate_catalog_against_en(
        en_catalog,
        {"common.close": "Cerrar", "common.bogus_key": "Extra"},
        locale_code="es",
    )
    assert any("unknown key" in err for err in bad_unknown)

    bad_placeholder = validate_catalog_against_en(
        en_catalog,
        {"tv.toast.queue_added": "Añadido: {name}"},
        locale_code="es",
    )
    assert any("placeholder mismatch" in err for err in bad_placeholder)

    # Extra CLDR plural category for an existing plural stem is allowed when placeholders match.
    valid_polish = validate_catalog_against_en(
        en_catalog,
        {
            "queue.count_one": "{count} element",
            "queue.count_few": "{count} elementy",
            "queue.count_many": "{count} elementów",
            "queue.count_other": "{count} elementu",
        },
        locale_code="pl",
    )
    assert valid_polish == []


def test_bcp47_normalization_and_fallback_chain() -> None:
    assert i18n.normalize_locale("pt_br") == "pt-BR"
    assert i18n.normalize_locale("  EN_us ") == "en-US"
    assert i18n.normalize_locale("zh-cn") == "zh-Hans"
    assert i18n.normalize_locale("zh_TW") == "zh-Hant"
    assert i18n.normalize_locale("es_419") == "es-419"
    assert i18n.normalize_locale("iw-IL") == "he-IL"
    assert i18n.normalize_locale("AUTO") == "auto"
    assert i18n.normalize_locale("auto", allow_auto=False) == ""
    assert i18n.normalize_locale("../../etc/passwd") == ""
    assert i18n.normalize_locale("en--US") == ""
    assert i18n.normalize_locale("bad tag") == ""
    assert i18n.normalize_locale(None) == ""
    assert i18n.normalize_locale(True) == ""

    assert i18n.resolve_locale_chain("zh-Hans-CN") == ["zh-Hans-CN", "zh-Hans", "zh", "en"]
    assert i18n.resolve_locale_chain("zh-cn") == ["zh-Hans", "zh", "en"]
    assert i18n.resolve_locale_chain("pt_br") == ["pt-BR", "pt", "en"]
    assert i18n.resolve_locale_chain("de-DE") == ["de-DE", "de", "en"]
    assert i18n.resolve_locale_chain("en-US") == ["en-US", "en"]
    assert i18n.resolve_locale_chain("auto") == ["en"]
    assert i18n.resolve_locale_chain("invalid!!") == ["en"]

    assert i18n.normalize_clock_format("12H") == "12h"
    assert i18n.normalize_clock_format(" 24h ") == "24h"
    assert i18n.normalize_clock_format("auto") == "auto"
    assert i18n.normalize_clock_format("military") == "auto"
    assert i18n.normalize_clock_format(None) == "auto"


def test_accept_language_negotiation_and_rtl() -> None:
    supported = ["en", "es", "de", "pt-BR", "ja", "ar", "he"]
    assert i18n.negotiate_accept_language("de-AT, de;q=0.9, en;q=0.5", supported) == "de"
    assert i18n.negotiate_accept_language("fr-CA, es-MX;q=0.8, en;q=0.5", supported) == "es"
    assert i18n.negotiate_accept_language("pt, en;q=0.5", supported) == "pt-BR"
    assert i18n.negotiate_accept_language("pt-PT;q=0.9, de;q=0.4", supported) == "pt-BR"
    assert i18n.negotiate_accept_language("de;q=0, es;q=0.7", supported) == "es"
    assert i18n.negotiate_accept_language("fr-FR;q=0.9, *;q=0.1", supported) == "en"
    assert i18n.negotiate_accept_language("fr-FR, it-IT;q=0.8", supported) == "en"
    assert i18n.negotiate_accept_language("", supported) == "en"
    assert i18n.negotiate_accept_language(None, supported) == "en"

    # Equal q-values preserve header order.
    assert i18n.negotiate_accept_language("es;q=0.8, de;q=0.8", supported) == "es"

    assert i18n.is_rtl("ar") is True
    assert i18n.is_rtl("ar-EG") is True
    assert i18n.is_rtl("he") is True
    assert i18n.is_rtl("iw") is True
    assert i18n.is_rtl("en") is False
    assert i18n.is_rtl("de") is False
    assert i18n.is_rtl("x-pseudo") is False


def test_device_and_ui_locale_precedence(monkeypatch) -> None:
    supported = ["en", "es", "de"]
    runtime_config.set_value("RELAYTV_LOCALE", "de")

    assert i18n.resolve_device_locale(None, supported=supported) == "de"
    assert i18n.resolve_device_locale({"locale": "es-419"}, supported=supported) == "es"
    assert i18n.resolve_device_locale({"locale": "auto"}, supported=supported) == "en"
    assert i18n.resolve_device_locale({"locale": "fr"}, supported=supported) == "en"

    # Precedence: ?lang > cookie > Accept-Language > device settings.locale > en
    assert (
        i18n.resolve_ui_locale(
            query_lang="es",
            cookie_lang="de",
            accept_language="en-US",
            settings_payload={"locale": "de"},
            supported=supported,
        )
        == "es"
    )
    assert (
        i18n.resolve_ui_locale(
            query_lang="auto",
            cookie_lang="de",
            accept_language="es",
            settings_payload={"locale": "en"},
            supported=supported,
        )
        == "de"
    )
    assert (
        i18n.resolve_ui_locale(
            query_lang=None,
            cookie_lang="auto",
            accept_language="es-MX, en;q=0.5",
            settings_payload={"locale": "de"},
            supported=supported,
        )
        == "es"
    )
    # Unsupported Accept-Language falls through to explicit device locale.
    assert (
        i18n.resolve_ui_locale(
            query_lang=None,
            cookie_lang=None,
            accept_language="fr-FR, it;q=0.8",
            settings_payload={"locale": "de"},
            supported=supported,
        )
        == "de"
    )
    assert (
        i18n.resolve_ui_locale(
            query_lang=None,
            cookie_lang=None,
            accept_language="fr-FR",
            settings_payload={"locale": "auto"},
            supported=supported,
        )
        == "en"
    )

    # x-pseudo is rejected unless explicitly enabled.
    monkeypatch.delenv("RELAYTV_I18N_PSEUDO", raising=False)
    assert (
        i18n.resolve_ui_locale(
            query_lang="x-pseudo",
            settings_payload={"locale": "de"},
            supported=supported,
        )
        == "de"
    )
    monkeypatch.setenv("RELAYTV_I18N_PSEUDO", "1")
    assert (
        i18n.resolve_ui_locale(
            query_lang="x-pseudo",
            settings_payload={"locale": "de"},
            supported=supported,
        )
        == "x-pseudo"
    )


def test_cldr_plural_categories_across_supported_locales() -> None:
    expected = {
        "en": {0: "other", 1: "one", 2: "other", 1.5: "other"},
        "de": {0: "other", 1: "one", 2: "other"},
        "es": {0: "other", 1: "one", 2: "other", 1_000_000: "many"},
        "fr": {0: "one", 1: "one", 1.5: "one", 2: "other", 1_000_000: "many"},
        "pt-BR": {0: "one", 1: "one", 1.5: "one", 2: "other", 1_000_000: "many"},
        "ja": {0: "other", 1: "other", 2: "other", 5: "other"},
        "pl": {
            0: "many",
            1: "one",
            2: "few",
            3: "few",
            4: "few",
            5: "many",
            12: "many",
            14: "many",
            22: "few",
            25: "many",
            102: "few",
            1.5: "other",
        },
        "ar": {
            0: "zero",
            1: "one",
            2: "two",
            3: "few",
            10: "few",
            11: "many",
            99: "many",
            100: "other",
            103: "few",
            111: "many",
        },
        "he": {0: "other", 1: "one", 2: "two", 3: "other", 20: "other"},
    }
    for locale, cases in expected.items():
        for count, category in cases.items():
            assert i18n.select_plural_category(locale, count) == category, (
                f"{locale} count={count}"
            )


def test_partial_catalog_fallback_interpolation_and_mtime_reload(tmp_path) -> None:
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "default_locale": "en",
                "locales": [
                    {"code": "en", "native_name": "English", "dir": "ltr", "plural_rule": "en"},
                    {"code": "pl", "native_name": "Polski", "dir": "ltr", "plural_rule": "pl"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "en.json").write_text(
        json.dumps(
            {
                "common.close": "Close",
                "common.cancel": "Cancel",
                "tv.toast.queue_added": "Added to queue: {title}",
                "queue.count_one": "{count} item",
                "queue.count_other": "{count} items",
                "tv.toast.peer_sent_one": "{device} sent {count} item",
                "tv.toast.peer_sent_other": "{device} sent {count} items",
            }
        ),
        encoding="utf-8",
    )
    pl_path = tmp_path / "pl.json"
    pl_path.write_text(
        json.dumps(
            {
                "common.close": "Zamknij",
                "common.cancel": "",  # empty must fall back to English
                "queue.count_one": "{count} element",
                "queue.count_few": "{count} elementy",
                "queue.count_many": "{count} elementów",
                "queue.count_other": "{count} elementu",
            }
        ),
        encoding="utf-8",
    )
    i18n.clear_caches()

    # Translated key + missing key fallback + empty-string fallback.
    assert i18n.t("common.close", locale="pl", locales_dir=tmp_path) == "Zamknij"
    assert i18n.t("common.cancel", locale="pl", locales_dir=tmp_path) == "Cancel"
    assert (
        i18n.t("tv.toast.queue_added", locale="pl", locales_dir=tmp_path, title="Movie")
        == "Added to queue: Movie"
    )
    # Polish 4-form plurals.
    assert i18n.t("queue.count", locale="pl", count=1, locales_dir=tmp_path) == "1 element"
    assert i18n.t("queue.count", locale="pl", count=3, locales_dir=tmp_path) == "3 elementy"
    assert i18n.t("queue.count", locale="pl", count=5, locales_dir=tmp_path) == "5 elementów"
    # Missing plural key in partial catalog falls back to English plural rules cleanly.
    assert (
        i18n.t("tv.toast.peer_sent", locale="pl", count=1, device="Phone", locales_dir=tmp_path)
        == "Phone sent 1 item"
    )
    assert (
        i18n.t("tv.toast.peer_sent", locale="pl", count=3, device="Phone", locales_dir=tmp_path)
        == "Phone sent 3 items"
    )
    # Safe interpolation never crashes on missing vars or stray braces.
    assert (
        i18n.t("tv.toast.queue_added", locale="en", locales_dir=tmp_path)
        == "Added to queue: {title}"
    )
    assert i18n.format_message("Brace { raw } {ok} {missing}", {"ok": "yes"}) == (
        "Brace { raw } yes {missing}"
    )
    # tv_t resolves against settings_payload.
    assert (
        i18n.tv_t("common.close", settings_payload={"locale": "pl"}, locales_dir=tmp_path)
        == "Zamknij"
    )

    # Mtime cache invalidation picks up edits on disk.
    pl_path.write_text(json.dumps({"common.close": "Zamknij teraz"}), encoding="utf-8")
    st = pl_path.stat()
    os.utime(pl_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert i18n.t("common.close", locale="pl", locales_dir=tmp_path) == "Zamknij teraz"


def test_pseudo_localization_preserves_placeholders_and_is_gated(monkeypatch) -> None:
    en_catalog = i18n.load_catalog("en")
    for key, text in en_catalog.items():
        pseudo = i18n.pseudo_localize(text)
        assert pseudo != text
        assert len(pseudo) > len(text)
        assert i18n.extract_placeholders(pseudo) == i18n.extract_placeholders(text), key

    monkeypatch.delenv("RELAYTV_I18N_PSEUDO", raising=False)
    assert i18n.t("common.close", locale="x-pseudo") == "Close"

    pseudo_str = i18n.t("tv.toast.queue_added", locale="x-pseudo", allow_pseudo=True, title="Demo")
    assert "Demo" in pseudo_str
    assert "{title}" not in pseudo_str
    assert pseudo_str != "Added to queue: Demo"

    payload = i18n.bootstrap_payload("en", clock_format="24h", asset_version="12345")
    assert payload["locale"] == "en"
    assert payload["dir"] == "ltr"
    assert payload["clock_format"] == "24h"
    assert payload["asset_version"] == "12345"
    assert isinstance(payload["messages"], dict) and "common.close" in payload["messages"]
    assert isinstance(payload["supported"], list) and payload["supported"][0]["code"] == "en"


def test_static_locale_serving_and_traversal_rejection(monkeypatch) -> None:
    client = TestClient(create_app(testing=True))

    js_res = client.get("/static/ui/i18n.js")
    assert js_res.status_code == 200
    assert "RelayTVI18n" in js_res.text

    manifest_res = client.get("/static/locales/manifest.json")
    assert manifest_res.status_code == 200
    assert manifest_res.headers.get("x-content-type-options") == "nosniff"
    assert manifest_res.json()["default_locale"] == "en"

    en_res = client.get("/static/locales/en.json")
    assert en_res.status_code == 200
    assert "max-age=" in (en_res.headers.get("cache-control") or "")
    assert en_res.json()["common.close"] == "Close"

    # Unknown locale returns 404.
    assert client.get("/static/locales/zz.json").status_code == 404

    # x-pseudo is gated off by default, enabled only with RELAYTV_I18N_PSEUDO=1.
    monkeypatch.delenv("RELAYTV_I18N_PSEUDO", raising=False)
    assert client.get("/static/locales/x-pseudo.json").status_code == 404
    monkeypatch.setenv("RELAYTV_I18N_PSEUDO", "1")
    pseudo_res = client.get("/static/locales/x-pseudo.json")
    assert pseudo_res.status_code == 200
    assert pseudo_res.json()["common.close"] != "Close"
    assert "{title}" in pseudo_res.json()["tv.toast.queue_added"]

    # Path traversal and non-JSON filenames are rejected.
    for bad_path in (
        "/static/locales/..%2F..%2Fetc%2Fpasswd",
        "/static/locales/..%5C..%5Cconfig.py",
        "/static/locales/en.txt",
        "/static/locales/..json",
        "/static/locales/en..json",
    ):
        res = client.get(bad_path)
        assert res.status_code in (400, 404), f"{bad_path} returned {res.status_code}"


def test_ui_asset_version_includes_i18n_and_locales(monkeypatch, tmp_path) -> None:
    ui_dir = tmp_path / "ui"
    locales_dir = tmp_path / "locales"
    ui_dir.mkdir()
    locales_dir.mkdir()
    i18n_js = ui_dir / "i18n.js"
    i18n_js.write_text("// test", encoding="utf-8")
    manifest = locales_dir / "manifest.json"
    manifest.write_text('{"default_locale":"en","locales":[]}', encoding="utf-8")
    en_json = locales_dir / "en.json"
    en_json.write_text('{"common.close":"Close"}', encoding="utf-8")

    os.utime(i18n_js, (1_700_000_100, 1_700_000_100))
    os.utime(manifest, (1_700_000_100, 1_700_000_100))
    os.utime(en_json, (1_700_000_250, 1_700_000_250))

    def fake_resolve(*parts: str) -> str | None:
        p = tmp_path.joinpath(*parts)
        return str(p) if p.exists() else None

    monkeypatch.setattr(routes, "_resolve_static_asset", fake_resolve)
    assert routes._ui_asset_version() == "1700000250"

    os.utime(i18n_js, (1_700_000_999, 1_700_000_999))
    assert routes._ui_asset_version() == "1700000999"


# --- Phase 3: /ui shell localization --------------------------------------

UI_DIR = REPO_ROOT / "app" / "relaytv_app" / "static" / "ui"
_HTML_I18N_ATTR_RE = re.compile(
    r'data-i18n(?:-title|-aria-label|-placeholder)?="([^"]+)"'
)
_JS_KEY_CALL_RE = re.compile(
    r"(?<![\w$.])(?:_t|_tt|tt|tr|t)\(\s*'([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)'"
)


def _en_has_key(en_catalog: dict[str, str], key: str) -> bool:
    if key in en_catalog:
        return True
    # Plural families are stored as key_one / key_other.
    return any(f"{key}_{cat}" in en_catalog for cat in i18n.PLURAL_CATEGORIES)


def _bootstrap_from_html(html: str) -> dict:
    match = re.search(r"window\.RELAYTV_I18N = (\{.*?\});</script>", html, re.S)
    assert match, "window.RELAYTV_I18N bootstrap missing from /ui"
    return json.loads(match.group(1))


def test_ui_html_data_i18n_keys_exist_in_en_catalog() -> None:
    en_catalog = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    html = routes.ui().body.decode("utf-8")
    keys = set(_HTML_I18N_ATTR_RE.findall(html))
    assert len(keys) > 200, "expected /ui to carry declarative data-i18n* attributes across all shells"
    missing = sorted(k for k in keys if not _en_has_key(en_catalog, k))
    assert not missing, f"/ui references keys missing from en.json: {missing}"
    for attr in ("data-i18n-title", "data-i18n-aria-label", "data-i18n-placeholder"):
        assert attr + "=" in html, f"/ui should use {attr}"
    for prefix in ("browse.iptv.", "browse.jellyfin.", "browse.seerr.", "browse.plex.", "peers."):
        assert any(k.startswith(prefix) for k in keys), f"/ui shell missing {prefix}* data-i18n keys"
    # Mixed-markup Settings labels preserve dynamic .jfBrand spans and literal <code> tags.
    assert '<span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.integration_heading">' in html
    assert '<span data-i18n="settings.qr_size">QR size</span> <span id="setIdleQrSizeVal">168px</span>' in html
    assert '<code>/data/iptv.sqlite3</code>' in html


def test_ui_script_literal_translation_keys_exist_in_en_catalog() -> None:
    en_catalog = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    js_files = sorted(UI_DIR.glob("*.js"))
    assert js_files, "expected JS files in static/ui"
    required_localized = (
        "app.js",
        "playlist_queue.js",
        "jellyfin.js",
        "plex.js",
        "iptv.js",
        "seerr.js",
        "peers.js",
    )
    by_file: dict[str, set[str]] = {}
    found: set[str] = set()
    for js_path in js_files:
        keys = set(_JS_KEY_CALL_RE.findall(js_path.read_text(encoding="utf-8")))
        by_file[js_path.name] = keys
        found.update(keys)
    for name in required_localized:
        assert name in by_file, f"missing expected UI script {name}"
        assert by_file[name], f"{name} found zero literal translation keys"
    assert len(found) > 350, "expected many literal t('...') keys across all UI controllers"
    missing = sorted(k for k in found if not _en_has_key(en_catalog, k))
    assert not missing, f"JS references keys missing from en.json: {missing}"


def test_ui_scripts_load_i18n_before_other_controller_scripts() -> None:
    html = routes.ui().body.decode("utf-8")
    assert '<html lang="en" dir="ltr">' in html
    i18n_pos = html.index("/static/ui/i18n.js?v=")
    for later in (
        "realtime_transport.js",
        "playlist_queue.js",
        "app.js",
        "seerr.js",
        "jellyfin.js",
        "plex.js",
        "iptv.js",
        "peers.js",
    ):
        assert i18n_pos < html.index(f"/static/ui/{later}?v="), later
    assert html.index("window.RELAYTV_I18N") < i18n_pos
    for placeholder in ("__UI_LANG__", "__UI_DIR__", "__UI_I18N__", "__UI_ASSET_V__"):
        assert placeholder not in html
    for control in ("setUiLocale", "setDeviceLocale", "setClockFormat"):
        assert f'id="{control}"' in html


def _write_locale_tree(root: Path) -> Path:
    locales = root / "locales"
    locales.mkdir(parents=True)
    (locales / "manifest.json").write_text(
        json.dumps(
            {
                "default_locale": "en",
                "locales": [
                    {"code": "en", "native_name": "English", "dir": "ltr", "plural_rule": "en"},
                    {"code": "pl", "native_name": "Polski", "dir": "ltr", "plural_rule": "pl"},
                    {"code": "ar", "native_name": "العربية", "dir": "rtl", "plural_rule": "ar"},
                ],
            }
        ),
        encoding="utf-8",
    )
    en_catalog = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    (locales / "en.json").write_text(json.dumps(en_catalog), encoding="utf-8")
    (locales / "pl.json").write_text(json.dumps({"header.settings": "Ustawienia"}), encoding="utf-8")
    (locales / "ar.json").write_text(json.dumps({"header.settings": "الإعدادات"}), encoding="utf-8")
    return root


def test_ui_route_honors_lang_cookie_accept_language_and_settings(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("RELAYTV_STATIC_DIR", str(_write_locale_tree(tmp_path)))
    i18n.clear_caches()
    settings: dict[str, object] = {}
    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(settings))
    client = TestClient(create_app(testing=True))

    def fetch(url: str = "/ui", **headers: str):
        res = client.get(url, headers=headers)
        assert res.status_code == 200
        html = res.text
        payload = _bootstrap_from_html(html)
        return html, payload

    try:
        html, payload = fetch()
        assert '<html lang="en" dir="ltr">' in html
        assert payload["locale"] == "en"
        assert payload["messages"]["header.settings"] == "Settings"
        assert {e["code"] for e in payload["supported"]} == {"en", "pl", "ar"}
        assert "</script><" not in json.dumps(payload["messages"])  # sanity

        # 1. ?lang= beats cookie and Accept-Language (and sets rtl direction).
        html, payload = fetch("/ui?lang=ar", cookie="relaytv_lang=pl", **{"accept-language": "pl"})
        assert '<html lang="ar" dir="rtl">' in html
        assert payload["locale"] == "ar" and payload["dir"] == "rtl"
        assert payload["messages"]["header.settings"] == "الإعدادات"

        # 2. Cookie beats Accept-Language.
        html, payload = fetch(cookie="relaytv_lang=pl", **{"accept-language": "ar"})
        assert '<html lang="pl" dir="ltr">' in html
        assert payload["messages"]["header.settings"] == "Ustawienia"

        # 3. Accept-Language beats settings.locale.
        settings["locale"] = "ar"
        html, payload = fetch(**{"accept-language": "pl-PL,pl;q=0.9"})
        assert payload["locale"] == "pl"

        # 4. settings.locale is the fallback when the browser expresses nothing.
        html, payload = fetch()
        assert '<html lang="ar" dir="rtl">' in html
        assert payload["locale"] == "ar"

        # 5. Unsupported requests fall through to English.
        settings["locale"] = "auto"
        settings["clock_format"] = "24h"
        html, payload = fetch("/ui?lang=zz", **{"accept-language": "xx"})
        assert payload["locale"] == "en"
        assert payload["clock_format"] == "24h"
        # Catalog JSON is inlined safely for use inside <script>.
        assert "</script>" not in html.split("window.RELAYTV_I18N =", 1)[1].split(";</script>", 1)[0]
    finally:
        i18n.clear_caches()


def test_structured_api_error_codes_preserve_detail_and_map_to_en_catalog(
    monkeypatch, tmp_path
) -> None:
    from relaytv_app import upload_store
    from relaytv_app.main import _infer_http_error_code

    monkeypatch.setattr(upload_store, "uploads_root", lambda: str(tmp_path / "uploads"))
    en_catalog = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    client = TestClient(create_app(testing=True))

    # 1. Cross-site 403 rejection emits error_code while preserving detail verbatim.
    res_403 = client.post(
        "/pause",
        headers={"Origin": "https://evil.example", "Host": "relaytv.local"},
    )
    assert res_403.status_code == 403
    body_403 = res_403.json()
    assert body_403["detail"] == "cross-site write request rejected"
    assert body_403["error_code"] == "not_authorized"
    assert f"errors.{body_403['error_code']}" in en_catalog

    # 2. Missing URL 400 on /share emits invalid_url while preserving detail verbatim.
    res_400 = client.post("/share", json={})
    assert res_400.status_code == 400
    body_400 = res_400.json()
    assert body_400["detail"] == "Missing url or link"
    assert body_400["error_code"] == "invalid_url"
    assert f"errors.{body_400['error_code']}" in en_catalog

    # 3. Unsupported upload media type emits unsupported_media while preserving detail.
    res_media = client.post(
        "/ingest/media",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
    )
    assert res_media.status_code == 400
    body_media = res_media.json()
    assert "Unsupported media type" in body_media["detail"]
    assert body_media["error_code"] == "unsupported_media"
    assert f"errors.{body_media['error_code']}" in en_catalog

    # 4. 413 upload limit maps to upload_too_large and exists in en.json.
    assert (
        _infer_http_error_code(413, "Uploaded media exceeds configured storage size limit")
        == "upload_too_large"
    )
    assert "errors.upload_too_large" in en_catalog


def test_regional_base_language_catalog_fallback_and_float_plurals() -> None:
    # Base/regional Portuguese tags ("pt", "pt-PT") must resolve to supported pt-BR catalog.
    pt_br = i18n.load_catalog("pt-BR")
    assert i18n.load_catalog("pt")["common.close"] == pt_br["common.close"]
    assert i18n.t("common.close", locale="pt-PT") == pt_br["common.close"]
    assert i18n.t("common.close", locale="pt-PT") != "Close"
    boot = i18n.bootstrap_payload("pt-PT")
    assert boot["locale"] == "pt-BR"
    assert boot["messages"]["common.close"] == pt_br["common.close"]

    # Whole-valued floats (e.g. JSON-parsed 1.0) match JS Intl.PluralRules ('one'), not 'other'.
    for loc in ("en", "de", "pl", "he"):
        assert i18n.select_plural_category(loc, 1.0) == "one"
    assert i18n.select_plural_category("he", 0.5) == "one"


def test_catalog_cache_thread_safety_under_concurrent_workers() -> None:
    from concurrent.futures import ThreadPoolExecutor

    i18n.clear_caches()
    locales = ["en", "es", "de", "fr", "pt-BR", "ja", "pl", "ar"]

    def _worker(idx: int) -> str:
        loc = locales[idx % len(locales)]
        cat = i18n.load_catalog(loc)
        # Mutating returned dict must never corrupt the shared cache.
        cat["common.close"] = "MUTATED"
        return i18n.t("common.close", locale=loc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(64)))

    assert all(r and r != "MUTATED" and r != "common.close" for r in results)


def test_hebrew_catalog_rtl_legacy_alias_and_plural_selection(monkeypatch) -> None:
    i18n.clear_caches()
    manifest = json.loads((LOCALES_DIR / "manifest.json").read_text(encoding="utf-8"))
    he_entry = next(e for e in manifest["locales"] if e["code"] == "he")
    assert he_entry["dir"] == "rtl" and he_entry["plural_rule"] == "he"
    assert he_entry["native_name"] == "עברית"

    # Legacy Android/Java codes resolve to he in negotiation and normalization.
    supported = [e["code"] for e in manifest["locales"]]
    assert i18n.normalize_locale("iw") == "he"
    assert i18n.normalize_locale("iw-IL") == "he-IL"
    assert i18n.negotiate_accept_language("iw-IL, en;q=0.5", supported) == "he"
    assert i18n.is_rtl("he") is True and i18n.is_rtl("iw-IL") is True

    # Real-catalog plural selection: one / two / other.
    assert i18n.t("queue.count", locale="he", count=1) == "1 פריט"
    assert i18n.t("queue.count", locale="he", count=2) == "2 פריטים"
    assert i18n.t("queue.count", locale="he", count=5) == "5 פריטים"
    he = json.loads((LOCALES_DIR / "he.json").read_text(encoding="utf-8"))
    for stem in ("queue.count", "peers.item_count", "browse.iptv.channel_count"):
        assert {f"{stem}_one", f"{stem}_two", f"{stem}_other"} <= set(he)

    # Real-catalog /ui SSR injects lang="he" dir="rtl" for both ?lang=he and legacy iw-IL.
    client = TestClient(create_app(testing=True))
    ui_he = client.get("/ui?lang=he")
    assert ui_he.status_code == 200
    assert '<html lang="he" dir="rtl">' in ui_he.text
    boot_he = _bootstrap_from_html(ui_he.text)
    assert boot_he["locale"] == "he" and boot_he["dir"] == "rtl"
    assert boot_he["messages"]["settings.lang_he"] == "עברית"

    ui_iw = client.get("/ui", headers={"Accept-Language": "iw-IL, en;q=0.5"})
    assert ui_iw.status_code == 200
    assert '<html lang="he" dir="rtl">' in ui_iw.text


def test_playback_skip_buttons_have_matching_localized_intervals():
    for code in ("en", "ar", "de", "es", "fr", "he", "ja", "pl", "pt-BR"):
        catalog = json.loads((LOCALES_DIR / f"{code}.json").read_text())
        key = "remote.forward_10_seconds"
        assert "10" in catalog[key] and "30" not in catalog[key]
        assert catalog[key] != catalog["remote.back_10_seconds"]
        assert list(catalog).index(key) + 1 == list(catalog).index("remote.forward_30_seconds")
