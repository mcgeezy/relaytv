# SPDX-License-Identifier: GPL-3.0-only
"""Exercise Plex catalog requests against loopback servers with dummy credentials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest

from relaytv_app import state
from relaytv_app.integrations import browse_service, plex_auth, plex_service
from relaytv_app.main import create_app


@contextmanager
def _pms():
    requests = []
    entered, release = threading.Event(), threading.Event()
    server = SimpleNamespace(requests=requests, entered=entered, release=release, pause=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            requests.append((url.path, self.headers.get("X-Plex-Token")))
            entered.set()
            if server.pause:
                release.wait(5)
            if url.path == "/identity":
                container = {"machineIdentifier": "same-machine"}
            elif url.path == "/hubs":
                count = int(parse_qs(url.query).get("count", ["10"])[0])
                records = [
                    {"type": kind, "title": title, "key": f"/library/metadata/{index}"}
                    for index, (kind, title) in enumerate(
                        [("album", "Music"), ("movie", "First"), ("movie", "Second")]
                    )
                ]
                container = {
                    "Hub": [
                        {"title": "Recently Added Movies", "Metadata": records[:count]},
                        {
                            "title": "Recently Added TV",
                            "Metadata": [
                                {"type": "show", "key": "/library/metadata/8", "title": "Show"}
                            ],
                        },
                    ]
                }
            else:
                container = {}
            body = json.dumps({"MediaContainer": container}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        server.url = f"http://127.0.0.1:{httpd.server_port}"
        thread = threading.Thread(target=httpd.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server
        finally:
            release.set()
            httpd.shutdown()
            thread.join(3)


@pytest.fixture
def plex(tmp_path, monkeypatch):
    monkeypatch.delenv("RELAYTV_API_TOKEN", raising=False)
    client = TestClient(create_app(testing=True))
    monkeypatch.setattr(state, "get_settings", lambda: {"plex_enabled": True})
    monkeypatch.setattr(state, "update_settings", lambda patch: patch)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(browse_service, "load_servers_store", lambda: {"servers": []})
    monkeypatch.setattr(browse_service.jellyfin_receiver, "status", lambda: {})
    for name in ("_SERVER_METRICS", "_DEDUPED_ITEMS", "_DEDUPE_KEY_TO_ITEM_IDS"):
        monkeypatch.setattr(browse_service, name, {})
    store = plex_auth.PlexAuthStore(str(tmp_path / "auth.json"))
    manager = plex_auth.PlexAuthManager(
        store=store, client_identity=plex_auth.PlexClientIdentity("fixture")
    )
    monkeypatch.setattr(plex_auth, "auth_manager", manager)
    monkeypatch.setattr(plex_service, "catalog_service", plex_service.PlexCatalogService(manager))
    with _pms() as old, _pms() as new:
        data = store.ensure_device()
        data["account"] = {
            "id": "account",
            "auth_token": "dummy",
            "expires_at": time.time() + 604800,
        }
        data["server"] = {
            "machine_id": "same-machine",
            "server_url": old.url,
            "access_token": "dummy-old",
        }
        store.save(data)
        yield client, manager, old, new


@pytest.mark.parametrize("change", ["reselect", "disconnect", "external", "external_miss"])
def test_pending_device_lookup_cannot_publish_to_replaced_plex_selection(plex, monkeypatch, change):
    client, manager, old, new = plex
    data = manager.store.load()
    data["server"]["access_token"] = "dummy.jwt.placeholder"
    manager.store.save(data)
    entered, release = threading.Event(), threading.Event()

    def get(path, **kwargs):
        if path == "/api/v2/resources":
            return [
                {
                    "clientIdentifier": "same-machine",
                    "provides": "server",
                    "accessToken": "dummy-new",
                    "connections": [{"uri": new.url}],
                }
            ]
        assert path == "/api/v2/devices"
        entered.set()
        assert release.wait(5)
        if change in {"disconnect", "external_miss"}:
            return []
        return [{"clientIdentifier": "same-machine", "token": "dummy-upgrade"}]

    monkeypatch.setattr(manager, "_cloud", lambda *args: SimpleNamespace(get=get))
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.get, "/plex/home")
        try:
            assert entered.wait(3)
            if change == "reselect":
                response = client.post(
                    "/integrations/plex/server", json={"machine_id": "same-machine"}
                )
                assert response.status_code == 200
                assert new.requests == [("/identity", "dummy-new")]
            elif change == "disconnect":
                manager.disconnect()
            else:
                data["server"]["server_url"] = new.url
                plex_auth.PlexAuthStore(manager.store.path).save(data)
        finally:
            release.set()
        result = pending.result(timeout=3)
    assert not old.requests
    assert manager._unupgradable_server is None
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "plex_credentials_changed"
    assert "dummy" not in result.text
    if change.startswith("external"):
        assert manager.store.load()["server"] == data["server"]
    if change == "reselect":
        assert client.get("/plex/home").status_code == 200
        assert new.requests[-1] == ("/hubs", "dummy-new")
        assert not old.requests


@pytest.mark.parametrize("phase", ["construction", "response"])
def test_external_plex_replacement_invalidates_same_machine_session(plex, monkeypatch, phase):
    client, manager, old, new = plex
    factory = manager._client_factory

    def create(url, token):
        instance = factory(url, token)
        if phase == "construction":
            old.entered.set()
            assert old.release.wait(5)
        return instance

    monkeypatch.setattr(manager, "_client_factory", create)
    old.pause = phase == "response"
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.get, "/plex/home")
        try:
            assert old.entered.wait(3)
            data = manager.store.load()
            data["server"].update(server_url=new.url, access_token="dummy-new")
            plex_auth.PlexAuthStore(manager.store.path).save(data)
        finally:
            old.release.set()
        result = pending.result(timeout=3)
    assert old.requests == ([] if phase == "construction" else [("/hubs", "dummy-old")])
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "plex_credentials_changed"
    assert client.get("/plex/home").status_code == 200
    assert new.requests == [("/hubs", "dummy-new")]


@pytest.mark.parametrize("operation", ["refresh", "select"])
def test_external_plex_replacement_during_cloud_io_wins(plex, monkeypatch, operation):
    client, manager, old, new = plex
    entered, release = threading.Event(), threading.Event()
    if operation == "refresh":
        data = manager.store.load()
        data["account"]["expires_at"] = 1
        manager.store.save(data)

    def get(path, **kwargs):
        if path == "/api/v2/user":
            return {"id": "account"}
        entered.set()
        assert release.wait(5)
        if path == "/api/v2/auth/nonce":
            return {"nonce": "dummy"}
        assert path == "/api/v2/resources"
        return [
            {
                "clientIdentifier": "same-machine",
                "provides": "server",
                "accessToken": "dummy-resource",
                "connections": [{"uri": old.url}],
            }
        ]

    cloud = SimpleNamespace(get=get, post=lambda *a, **kw: {"auth_token": "rotated"})
    monkeypatch.setattr(manager, "_cloud", lambda *args: cloud)
    with ThreadPoolExecutor(1) as pool:
        if operation == "refresh":
            pending = pool.submit(client.get, "/plex/home")
        else:
            pending = pool.submit(
                client.post, "/integrations/plex/server", json={"machine_id": "same-machine"}
            )
        try:
            assert entered.wait(3)
            data = manager.store.load()
            data["server"].update(server_url=new.url, access_token="dummy-new")
            plex_auth.PlexAuthStore(manager.store.path).save(data)
        finally:
            release.set()
        result = pending.result(timeout=3)
    assert not old.requests and not new.requests
    assert result.status_code == 409
    assert manager.store.load() == data


@pytest.mark.parametrize("route", ["/plex/home", "/browse/home"])
@pytest.mark.parametrize("limit", [1, 2])
def test_home_limit_applies_to_eligible_plex_items(plex, route, limit):
    client, _, old, _ = plex
    response = client.get(route, params={"limit": limit})
    assert response.status_code == 200
    rows = response.json()["rows"]
    assert ("/hubs", "dummy-old") in old.requests
    movies = next((row["items"] for row in rows if row["title"] == "Recently Added Movies"), [])
    assert [item["title"] for item in movies] == ["First", "Second"][:limit]


def test_plex_external_unlink_while_serializing_upgrade_wins(plex, monkeypatch):
    client, manager, old, _ = plex
    payload = manager.store.load()
    payload["server"]["access_token"] = "dummy.jwt.placeholder"
    manager.store.save(payload)
    monkeypatch.setattr(manager, "_server_device_token", lambda *_: "dummy-upgrade")
    entered, release = threading.Event(), threading.Event()
    dump = json.dump

    def paused_dump(obj, *args, **kwargs):
        if isinstance(obj, dict) and obj.get("server", {}).get("access_token") == "dummy-upgrade":
            entered.set()
            assert release.wait(5)
        return dump(obj, *args, **kwargs)

    monkeypatch.setattr(json, "dump", paused_dump)
    other = plex_auth.PlexAuthStore(manager.store.path)
    with ThreadPoolExecutor(2) as pool:
        request = pool.submit(client.get, "/plex/home")
        try:
            assert entered.wait(3)
            unlinked = other.load()
            unlinked.update(account={}, server={})
            pool.submit(other.save, unlinked).result(timeout=3)
            assert other.load() == unlinked
        finally:
            release.set()
        result = request.result(timeout=3)
    assert not old.requests
    assert manager.store.load() == unlinked
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "plex_credentials_changed"
    assert not list(Path(manager.store.path).parent.glob(".auth.json.*.tmp"))


def test_plex_conditional_writers_cannot_both_publish_the_same_snapshot(plex, monkeypatch):
    _, manager, _, _ = plex
    other = plex_auth.PlexAuthStore(manager.store.path)
    first, signature = manager.store.snapshot()
    second = other.load()
    first["server"]["access_token"] = "first"
    second["server"]["access_token"] = "second"
    replacing, staged, release = threading.Event(), threading.Event(), threading.Event()
    replace = os.replace
    dump = json.dump

    def paused_replace(src, dst):
        if str(dst) == manager.store.path and not replacing.is_set():
            replacing.set()
            assert release.wait(5)
        return replace(src, dst)

    def staged_dump(obj, *args, **kwargs):
        dump(obj, *args, **kwargs)
        if obj == second:
            staged.set()

    monkeypatch.setattr(os, "replace", paused_replace)
    monkeypatch.setattr(json, "dump", staged_dump)
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(manager.store.save_if_current, first, signature)
        try:
            assert replacing.wait(3)
            two = pool.submit(other.save_if_current, second, signature)
            assert staged.wait(3)
            with pytest.raises(TimeoutError):
                two.result(timeout=0.2)
        finally:
            release.set()
        one.result(timeout=3)
        with pytest.raises(plex_auth.PlexAuthError) as error:
            two.result(timeout=3)
    assert error.value.code == "plex_credentials_changed"
    assert other.load() == first


@pytest.mark.parametrize("phase", ["construction", "response"])
@pytest.mark.parametrize("change", ["disconnect", "external"])
def test_plex_identity_probe_rejects_changed_selection(plex, monkeypatch, phase, change):
    client, manager, old, new = plex
    factory = manager._client_factory

    def create(url, token):
        instance = factory(url, token)
        if phase == "construction" and url == old.url:
            old.entered.set()
            assert old.release.wait(5)
        return instance

    monkeypatch.setattr(manager, "_client_factory", create)
    old.pause = phase == "response"
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(client.post, "/integrations/plex/test")
        try:
            assert old.entered.wait(3)
            if change == "disconnect":
                unlink = pool.submit(client.post, "/integrations/plex/disconnect")
                assert unlink.result(timeout=3).status_code == 200
            else:
                data = manager.store.load()
                data["server"].update(server_url=new.url, access_token="dummy-new")
                plex_auth.PlexAuthStore(manager.store.path).save(data)
        finally:
            old.release.set()
        result = pending.result(timeout=3)
    assert old.requests == ([] if phase == "construction" else [("/identity", "dummy-old")])
    assert not new.requests
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "plex_credentials_changed"
    assert manager.status()["last_server_test"] is None
    if change == "external":
        assert client.post("/integrations/plex/test").json()["reachable"] is True
        assert new.requests == [("/identity", "dummy-new")]


@pytest.mark.parametrize("unlink", [False, True])
def test_plex_parallel_home_requests_share_only_the_same_upgrade(plex, monkeypatch, unlink):
    client, manager, old, _ = plex
    payload = manager.store.load()
    payload["server"]["access_token"] = "dummy.jwt.placeholder"
    manager.store.save(payload)
    entered, joined, release = threading.Event(), threading.Event(), threading.Event()
    lookups = []
    upgrade = manager._upgrade_selected_server_token

    def observed(**kwargs):
        if entered.is_set():
            joined.set()
        return upgrade(**kwargs)

    def lookup(account, machine):
        lookups.append(machine)
        entered.set()
        assert release.wait(5)
        return "dummy-upgrade"

    monkeypatch.setattr(manager, "_upgrade_selected_server_token", observed)
    monkeypatch.setattr(manager, "_server_device_token", lookup)
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(client.get, "/plex/home")
        try:
            assert entered.wait(3)
            second = pool.submit(client.get, "/plex/home")
            assert joined.wait(3)
            if unlink:
                pool.submit(manager.disconnect).result(timeout=3)
        finally:
            release.set()
        results = [future.result(timeout=3) for future in (first, second)]
    if unlink:
        assert not old.requests
        assert [r.status_code for r in results] == [409, 409]
        assert manager.store.load()["account"] == {}
    else:
        assert [r.status_code for r in results] == [200, 200]
        assert old.requests == [("/hubs", "dummy-upgrade")] * 2
    assert lookups == ["same-machine"]


def test_plex_late_upgrade_waiter_rejects_replaced_successor(plex, monkeypatch):
    client, manager, old, new = plex
    payload = manager.store.load()
    payload["server"]["access_token"] = "dummy.jwt.placeholder"
    manager.store.save(payload)
    entered, release = threading.Event(), threading.Event()
    upgrade = manager._upgrade_selected_server_token

    def paused(**kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return upgrade(**kwargs)

    monkeypatch.setattr(manager, "_upgrade_selected_server_token", paused)
    monkeypatch.setattr(manager, "_server_device_token", lambda *_: "dummy-upgrade")
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.get, "/plex/home")
        try:
            assert entered.wait(3)
            assert client.get("/plex/home").status_code == 200
            assert old.requests == [("/hubs", "dummy-upgrade")]
            payload["server"].update(server_url=new.url, access_token="dummy-new")
            plex_auth.PlexAuthStore(manager.store.path).save(payload)
        finally:
            release.set()
        result = pending.result(timeout=3)
    assert result.status_code == 409
    assert old.requests == [("/hubs", "dummy-upgrade")]
    assert not new.requests
