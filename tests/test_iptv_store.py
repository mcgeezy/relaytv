# SPDX-License-Identifier: GPL-3.0-only
"""IPTV catalog publication, reader snapshots and sparse edits on real SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import threading

import pytest

from relaytv_app.integrations import iptv_service
from relaytv_app.integrations.iptv_store import CatalogPublishRetired, IptvStore, RANK_STEP


def _channels(*names):
    return [
        {
            "channel_id": name,
            "identity_key": name,
            "name": name,
            "group_title": name,
            "stream_url": f"https://example.test/{name}",
        }
        for name in names
    ]


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    store = IptvStore(str(tmp_path / "catalog.sqlite3"))
    store.create_source(source_id="s", name="Old", kind="upload", content="private playlist")
    store.replace_catalog("s", _channels("a", "b"))
    monkeypatch.setattr(iptv_service, "store", lambda: store)
    return store


def _pause_sql(store, monkeypatch, fragment):
    entered, release = threading.Event(), threading.Event()
    connect = store._connect

    def trace(statement):
        if fragment in statement:
            entered.set()
            release.wait(10)

    def traced_connection():
        conn = connect()
        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(store, "_connect", traced_connection)
    return entered, release


def test_iptv_readers_see_committed_rows_during_refresh(catalog, monkeypatch):
    # The upserts have already run when the writer reaches source publication.
    entered, release = _pause_sql(catalog, monkeypatch, "SET last_success_at")

    def read_catalog():
        assert catalog.list_sources()[0]["channel_count"] == 2
        assert catalog.get_source("s")["channel_count"] == 2
        assert catalog.get_channel("s", "a")["active"]
        assert len(catalog.channel_identities("s")) == 2
        assert catalog.channels_due_for_check(before=1, limit=1) == []
        assert catalog.query_channels()["groups"] == ["a", "b"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(catalog.replace_catalog, "s", _channels("c"))
        try:
            assert entered.wait(3)
            pool.submit(read_catalog).result(timeout=3)
        finally:
            release.set()
        assert writer.result()["active"] == 1
    assert catalog.query_channels()["groups"] == ["c"]


def test_iptv_retirement_during_publication_rolls_back_all_edits(catalog, monkeypatch):
    before = iptv_service.status()
    entered, release = _pause_sql(catalog, monkeypatch, "SET last_success_at")
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(
            catalog.replace_catalog, "s", _channels("c"), publish_guard=lambda: not release.is_set()
        )
        try:
            assert entered.wait(3)
        finally:
            release.set()
        with pytest.raises(CatalogPublishRetired):
            writer.result()
    assert catalog.query_channels(visibility="all")["groups"] == ["a", "b"]
    assert catalog.get_channel("s", "c") is None
    assert catalog.list_sources() == before["sources"]
    assert iptv_service.status() == before


def test_iptv_count_page_and_groups_share_one_snapshot(catalog, monkeypatch):
    entered, release = _pause_sql(catalog, monkeypatch, "SELECT c.*, s.name")
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(catalog.query_channels)
        try:
            assert entered.wait(3)
            pool.submit(catalog.replace_catalog, "s", _channels("c")).result(timeout=3)
        finally:
            release.set()
        page = reader.result()
    assert page["total"] == page["count"] == 2
    assert page["groups"] == ["a", "b"]
    assert catalog.query_channels()["total"] == 1


def test_iptv_slow_status_read_cannot_repopulate_invalidated_cache(catalog, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    read = catalog.list_sources

    def paused_read():
        rows = read()
        entered.set()
        assert release.wait(5)
        return rows

    monkeypatch.setattr(catalog, "list_sources", paused_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(iptv_service.status)
        try:
            assert entered.wait(3)
            catalog.update_source("s", {"name": "New"})
        finally:
            release.set()
        assert reader.result()["sources"][0]["name"] == "Old"
    assert iptv_service.status()["sources"][0]["name"] == "New"


def test_iptv_status_tracks_only_committed_source_changes(catalog, monkeypatch):
    status = iptv_service.status
    first = status()
    assert "private playlist" not in repr(first)
    first["sources"][0]["name"] = "mutated"
    catalog.update_channel("s", "a", {"added": True})
    with pytest.raises(CatalogPublishRetired):
        catalog.replace_catalog("s", [], publish_guard=lambda: False)
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "_connect", lambda: pytest.fail("warm poll opened SQLite"))
        patch.setattr(iptv_service, "enabled", lambda: not first["enabled"])
        assert status()["sources"][0]["name"] == "Old"
        assert status()["enabled"] != first["enabled"]

    catalog.mark_refresh_attempt("s")
    assert status()["sources"][0]["last_attempt_at"]
    catalog.mark_refresh_error("s", "failed")
    assert status()["sources"][0]["last_error"] == "failed"
    catalog.mark_refresh_not_modified("s", etag="new")
    assert status()["sources"][0]["etag"] == "new"
    catalog.replace_catalog("s", _channels("a"))
    assert status()["channel_count"] == 1
    for _ in range(3):
        catalog.mark_channel_check("s", "a", available=False)
    catalog.remove_unavailable()
    assert status()["channel_count"] == 0
    catalog.delete_source("s")
    assert status()["source_count"] == 0
    catalog.create_source(source_id="next", name="Next", kind="upload")
    assert status()["sources"][0]["id"] == "next"


def test_iptv_refresh_only_retires_missing_channels(catalog, monkeypatch):
    # Equal timestamps must not prevent removal or resurrect older rows.
    monkeypatch.setattr("relaytv_app.integrations.iptv_store.time.time", lambda: 123.0)
    catalog.update_channel("s", "b", {"favorite": True, "added": True})
    with closing(sqlite3.connect(catalog.path)) as conn:
        conn.executescript("""
            CREATE TABLE retired (id TEXT);
            CREATE TRIGGER log_retired AFTER UPDATE OF active ON iptv_channels
            WHEN NEW.active = 0 BEGIN INSERT INTO retired VALUES (NEW.channel_id); END;
        """)
        catalog.replace_catalog("s", _channels("a", "b"))
        catalog.replace_catalog("s", _channels("a", "c"))
        stats = catalog.replace_catalog("s", _channels("b", "c"))
        assert stats == {"active": 2, "inserted": 0, "inactive": 1}
        assert conn.execute("SELECT id FROM retired").fetchall() == [("b",), ("a",)]
    b = catalog.get_channel("s", "b")
    assert b["active"] and b["favorite"] and b["added"]
    assert b["manual_rank"] == 2 * RANK_STEP


def test_iptv_reorder_writes_one_rank_until_gap_exhaustion(catalog):
    names = list("abcdefghijklmnop")
    catalog.replace_catalog("s", _channels(*names))
    with closing(sqlite3.connect(catalog.path)) as conn:
        conn.executescript("""
            CREATE TABLE moves (id TEXT);
            CREATE TRIGGER log_moves AFTER UPDATE OF manual_rank ON iptv_channels
            BEGIN INSERT INTO moves VALUES (NEW.channel_id); END;
        """)
        assert not catalog.reorder_channel("s", "a", before_channel_id="a")
        assert not catalog.reorder_channel("s", "missing", before_channel_id="b")
        assert not catalog.reorder_channel("s", "a", after_channel_id="missing")
        for i in range(12):
            moved = names.pop()
            names.insert(1, moved)
            assert catalog.reorder_channel("s", moved, after_channel_id="a")
            if i == 0:
                assert catalog.get_channel("s", moved)["manual_rank"] == RANK_STEP * 3 // 2
                assert conn.execute("SELECT id FROM moves").fetchall() == [(moved,)]
            page = catalog.query_channels()["items"]
            assert [row["name"] for row in page] == names
            assert len({row["manual_rank"] for row in page}) == len(names)
    assert catalog.reorder_channel("s", "b", before_channel_id="a")
    assert catalog.query_channels()["items"][0]["name"] == "b"
    assert catalog.reorder_channel("s", "b")
    assert catalog.query_channels()["items"][-1]["name"] == "b"


@pytest.mark.parametrize("rotated", ["stream_url", "user_agent", "referrer"])
def test_iptv_probe_during_refresh_cannot_hide_replacement(catalog, monkeypatch, rotated):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from relaytv_app import api_auth

    monkeypatch.setattr(api_auth, "configured_api_token", lambda: "fixture-only")
    probed = threading.Event()
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append((self.path, self.headers["User-Agent"], self.headers["Referer"]))
            self.send_response(404 if received[-1] == ("/old", "old-agent", "old-ref") else 200)
            self.end_headers()
            self.wfile.write(b"sample")
            probed.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        server = threading.Thread(target=httpd.serve_forever, args=(0.02,))
        server.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}"
            channel = dict(
                _channels("a")[0],
                stream_url=url + "/old",
                user_agent="old-agent",
                referrer="old-ref",
            )
            catalog.replace_catalog("s", [channel])
            for _ in range(2):
                before = catalog.mark_channel_check("s", "a", available=False)
            channel[rotated] = url + "/new" if rotated == "stream_url" else "new-header"
            entered, release = _pause_sql(catalog, monkeypatch, "SET last_success_at")
            with ThreadPoolExecutor(2) as pool:
                refresh = pool.submit(catalog.replace_catalog, "s", [channel])
                try:
                    assert entered.wait(3)
                    check = pool.submit(iptv_service.check_channel, "s", "a")
                    assert probed.wait(3), "WAL reader blocked on catalog publication"
                finally:
                    release.set()
                refresh.result()
                result = check.result()
            assert received == [("/old", "old-agent", "old-ref")]
            assert result["consecutive_failures"] == 2
            assert result["last_checked_at"] == before["last_checked_at"]
            assert not {"stream_url", "user_agent", "referrer", "identity_key"} & result.keys()
            assert catalog.query_channels()["total"] == 1
            assert iptv_service.check_channel("s", "a")["availability"] == "available"
        finally:
            httpd.shutdown()
            server.join(3)


def test_iptv_probe_retired_during_update_cannot_commit(catalog, monkeypatch):
    before = catalog.get_channel("s", "a")
    entered, release = _pause_sql(catalog, monkeypatch, "SET availability =")
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(
            catalog.mark_channel_check,
            "s",
            "a",
            available=False,
            publish_guard=lambda: not release.is_set(),
        )
        try:
            assert entered.wait(3)
        finally:
            release.set()
        with pytest.raises(CatalogPublishRetired):
            pending.result()
    assert catalog.get_channel("s", "a") == before


def test_iptv_probe_serializes_failure_counts_across_store_instances(catalog, monkeypatch):
    other = IptvStore(catalog.path)
    entered, release = _pause_sql(catalog, monkeypatch, "SET availability =")
    attempted = threading.Event()
    connect = other._connect

    def traced():
        conn = connect()
        conn.set_trace_callback(lambda sql: attempted.set() if "BEGIN" in sql else None)
        return conn

    monkeypatch.setattr(other, "_connect", traced)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(catalog.mark_channel_check, "s", "a", available=False)
        try:
            assert entered.wait(3)
            second = pool.submit(other.mark_channel_check, "s", "a", available=False)
            assert attempted.wait(3)
        finally:
            release.set()
        first.result()
        second.result()
    assert catalog.get_channel("s", "a")["consecutive_failures"] == 2


def test_iptv_status_invalidates_across_overlapping_database_paths(tmp_path, monkeypatch):
    a, b = str(tmp_path / "a.db"), str(tmp_path / "b.db")
    monkeypatch.setattr(iptv_service, "_STORE", None)
    monkeypatch.setattr(iptv_service, "_STORE_PATH", "")
    path = a
    monkeypatch.setattr(iptv_service, "_database_path", lambda: path)
    original = iptv_service.store()
    original.create_source(source_id="s", name="Source A", kind="upload")
    entered, release = _pause_sql(original, monkeypatch, "SET last_error =")
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(original.mark_refresh_error, "s", "failed")
        try:
            assert entered.wait(3)
            path = b
            assert iptv_service.status()["source_count"] == 0
            path = a
            replacement = iptv_service.store()
            assert replacement is not original
            assert iptv_service.status()["sources"][0]["last_error"] == ""
        finally:
            release.set()
        pending.result()
    assert replacement.list_sources()[0]["last_error"] == "failed"
    assert iptv_service.status()["sources"][0]["last_error"] == "failed"
    with monkeypatch.context() as patch:
        patch.setattr(replacement, "_connect", lambda: pytest.fail("unchanged poll opened SQLite"))
        assert iptv_service.status()["sources"][0]["last_error"] == "failed"


def test_iptv_refresh_rebases_ranks_before_appending_past_sqlite_limit(catalog):
    with closing(sqlite3.connect(catalog.path)) as conn:
        conn.execute(
            "UPDATE iptv_channels SET manual_rank = ? WHERE channel_id = 'a'",
            (2**63 - 1,),
        )
        conn.commit()
    catalog.update_channel("s", "a", {"favorite": True})
    catalog.replace_catalog("s", _channels("a", "c"))
    rows = catalog.query_channels(visibility="all")["items"]
    assert [row["name"] for row in rows] == ["b", "a", "c"]
    assert [row["manual_rank"] for row in rows] == [RANK_STEP, 2 * RANK_STEP, 3 * RANK_STEP]
    assert not rows[0]["active"] and rows[1]["favorite"]


def test_replace_catalog_counts_each_id_once_before_rank_reservation(catalog):
    # Two inserts fit, but reserving a third rank would force a renumber.
    high = 2**63 - 3 * RANK_STEP
    with closing(sqlite3.connect(catalog.path)) as conn, conn:
        conn.execute("UPDATE iptv_channels SET manual_rank=? WHERE channel_id='b'", (high,))
    rows = _channels("c", "d", "c")
    rows[-1]["name"] = "Corrected"
    stats = catalog.replace_catalog("s", rows)
    assert stats == {"inserted": 2, "active": 2, "inactive": 2}
    assert catalog.get_source("s")["channel_count"] == 2
    assert catalog.get_channel("s", "c")["name"] == "Corrected"
    assert catalog.get_channel("s", "d")["manual_rank"] == high + 2 * RANK_STEP
