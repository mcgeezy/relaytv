# SPDX-License-Identifier: GPL-3.0-only
"""Core internationalization (i18n) runtime for RelayTV.

Provides deterministic BCP-47 locale normalization and fallback resolution,
HTTP ``Accept-Language`` negotiation, mtime-cached JSON translation catalog
loading (always merged over ``en.json``), safe named ``{var}`` interpolation,
CLDR cardinal plural category selection, and dev/test pseudo-localization.

Never calls ``locale.setlocale()``: container images run with ``C.UTF-8`` and
mutating process-wide C locale state is unsafe across FastAPI worker threads.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Mapping

from .config import env_bool, runtime_config

DEFAULT_LOCALE = "en"
AUTO_LOCALE = "auto"
PSEUDO_LOCALE = "x-pseudo"

CLOCK_FORMATS = frozenset({"auto", "12h", "24h"})
PLURAL_CATEGORIES = ("zero", "one", "two", "few", "many", "other")

# Base languages and scripts that lay out right-to-left.
_RTL_LANGUAGES = frozenset({"ar", "dv", "fa", "he", "ku", "ps", "sd", "ug", "ur", "yi"})
_RTL_SCRIPTS = frozenset({"Arab", "Hebr", "Syrc", "Thaa"})

# Legacy ISO 639-1 aliases -> modern canonical primary language subtag.
_LANGUAGE_ALIASES = {
    "in": "id",
    "iw": "he",
    "ji": "yi",
}

# Regional Chinese tags without an explicit script map cleanly to Hans / Hant.
_ZH_SCRIPT_BY_REGION = {
    "CN": "Hans",
    "SG": "Hans",
    "TW": "Hant",
    "HK": "Hant",
    "MO": "Hant",
}

_LANG_SUBTAG_RE = re.compile(r"^[A-Za-z]{2,3}$")
_SCRIPT_SUBTAG_RE = re.compile(r"^[A-Za-z]{4}$")
_REGION_SUBTAG_RE = re.compile(r"^(?:[A-Za-z]{2}|[0-9]{3})$")
_VARIANT_SUBTAG_RE = re.compile(r"^(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3})$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")

# Deterministic Latin accent map for x-pseudo visual / encoding stress tests.
_PSEUDO_CHAR_MAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "ÁƁÇĎÉƑĜĦÍĴĶĻMÑÓÞQŘŠŢÚVWXÝŽáƀçďéƒĝħíĵķļmñóþqřšţúvwxýž",
)

_DEFAULT_MANIFEST_ENTRY: dict[str, str] = {
    "code": "en",
    "native_name": "English",
    "dir": "ltr",
    "plural_rule": "en",
}

_PSEUDO_MANIFEST_ENTRY: dict[str, str] = {
    "code": PSEUDO_LOCALE,
    "native_name": "Pseudo (x-pseudo)",
    "dir": "ltr",
    "plural_rule": "en",
}

_CACHE_LOCK = threading.Lock()
# path -> (mtime_ns, size, parsed_json)
_JSON_FILE_CACHE: dict[str, tuple[int, int, object]] = {}
# (locales_dir_str, locale_code, en_sig, loc_sig) -> merged catalog dict
_MERGED_CATALOG_CACHE: dict[tuple[str, str, tuple[int, int], tuple[int, int]], dict[str, str]] = {}


def pseudo_locale_enabled() -> bool:
    """Return True only when explicitly enabled for dev/testing."""
    return env_bool("RELAYTV_I18N_PSEUDO", False)


_BUILTIN_LOCALES_DIR = Path(__file__).resolve().parent / "static" / "locales"


def default_locales_dir() -> Path:
    """Resolve the active static locales directory."""
    env_root = (os.getenv("RELAYTV_STATIC_DIR") or "").strip()
    if env_root:
        candidate = Path(env_root) / "locales"
        if candidate.is_dir():
            return candidate
    return _BUILTIN_LOCALES_DIR


def _resolve_locales_dir(locales_dir: Path | str | None = None) -> Path:
    if locales_dir is not None:
        return Path(locales_dir)
    return default_locales_dir()


def _normalize_bcp47_parts(value: object) -> tuple[str, list[str]]:
    """Parse and canonicalize a BCP-47 tag into (canonical_tag, parts).

    Returns ("", []) when invalid or not a concrete BCP-47 tag.
    """
    if value is None or isinstance(value, bool):
        return "", []
    raw = str(value).strip()
    if not raw or len(raw) > 35:
        return "", []
    if any(ch in raw for ch in ("/", "\\", "..", "\x00", "\r", "\n", "\t", " ")):
        return "", []
    cleaned = raw.replace("_", "-")
    lowered = cleaned.lower()
    if lowered == PSEUDO_LOCALE:
        return PSEUDO_LOCALE, [PSEUDO_LOCALE]

    raw_parts = cleaned.split("-")
    if not raw_parts or any(not part for part in raw_parts):
        return "", []

    lang_raw = raw_parts[0]
    if not _LANG_SUBTAG_RE.fullmatch(lang_raw):
        return "", []
    lang = _LANGUAGE_ALIASES.get(lang_raw.lower(), lang_raw.lower())

    idx = 1
    script = ""
    region = ""
    variants: list[str] = []

    if idx < len(raw_parts) and _SCRIPT_SUBTAG_RE.fullmatch(raw_parts[idx]):
        script = raw_parts[idx].title()
        idx += 1

    if idx < len(raw_parts) and _REGION_SUBTAG_RE.fullmatch(raw_parts[idx]):
        region = raw_parts[idx].upper()
        idx += 1

    while idx < len(raw_parts):
        part = raw_parts[idx]
        if not _VARIANT_SUBTAG_RE.fullmatch(part):
            return "", []
        variant = part.lower()
        if variant in variants:
            return "", []
        variants.append(variant)
        idx += 1

    if lang == "zh" and not script and region in _ZH_SCRIPT_BY_REGION and not variants:
        script = _ZH_SCRIPT_BY_REGION[region]
        region = ""

    parts = [lang]
    if script:
        parts.append(script)
    if region:
        parts.append(region)
    parts.extend(variants)
    return "-".join(parts), parts


def normalize_locale(
    value: object,
    *,
    allow_auto: bool = True,
    default: str = "",
) -> str:
    """Normalize a locale tag into canonical BCP-47 form (or ``"auto"``).

    Examples:
        ``"pt_br"`` -> ``"pt-BR"``
        ``"zh-cn"`` -> ``"zh-Hans"``
        ``"es_419"`` -> ``"es-419"``
        ``"auto"`` -> ``"auto"`` (when ``allow_auto=True``)
        invalid / unsafe input -> ``default`` (``""`` by default)
    """
    if value is None or isinstance(value, bool):
        return default
    raw = str(value).strip()
    if not raw:
        return default
    if raw.lower() == AUTO_LOCALE:
        return AUTO_LOCALE if allow_auto else default
    canonical, _parts = _normalize_bcp47_parts(raw)
    return canonical or default


def normalize_locale_setting(value: object, *, allow_pseudo: bool | None = None) -> str:
    """Normalize a persisted/API device locale setting (``"auto"`` or BCP-47 tag)."""
    normalized = normalize_locale(value, allow_auto=True, default=AUTO_LOCALE)
    if not normalized:
        return AUTO_LOCALE
    if normalized == PSEUDO_LOCALE:
        pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
        return PSEUDO_LOCALE if pseudo_ok else AUTO_LOCALE
    return normalized


def normalize_clock_format(value: object) -> str:
    """Normalize clock format preference into ``"auto" | "12h" | "24h"``."""
    if value is None or isinstance(value, bool):
        return "auto"
    raw = str(value).strip().lower()
    if raw in CLOCK_FORMATS:
        return raw
    return "auto"


def _locale_chain_without_default(tag: object, *, allow_pseudo: bool | None = None) -> list[str]:
    """Return the normalized fallback chain for ``tag`` without appending ``"en"``."""
    if tag is None or isinstance(tag, bool):
        return []
    raw = str(tag).strip()
    if not raw or raw.lower() == AUTO_LOCALE:
        return []
    canonical, parts = _normalize_bcp47_parts(raw)
    if not canonical:
        return []
    if canonical == PSEUDO_LOCALE:
        pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
        return [PSEUDO_LOCALE] if pseudo_ok else []

    lang = parts[0]
    script = parts[1] if len(parts) > 1 and _SCRIPT_SUBTAG_RE.fullmatch(parts[1]) else ""
    region_idx = 2 if script else 1
    region = (
        parts[region_idx]
        if len(parts) > region_idx and _REGION_SUBTAG_RE.fullmatch(parts[region_idx])
        else ""
    )

    chain: list[str] = []

    def _add(candidate: str) -> None:
        if candidate and candidate not in chain:
            chain.append(candidate)

    _add(canonical)
    if script and region:
        _add(f"{lang}-{script}-{region}")
    if script:
        _add(f"{lang}-{script}")
    if region and not script:
        _add(f"{lang}-{region}")
    _add(lang)
    return chain


def resolve_locale_chain(tag: object, *, allow_pseudo: bool | None = None) -> list[str]:
    """Return deterministic fallback chain: exact -> language-script -> base -> ``"en"``."""
    chain = _locale_chain_without_default(tag, allow_pseudo=allow_pseudo)
    if DEFAULT_LOCALE not in chain:
        chain.append(DEFAULT_LOCALE)
    return chain


def _read_json_cached(path: Path) -> tuple[tuple[int, int], object | None]:
    """Read and parse a JSON file, caching by ``(mtime_ns, size)``."""
    try:
        st = path.stat()
    except OSError:
        return (0, 0), None
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _CACHE_LOCK:
        cached = _JSON_FILE_CACHE.get(key)
        if cached is not None and (cached[0], cached[1]) == sig:
            return sig, cached[2]
    try:
        with path.open("rb") as fh:
            fstat = os.fstat(fh.fileno())
            read_sig = (fstat.st_mtime_ns, fstat.st_size)
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return (0, 0), None
    if path.name != "manifest.json" and isinstance(data, dict):
        data = {k: v for k, v in data.items() if isinstance(v, str) and v}
    with _CACHE_LOCK:
        _JSON_FILE_CACHE[key] = (read_sig[0], read_sig[1], data)
    return read_sig, data


def clear_caches() -> None:
    """Clear in-memory JSON and merged catalog caches (useful in tests)."""
    with _CACHE_LOCK:
        _JSON_FILE_CACHE.clear()
        _MERGED_CATALOG_CACHE.clear()


def supported_locales(
    *,
    include_pseudo: bool = False,
    locales_dir: Path | str | None = None,
) -> list[dict[str, str]]:
    """Return supported locale metadata entries from ``manifest.json``."""
    base_dir = _resolve_locales_dir(locales_dir)
    _sig, data = _read_json_cached(base_dir / "manifest.json")
    entries: list[dict[str, str]] = []
    seen: set[str] = set()

    raw_locales = data.get("locales") if isinstance(data, dict) else None
    if isinstance(raw_locales, list):
        for item in raw_locales:
            if not isinstance(item, dict):
                continue
            code = normalize_locale(item.get("code"), allow_auto=False)
            if not code or code == PSEUDO_LOCALE or code in seen:
                continue
            direction = str(item.get("dir") or "").strip().lower()
            if direction not in ("ltr", "rtl"):
                direction = "rtl" if _is_rtl_tag(code) else "ltr"
            native_name = str(item.get("native_name") or code).strip() or code
            plural_rule = (
                normalize_locale(item.get("plural_rule"), allow_auto=False) or code.split("-")[0]
            )
            entries.append(
                {
                    "code": code,
                    "native_name": native_name,
                    "dir": direction,
                    "plural_rule": plural_rule,
                }
            )
            seen.add(code)

    if DEFAULT_LOCALE not in seen:
        entries.insert(0, dict(_DEFAULT_MANIFEST_ENTRY))
        seen.add(DEFAULT_LOCALE)

    if include_pseudo:
        entries.append(dict(_PSEUDO_MANIFEST_ENTRY))

    return entries


def supported_locale_codes(
    *,
    include_pseudo: bool = False,
    locales_dir: Path | str | None = None,
) -> list[str]:
    """Return ordered list of supported locale codes."""
    return [
        entry["code"]
        for entry in supported_locales(include_pseudo=include_pseudo, locales_dir=locales_dir)
    ]


def _is_rtl_tag(tag: str) -> bool:
    canonical, parts = _normalize_bcp47_parts(tag)
    if not canonical or canonical == PSEUDO_LOCALE:
        return False
    if parts[0] in _RTL_LANGUAGES:
        return True
    if len(parts) > 1 and parts[1] in _RTL_SCRIPTS:
        return True
    return False


def is_rtl(locale: object, *, locales_dir: Path | str | None = None) -> bool:
    """Return True if ``locale`` is a right-to-left language/script."""
    normalized = normalize_locale(locale, allow_auto=False)
    if not normalized or normalized == PSEUDO_LOCALE:
        return False
    for entry in supported_locales(locales_dir=locales_dir):
        if entry["code"].lower() == normalized.lower():
            return entry.get("dir") == "rtl"
    return _is_rtl_tag(normalized)


_ACCEPT_LANGUAGE_MAX_CHARS = 2048
_ACCEPT_LANGUAGE_MAX_TAGS = 32


def _build_supported_locale_index(
    supported: Iterable[str],
    *,
    allow_pseudo: bool | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    by_lower: dict[str, str] = {}
    by_base: dict[str, str] = {}
    pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
    for item in supported:
        code = normalize_locale(item, allow_auto=False)
        if not code:
            continue
        if code == PSEUDO_LOCALE and not pseudo_ok:
            continue
        low = code.lower()
        if low not in by_lower:
            by_lower[low] = code
            base = code.split("-")[0].lower()
            by_base.setdefault(base, code)
    return by_lower, by_base


def _match_supported_locale_indexed(
    tag: object,
    by_lower: Mapping[str, str],
    by_base: Mapping[str, str],
    *,
    allow_pseudo: bool | None = None,
) -> str | None:
    chain = _locale_chain_without_default(tag, allow_pseudo=allow_pseudo)
    if not chain:
        return None

    for candidate in chain:
        hit = by_lower.get(candidate.lower())
        if hit:
            return hit

    # Base-language regional fallback (e.g., request "pt" or "pt-PT" -> supported "pt-BR").
    base_lang = chain[-1].split("-")[0].lower()
    if base_lang in by_base:
        return by_base[base_lang]

    return None


def _match_supported_locale(
    tag: object,
    supported: Iterable[str],
    *,
    allow_pseudo: bool | None = None,
) -> str | None:
    """Match a single locale tag against ``supported`` using BCP-47 fallback."""
    by_lower, by_base = _build_supported_locale_index(supported, allow_pseudo=allow_pseudo)
    return _match_supported_locale_indexed(tag, by_lower, by_base, allow_pseudo=allow_pseudo)


def negotiate_accept_language(
    header: str | None,
    supported: Iterable[str] | None = None,
    *,
    default: str = DEFAULT_LOCALE,
    locales_dir: Path | str | None = None,
    allow_pseudo: bool | None = None,
) -> str:
    """Negotiate the best supported locale from an HTTP ``Accept-Language`` header."""
    supported_codes = (
        list(supported)
        if supported is not None
        else supported_locale_codes(locales_dir=locales_dir)
    )
    if not header or not isinstance(header, str):
        return default

    bounded_header = header[:_ACCEPT_LANGUAGE_MAX_CHARS]
    raw_entries = bounded_header.split(",", _ACCEPT_LANGUAGE_MAX_TAGS)[:_ACCEPT_LANGUAGE_MAX_TAGS]
    parsed: list[tuple[float, int, str]] = []
    for index, raw_entry in enumerate(raw_entries):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = [p.strip() for p in entry.split(";")]
        tag = parts[0]
        if not tag:
            continue
        q = 1.0
        valid_q = True
        for param in parts[1:]:
            if "=" not in param:
                continue
            k, v = param.split("=", 1)
            if k.strip().lower() == "q":
                try:
                    q_val = float(v.strip())
                except ValueError:
                    valid_q = False
                    break
                if not math.isfinite(q_val) or q_val < 0.0 or q_val > 1.0:
                    valid_q = False
                    break
                q = q_val
        if not valid_q or q <= 0.0:
            continue
        parsed.append((q, index, tag))

    # Stable sort: highest quality first, preserving header order on ties.
    parsed.sort(key=lambda item: (-item[0], item[1]))
    by_lower, by_base = _build_supported_locale_index(supported_codes, allow_pseudo=allow_pseudo)

    for _q, _index, tag in parsed:
        if tag == "*":
            return default
        matched = _match_supported_locale_indexed(
            tag, by_lower, by_base, allow_pseudo=allow_pseudo
        )
        if matched:
            return matched

    return default


def resolve_device_locale(
    settings_payload: Mapping[str, object] | None = None,
    *,
    supported: Iterable[str] | None = None,
    allow_pseudo: bool | None = None,
    locales_dir: Path | str | None = None,
) -> str:
    """Resolve the active TV / device locale from settings or runtime config."""
    supported_codes = (
        list(supported)
        if supported is not None
        else supported_locale_codes(locales_dir=locales_dir)
    )
    raw_locale: object = None
    if isinstance(settings_payload, Mapping) and "locale" in settings_payload:
        raw_locale = settings_payload.get("locale")
    else:
        raw_locale = runtime_config.snapshot().raw("RELAYTV_LOCALE")

    normalized = normalize_locale(raw_locale, allow_auto=True, default=AUTO_LOCALE)
    if not normalized or normalized == AUTO_LOCALE:
        return DEFAULT_LOCALE
    if normalized == PSEUDO_LOCALE:
        pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
        return PSEUDO_LOCALE if pseudo_ok else DEFAULT_LOCALE

    matched = _match_supported_locale(normalized, supported_codes, allow_pseudo=allow_pseudo)
    return matched or DEFAULT_LOCALE


def resolve_ui_locale(
    query_lang: str | None = None,
    cookie_lang: str | None = None,
    accept_language: str | None = None,
    settings_payload: Mapping[str, object] | None = None,
    *,
    supported: Iterable[str] | None = None,
    allow_pseudo: bool | None = None,
    locales_dir: Path | str | None = None,
) -> str:
    """Resolve the controller (``/ui``) locale using the 5-step precedence chain:

    1. Explicit ``?lang=<tag>`` query override
    2. Browser cookie (``relaytv_lang``)
    3. HTTP ``Accept-Language`` header
    4. Device ``settings.locale`` (when explicitly set, not ``"auto"``)
    5. Canonical fallback ``"en"``
    """
    supported_codes = (
        list(supported)
        if supported is not None
        else supported_locale_codes(locales_dir=locales_dir)
    )
    pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
    effective_supported = (
        [*supported_codes, PSEUDO_LOCALE]
        if pseudo_ok and PSEUDO_LOCALE not in supported_codes
        else supported_codes
    )

    for explicit in (query_lang, cookie_lang):
        norm = normalize_locale(explicit, allow_auto=True, default="")
        if not norm or norm == AUTO_LOCALE:
            continue
        if norm == PSEUDO_LOCALE:
            if pseudo_ok:
                return PSEUDO_LOCALE
            continue
        matched = _match_supported_locale(norm, effective_supported, allow_pseudo=pseudo_ok)
        if matched:
            return matched

    if accept_language:
        negotiated = negotiate_accept_language(
            accept_language,
            supported=supported_codes,
            default="",
            locales_dir=locales_dir,
            allow_pseudo=False,
        )
        if negotiated:
            return negotiated

    return resolve_device_locale(
        settings_payload,
        supported=supported_codes,
        allow_pseudo=pseudo_ok,
        locales_dir=locales_dir,
    )


def pseudo_localize(text: str) -> str:
    """Accent and expand ``text`` (~30-35% longer) while keeping ``{var}`` tokens intact."""
    if not isinstance(text, str) or not text:
        return str(text or "")

    out_parts: list[str] = []
    pos = 0
    visible_chars = 0
    for match in _PLACEHOLDER_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            chunk = text[pos:start]
            visible_chars += len(chunk)
            out_parts.append(chunk.translate(_PSEUDO_CHAR_MAP))
        out_parts.append(match.group(0))
        pos = end
    if pos < len(text):
        tail = text[pos:]
        visible_chars += len(tail)
        out_parts.append(tail.translate(_PSEUDO_CHAR_MAP))

    accented = "".join(out_parts)
    pad_len = max(2, int(round(visible_chars * 0.3)))
    pad = "~" * pad_len
    return f"[{accented} {pad}]"


def _load_raw_locale_file(
    code: str,
    *,
    locales_dir: Path | str | None = None,
) -> tuple[tuple[int, int], dict[str, str]]:
    base_dir = _resolve_locales_dir(locales_dir)
    path = base_dir / f"{code}.json"
    sig, data = _read_json_cached(path)
    if not isinstance(data, dict):
        return sig, {}
    return sig, data


def _find_best_catalog_code(
    locale: object,
    *,
    locales_dir: Path | str | None = None,
    allow_pseudo: bool | None = None,
) -> str:
    normalized = normalize_locale(locale, allow_auto=True, default=DEFAULT_LOCALE)
    if not normalized or normalized in (AUTO_LOCALE, DEFAULT_LOCALE):
        return DEFAULT_LOCALE
    if normalized == PSEUDO_LOCALE:
        pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
        return PSEUDO_LOCALE if pseudo_ok else DEFAULT_LOCALE

    base_dir = _resolve_locales_dir(locales_dir)
    for candidate in resolve_locale_chain(normalized, allow_pseudo=allow_pseudo):
        if candidate == DEFAULT_LOCALE:
            break
        if (base_dir / f"{candidate}.json").is_file():
            return candidate
    # Base-language regional fallback (e.g., "pt" or "pt-PT" -> supported "pt-BR").
    matched = _match_supported_locale(
        normalized,
        supported_locale_codes(include_pseudo=False, locales_dir=base_dir),
        allow_pseudo=False,
    )
    if matched and matched != DEFAULT_LOCALE and (base_dir / f"{matched}.json").is_file():
        return matched
    return DEFAULT_LOCALE


def load_catalog(
    locale: object = DEFAULT_LOCALE,
    *,
    locales_dir: Path | str | None = None,
    allow_pseudo: bool | None = None,
) -> dict[str, str]:
    """Return an independently mutable catalog merged over English."""
    base_dir = _resolve_locales_dir(locales_dir)
    resolved = _find_best_catalog_code(locale, locales_dir=base_dir, allow_pseudo=allow_pseudo)
    return dict(_catalog(resolved, base_dir))


def _catalog(resolved: str, base_dir: Path) -> dict[str, str]:
    """Shared internal catalog. Callers must never mutate it."""
    en_sig, en_messages = _load_raw_locale_file(DEFAULT_LOCALE, locales_dir=base_dir)

    if resolved == PSEUDO_LOCALE:
        cache_key = (str(base_dir), PSEUDO_LOCALE, en_sig, (0, 0))
        with _CACHE_LOCK:
            cached = _MERGED_CATALOG_CACHE.get(cache_key)
            if cached is not None:
                return cached
        pseudo_catalog = {k: pseudo_localize(v) for k, v in en_messages.items()}
        with _CACHE_LOCK:
            _MERGED_CATALOG_CACHE[cache_key] = pseudo_catalog
        return pseudo_catalog

    if resolved == DEFAULT_LOCALE:
        return en_messages

    loc_sig, loc_messages = _load_raw_locale_file(resolved, locales_dir=base_dir)
    cache_key = (str(base_dir), resolved, en_sig, loc_sig)
    with _CACHE_LOCK:
        cached = _MERGED_CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return cached

    merged = dict(en_messages)
    merged.update(loc_messages)
    with _CACHE_LOCK:
        _MERGED_CATALOG_CACHE[cache_key] = merged
    return merged


def _decimal_plural_operands(count: int | float) -> tuple[Decimal, int, int]:
    """Extract CLDR plural operands (n, i, v) for cardinal plural selection."""
    if isinstance(count, bool):
        d = Decimal(int(count))
    elif isinstance(count, int):
        d = Decimal(abs(count))
    elif isinstance(count, float):
        if not math.isfinite(count):
            d = Decimal(0)
        elif count.is_integer():
            # Match JS Intl.PluralRules where whole-valued floats (e.g. 1.0) have v=0.
            d = Decimal(abs(int(count)))
        else:
            try:
                d = abs(Decimal(str(count)))
            except (InvalidOperation, ValueError):
                d = Decimal(0)
    else:
        try:
            d = abs(Decimal(str(count)))
        except (InvalidOperation, ValueError):
            d = Decimal(0)
        if not d.is_finite():
            d = Decimal(0)
    tup = d.as_tuple()
    exp = tup.exponent if isinstance(tup.exponent, int) else 0
    v = -exp if exp < 0 else 0
    i = int(d)
    return d, i, v


def select_plural_category(locale: object, count: int | float) -> str:
    """Select the CLDR cardinal plural category for ``locale`` and ``count``.

    Supports ``en``, ``es``, ``de``, ``fr``, ``pt-BR`` (``pt``), ``ja``,
    ``pl``, ``ar``, and ``he`` matching ICU / ``Intl.PluralRules``.
    """
    normalized = normalize_locale(locale, allow_auto=False, default=DEFAULT_LOCALE)
    if normalized == PSEUDO_LOCALE:
        base = DEFAULT_LOCALE
    else:
        base = normalized.split("-")[0].lower() if normalized else DEFAULT_LOCALE

    n, i, v = _decimal_plural_operands(count)

    if base == "ja":
        return "other"

    if base in ("fr", "pt"):
        if i in (0, 1):
            return "one"
        if v == 0 and i != 0 and i % 1_000_000 == 0:
            return "many"
        return "other"

    if base == "es":
        if n == 1:
            return "one"
        if v == 0 and i != 0 and i % 1_000_000 == 0:
            return "many"
        return "other"

    if base == "pl":
        if i == 1 and v == 0:
            return "one"
        if v == 0:
            mod10 = i % 10
            mod100 = i % 100
            if mod10 in (2, 3, 4) and mod100 not in (12, 13, 14):
                return "few"
            if (i != 1 and mod10 in (0, 1)) or mod10 in (5, 6, 7, 8, 9) or mod100 in (12, 13, 14):
                return "many"
        return "other"

    if base == "ar":
        if n == 0:
            return "zero"
        if n == 1:
            return "one"
        if n == 2:
            return "two"
        if v == 0:
            mod100 = i % 100
            if 3 <= mod100 <= 10:
                return "few"
            if 11 <= mod100 <= 99:
                return "many"
        return "other"

    if base == "he":
        if (i == 1 and v == 0) or (i == 0 and v != 0):
            return "one"
        if i == 2 and v == 0:
            return "two"
        return "other"

    # Default Germanic rule (en, de, and other standard 2-form languages).
    if i == 1 and v == 0:
        return "one"
    return "other"


def format_message(template: str, variables: Mapping[str, object] | None = None) -> str:
    """Safely interpolate ``{name}`` placeholders without ever raising on braces."""
    if not variables or "{" not in template:
        return template

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in variables and variables[name] is not None:
            return str(variables[name])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def extract_placeholders(template: str) -> set[str]:
    """Return the set of named ``{var}`` placeholders referenced in ``template``."""
    if not isinstance(template, str):
        return set()
    return set(_PLACEHOLDER_RE.findall(template))


def t(
    key: str,
    *,
    locale: str = DEFAULT_LOCALE,
    count: int | float | None = None,
    allow_pseudo: bool | None = None,
    locales_dir: Path | str | None = None,
    **variables: object,
) -> str:
    """Translate ``key`` for ``locale`` with optional pluralization and ``{var}`` interpolation."""
    base_dir = _resolve_locales_dir(locales_dir)
    resolved = _find_best_catalog_code(locale, locales_dir=base_dir, allow_pseudo=allow_pseudo)

    fmt_vars: dict[str, object] = dict(variables)
    if count is not None and "count" not in fmt_vars:
        fmt_vars["count"] = count

    template: str | None = None

    if count is not None:
        if resolved == PSEUDO_LOCALE:
            catalog = _catalog(PSEUDO_LOCALE, base_dir)
            cat = select_plural_category(DEFAULT_LOCALE, count)
            template = catalog.get(f"{key}_{cat}") or catalog.get(f"{key}_other") or catalog.get(key)
        elif resolved == DEFAULT_LOCALE:
            en_catalog = _catalog(DEFAULT_LOCALE, base_dir)
            cat = select_plural_category(DEFAULT_LOCALE, count)
            template = (
                en_catalog.get(f"{key}_{cat}")
                or en_catalog.get(f"{key}_other")
                or en_catalog.get(key)
            )
        else:
            # Prefer the active locale's own plural variants before falling back to English
            # so a partial catalog missing a key still selects English's plural category cleanly.
            _sig, active_raw = _load_raw_locale_file(resolved, locales_dir=base_dir)
            cat_active = select_plural_category(resolved, count)
            template = (
                active_raw.get(f"{key}_{cat_active}")
                or active_raw.get(f"{key}_other")
                or active_raw.get(key)
            )
            if template is None:
                en_catalog = _catalog(DEFAULT_LOCALE, base_dir)
                cat_en = select_plural_category(DEFAULT_LOCALE, count)
                template = (
                    en_catalog.get(f"{key}_{cat_en}")
                    or en_catalog.get(f"{key}_other")
                    or en_catalog.get(key)
                )
    else:
        catalog = _catalog(resolved, base_dir)
        template = catalog.get(key)

    if template is None:
        return key
    return format_message(template, fmt_vars)


def tv_t(
    key: str,
    *,
    settings_payload: Mapping[str, object] | None = None,
    count: int | float | None = None,
    allow_pseudo: bool | None = None,
    locales_dir: Path | str | None = None,
    **variables: object,
) -> str:
    """Translate ``key`` using the TV / device locale from ``settings_payload`` or runtime config."""
    locale = resolve_device_locale(
        settings_payload,
        allow_pseudo=allow_pseudo,
        locales_dir=locales_dir,
    )
    return t(
        key,
        locale=locale,
        count=count,
        allow_pseudo=allow_pseudo,
        locales_dir=locales_dir,
        **variables,
    )


def bootstrap_payload(
    locale: object,
    *,
    clock_format: object = "auto",
    include_supported: bool = True,
    asset_version: str | None = None,
    allow_pseudo: bool | None = None,
    locales_dir: Path | str | None = None,
) -> dict[str, object]:
    """Build the JSON-serializable payload injected into ``window.RELAYTV_I18N``."""
    base_dir = _resolve_locales_dir(locales_dir)
    pseudo_ok = pseudo_locale_enabled() if allow_pseudo is None else bool(allow_pseudo)
    resolved = _find_best_catalog_code(locale, locales_dir=base_dir, allow_pseudo=pseudo_ok)
    payload: dict[str, object] = {
        "locale": resolved,
        "dir": "rtl" if is_rtl(resolved, locales_dir=base_dir) else "ltr",
        "clock_format": normalize_clock_format(clock_format),
        "messages": load_catalog(resolved, locales_dir=base_dir, allow_pseudo=pseudo_ok),
    }
    if include_supported:
        payload["supported"] = supported_locales(include_pseudo=pseudo_ok, locales_dir=base_dir)
    if asset_version is not None:
        payload["asset_version"] = str(asset_version)
    return payload
