# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
import urllib.parse

from fastapi.testclient import TestClient
import pytest

from relaytv_app import state
from relaytv_app.integrations import seerr_service
from relaytv_app.integrations.seerr_client import SeerrConfig
from relaytv_app.main import create_app


class _Config:
    enabled = True
    configured = True
    configuration_error = ""
    server_url = "https://seerr.example"
    api_key = "secret"
    shared_requests_enabled = False
    request_user_id = None
    request_mode = "disabled"


@pytest.fixture(autouse=True)
def _clear_seerr_caches():
    seerr_service._clear_request_metadata_cache()
    seerr_service._clear_image_proxy_fallback_cache()
    yield
    seerr_service._clear_request_metadata_cache()
    seerr_service._clear_image_proxy_fallback_cache()


@pytest.mark.parametrize(
    ("raw_tag", "expected"),
    [
        ("en", "en"),
        ("en-US", "en"),
        ("es", "es"),
        ("es-419", "es"),
        ("es_MX", "es"),
        ("de", "de"),
        ("de-DE", "de"),
        ("fr", "fr"),
        ("fr-CA", "fr"),
        ("pt-BR", "pt-BR"),
        ("pt-br", "pt-BR"),
        ("pt_BR", "pt-BR"),
        ("pt-PT", "pt-PT"),
        ("ja", "ja"),
        ("ja-JP", "ja"),
        ("pl", "pl"),
        ("ar", "ar"),
        ("ar-EG", "ar"),
        ("he", "he"),
        ("iw", "he"),
        ("iw-IL", "he"),
        ("zh-TW", "zh-TW"),
        ("zh_tw", "zh-TW"),
        ("zh-Hant", "zh-TW"),
        ("zh-Hant-TW", "zh-TW"),
        ("zh", "zh-CN"),
        ("zh-CN", "zh-CN"),
        ("zh_cn", "zh-CN"),
        ("zh-Hans", "zh-CN"),
        ("auto", "en"),
        ("x-pseudo", "en"),
        ("", "en"),
        (None, "en"),
        (True, "en"),
        (42, "en"),
        ("en&api_key=evil", "en"),
        ("../../etc/passwd", "en"),
        ("es\r\nX-Injected: 1", "en"),
    ],
)
def test_normalize_seerr_language_maps_bcp47_and_rejects_invalid_inputs(
    raw_tag: object, expected: str
) -> None:
    normalized = seerr_service.normalize_seerr_language(raw_tag)
    assert normalized == expected
    assert re.fullmatch(r"^[a-z]{2}(?:-[A-Z]{2})?$", normalized)


def test_seerr_routes_negotiate_and_forward_language_across_all_catalog_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_calls: list[tuple[str, dict[str, object]]] = []

    class _Client:
        def __init__(self, current_config):
            assert isinstance(current_config, _Config)

        def get(self, path: str, **kwargs):
            upstream_calls.append((path, kwargs))
            if path in {"/discover/trending", "/search"}:
                return {
                    "page": 1,
                    "totalPages": 1,
                    "totalResults": 1,
                    "results": [{"id": 101, "mediaType": "movie", "title": "Duna"}],
                }
            if path == "/request":
                return {
                    "pageInfo": {"page": 1, "pages": 1, "results": 1},
                    "results": [
                        {
                            "id": 9,
                            "status": 2,
                            "media": {"mediaType": "movie", "tmdbId": 101, "status": 5},
                        }
                    ],
                }
            if path == "/movie/101":
                return {"id": 101, "mediaType": "movie", "title": "Duna"}
            raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(seerr_service, "SeerrClient", _Client)
    monkeypatch.setattr(state, "get_settings", lambda: {"locale": "ja"})

    app = create_app(testing=True)

    # 1. Explicit ?language= overrides cookie, Accept-Language, and settings.locale
    client = TestClient(app)
    client.cookies.set("relaytv_lang", "de")
    res = client.get(
        "/seerr/discover?section=trending&page=1&language=pt-br",
        headers={"Accept-Language": "fr-FR,fr;q=0.9"},
    )
    assert res.status_code == 200

    # 2. relaytv_lang cookie overrides Accept-Language and settings.locale
    client = TestClient(app)
    client.cookies.set("relaytv_lang", "he")
    res = client.get(
        "/seerr/search?query=dune&page=2",
        headers={"Accept-Language": "de-DE,de;q=0.9"},
    )
    assert res.status_code == 200

    # 3. Accept-Language quality negotiation overrides settings.locale (including es-419 -> es)
    client = TestClient(app)
    res = client.get(
        "/seerr/item/movie/101",
        headers={"Accept-Language": "en;q=0.4, es-419;q=0.9"},
    )
    assert res.status_code == 200

    # 4. settings.locale applies when no query, cookie, or Accept-Language is provided
    client = TestClient(app)
    res = client.get("/seerr/requests?take=10&skip=0&filter=all")
    assert res.status_code == 200

    assert upstream_calls == [
        ("/discover/trending", {"query": {"page": 1, "language": "pt-BR"}}),
        ("/search", {"query": {"query": "dune", "page": 2, "language": "he"}}),
        ("/movie/101", {"query": {"language": "es"}}),
        (
            "/request",
            {
                "query": {
                    "take": 10,
                    "skip": 0,
                    "filter": "all",
                    "sort": "added",
                    "sortDirection": "desc",
                }
            },
        ),
        ("/movie/101", {"query": {"language": "ja"}}),
    ]


def test_seerr_requests_metadata_cache_isolates_locales_between_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    movie_fetches: list[str] = []

    class _Client:
        def __init__(self, current_config):
            assert isinstance(current_config, _Config)

        def get(self, path: str, **kwargs):
            if path == "/request":
                return {
                    "pageInfo": {"page": 1, "pages": 1, "results": 1},
                    "results": [
                        {
                            "id": 501,
                            "status": 2,
                            "media": {"mediaType": "movie", "tmdbId": 101, "status": 5},
                        }
                    ],
                }
            if path == "/movie/101":
                query = kwargs.get("query") or {}
                lang = str(query.get("language") or "en")
                movie_fetches.append(lang)
                titles = {
                    "es": ("Duna", "/poster-es.jpg"),
                    "en": ("Dune", "/poster-en.jpg"),
                    "he": ("חולית", "/poster-he.jpg"),
                }
                title, poster = titles[lang]
                return {
                    "id": 101,
                    "mediaType": "movie",
                    "title": title,
                    "originalTitle": "Dune",
                    "releaseDate": "2021-10-22",
                    "posterPath": poster,
                }
            raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: _Config())
    monkeypatch.setattr(seerr_service, "SeerrClient", _Client)
    monkeypatch.setattr(state, "get_settings", lambda: {"locale": "auto"})

    app = create_app(testing=True)

    es_client = TestClient(app)
    es_client.cookies.set("relaytv_lang", "es")
    es_first = es_client.get("/seerr/requests")
    assert es_first.status_code == 200
    assert es_first.json()["results"][0]["title"] == "Duna"
    assert es_first.json()["results"][0]["poster_url"] == "/seerr/image/w342/poster-es.jpg"

    en_client = TestClient(app)
    en_client.cookies.set("relaytv_lang", "en")
    en_first = en_client.get("/seerr/requests")
    assert en_first.status_code == 200
    assert en_first.json()["results"][0]["title"] == "Dune"
    assert en_first.json()["results"][0]["poster_url"] == "/seerr/image/w342/poster-en.jpg"

    he_client = TestClient(app)
    he_res = he_client.get("/seerr/requests?language=he")
    assert he_res.status_code == 200
    assert he_res.json()["results"][0]["title"] == "חולית"

    # Repeat es and en calls -> both hit their own isolated cache entries without re-fetching
    es_repeat_client = TestClient(app)
    es_repeat_client.cookies.set("relaytv_lang", "es")
    assert es_repeat_client.get("/seerr/requests").json()["results"][0]["title"] == "Duna"

    en_repeat_client = TestClient(app)
    en_repeat_client.cookies.set("relaytv_lang", "en")
    assert en_repeat_client.get("/seerr/requests").json()["results"][0]["title"] == "Dune"

    assert movie_fetches == ["es", "en", "he"]


def test_malicious_language_parameters_normalize_safely_over_real_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_paths: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            observed_paths.append(self.path)
            body = json.dumps(
                {
                    "page": 1,
                    "totalPages": 1,
                    "totalResults": 1,
                    "results": [{"id": 101, "mediaType": "movie", "title": "Dune"}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        host, port = server.server_address
        config = SeerrConfig(
            enabled=True,
            server_url=f"http://{host}:{port}",
            api_key="server-secret",
            shared_requests_enabled=False,
            request_user_id=None,
        )
        monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: config)
        monkeypatch.setattr(state, "get_settings", lambda: {"locale": "es"})

        app = create_app(testing=True)
        client = TestClient(app)
        # 1. Extra query parameter injection attempt (?language=en&api_key=evil)
        r1 = client.get("/seerr/discover?section=movies&page=1&language=en&api_key=evil")
        assert r1.status_code == 200
        # 2. Encoded query-injection inside language value (?language=en%26api_key%3Devil)
        r2 = client.get(
            "/seerr/discover?section=movies&page=1&language="
            + urllib.parse.quote("en&api_key=evil", safe="")
        )
        assert r2.status_code == 200
        # 3. Path-traversal string inside language value
        r3 = client.get(
            "/seerr/discover?section=movies&page=1&language="
            + urllib.parse.quote("../../etc/passwd", safe="")
        )
        assert r3.status_code == 200
        # 4. Valid regional tag over real HTTP
        r4 = client.get("/seerr/discover?section=movies&page=1&language=zh-TW")
        assert r4.status_code == 200
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    assert observed_paths == [
        "/api/v1/discover/movies?page=1&language=en",
        "/api/v1/discover/movies?page=1&language=en",
        "/api/v1/discover/movies?page=1&language=en",
        "/api/v1/discover/movies?page=1&language=zh-TW",
    ]
    assert all("evil" not in p and "passwd" not in p for p in observed_paths)


def test_unhinted_request_metadata_cache_does_not_poison_explicit_english(monkeypatch) -> None:
    """Unhinted language=None fetches use Seerr's server default and must not poison language='en'."""
    assert seerr_service.normalize_seerr_language("zh-Hans-HK") == "zh-CN"
    seerr_service._REQUEST_METADATA_CACHE.clear()
    config = SeerrConfig(
        enabled=True,
        server_url="http://seerr.local:5055",
        api_key="server-secret",
        shared_requests_enabled=False,
        request_user_id=None,
    )
    monkeypatch.setattr(seerr_service.SeerrConfig, "current", lambda: config)

    class _FakeClient:
        def __init__(self, _cfg=None) -> None:
            self.queries: list[dict[str, object] | None] = []

        def get(self, path: str, **kwargs) -> dict:
            if path == "/request":
                return {
                    "pageInfo": {"page": 1, "pages": 1, "results": 1},
                    "results": [
                        {
                            "id": 1,
                            "status": 2,
                            "media": {"mediaType": "movie", "tmdbId": 77, "status": 5},
                        }
                    ],
                }
            query = kwargs.get("query")
            self.queries.append(dict(query) if query else None)
            if not query or "language" not in query:
                return {"id": 77, "mediaType": "movie", "title": "Der Wüstenplanet"}
            return {"id": 77, "mediaType": "movie", "title": "Dune"}

    fake = _FakeClient()
    monkeypatch.setattr(seerr_service, "SeerrClient", lambda _cfg: fake)

    unhinted = seerr_service.list_requests(take=20, skip=0, status_filter="all", language=None)
    assert unhinted["results"][0]["title"] == "Der Wüstenplanet"

    explicit_en = seerr_service.list_requests(take=20, skip=0, status_filter="all", language="en")
    assert explicit_en["results"][0]["title"] == "Dune"
    assert fake.queries == [None, {"language": "en"}]
