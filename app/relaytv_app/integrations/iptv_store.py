# SPDX-License-Identifier: GPL-3.0-only
"""SQLite persistence for the IPTV catalog.

This store owns versioned catalog state. It intentionally stays separate from
``state.py`` because playlist refreshes can touch tens of thousands of rows and
must not rewrite or lock playback queue/session JSON.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary


SCHEMA_VERSION = 1
RANK_STEP = 1024


class CatalogPublishRetired(RuntimeError):
    """Raised to roll back a catalog write owned by a retired worker."""


class SourceRevisionMismatch(RuntimeError):
    """Raised to roll back a refresh write targeting an obsolete source revision."""


class _SourceRevision:
    """Shared by live stores for one database, including retiring workers."""

    def __init__(self) -> None:
        self.value = 0


_STATUS_LOCK = threading.Lock()
_SOURCE_REVISIONS: WeakValueDictionary[str, _SourceRevision] = WeakValueDictionary()


class IptvStore:
    def __init__(self, path: str) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        database = os.path.realpath(self.path)
        with _STATUS_LOCK:
            self._source_revision = _SOURCE_REVISIONS.setdefault(database, _SourceRevision())
        self._status_sources: tuple[int, list[dict[str, object]]] | None = None
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 15000")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        # Pin one WAL snapshot across count, page and group queries. Closing
        # releases the snapshot even if a query fails.
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def _transaction(self, *, changes_sources: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
                if changes_sources and conn.total_changes:
                    with _STATUS_LOCK:
                        self._source_revision.value += 1
                        self._status_sources = None
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def _initialize(self) -> None:
        with self._lock:
            parent = Path(self.path).parent
            parent.mkdir(parents=True, exist_ok=True)
            if self.path != ":memory:" and not self.path.startswith("file:"):
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                    os.close(fd)
                except OSError:
                    pass
            with self._transaction() as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS iptv_schema (
                        version INTEGER NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS iptv_sources (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'url',
                        location TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL DEFAULT '',
                        preset_id TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        refresh_interval_sec INTEGER NOT NULL DEFAULT 21600,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_attempt_at REAL,
                        last_success_at REAL,
                        etag TEXT NOT NULL DEFAULT '',
                        last_modified TEXT NOT NULL DEFAULT '',
                        last_error TEXT NOT NULL DEFAULT '',
                        channel_count INTEGER NOT NULL DEFAULT 0,
                        config_revision INTEGER NOT NULL DEFAULT 1
                    );

                    CREATE TABLE IF NOT EXISTS iptv_channels (
                        source_id TEXT NOT NULL,
                        channel_id TEXT NOT NULL,
                        identity_key TEXT NOT NULL,
                        tvg_id TEXT NOT NULL DEFAULT '',
                        tvg_name TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL,
                        group_title TEXT NOT NULL DEFAULT '',
                        logo_url TEXT NOT NULL DEFAULT '',
                        stream_url TEXT NOT NULL,
                        user_agent TEXT NOT NULL DEFAULT '',
                        referrer TEXT NOT NULL DEFAULT '',
                        upstream_index INTEGER NOT NULL,
                        manual_rank INTEGER NOT NULL,
                        hidden INTEGER NOT NULL DEFAULT 0,
                        favorite INTEGER NOT NULL DEFAULT 0,
                        added INTEGER NOT NULL DEFAULT 0,
                        active INTEGER NOT NULL DEFAULT 1,
                        availability TEXT NOT NULL DEFAULT 'unknown',
                        consecutive_failures INTEGER NOT NULL DEFAULT 0,
                        last_checked_at REAL,
                        last_available_at REAL,
                        first_seen_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL,
                        PRIMARY KEY (source_id, channel_id),
                        FOREIGN KEY (source_id) REFERENCES iptv_sources(id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_iptv_channels_source_rank
                        ON iptv_channels(source_id, manual_rank);
                    CREATE INDEX IF NOT EXISTS idx_iptv_channels_source_upstream
                        ON iptv_channels(source_id, upstream_index);
                    CREATE INDEX IF NOT EXISTS idx_iptv_channels_source_name
                        ON iptv_channels(source_id, name COLLATE NOCASE);
                    CREATE INDEX IF NOT EXISTS idx_iptv_channels_source_group
                        ON iptv_channels(source_id, group_title COLLATE NOCASE);
                    CREATE INDEX IF NOT EXISTS idx_iptv_channels_visibility
                        ON iptv_channels(source_id, active, hidden, favorite, availability);
                    """
                )
                # Backward-compatible column adds for tables created before
                # later fields existed; ALTER any pre-existing table in place.
                source_cols = {
                    r["name"] for r in conn.execute("PRAGMA table_info(iptv_sources)").fetchall()
                }
                if "config_revision" not in source_cols:
                    conn.execute(
                        "ALTER TABLE iptv_sources ADD COLUMN config_revision INTEGER NOT NULL DEFAULT 1"
                    )
                channel_cols = {
                    r["name"] for r in conn.execute("PRAGMA table_info(iptv_channels)").fetchall()
                }
                if "added" not in channel_cols:
                    conn.execute(
                        "ALTER TABLE iptv_channels ADD COLUMN added INTEGER NOT NULL DEFAULT 0"
                    )
                row = conn.execute("SELECT version FROM iptv_schema LIMIT 1").fetchone()
                if row is None:
                    conn.execute("INSERT INTO iptv_schema(version) VALUES (?)", (SCHEMA_VERSION,))
                elif int(row["version"]) != SCHEMA_VERSION:
                    raise RuntimeError(f"unsupported IPTV schema version {row['version']}")
                # An older table may not have had "added" until the migration above.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_iptv_added "
                    "ON iptv_channels(source_id, manual_rank, channel_id) WHERE added = 1"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_iptv_active_favorites "
                    "ON iptv_channels("
                    "CASE availability WHEN 'suspect' THEN 0 WHEN 'unavailable' THEN 1 ELSE 2 END, "
                    "COALESCE(last_checked_at, 0), source_id, manual_rank) "
                    "WHERE favorite = 1 AND active = 1"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_iptv_active_groups "
                    "ON iptv_channels(source_id, group_title COLLATE NOCASE, active) "
                    "WHERE active = 1 AND group_title != ''"
                )
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    @staticmethod
    def _source_public(row: sqlite3.Row | dict) -> dict[str, object]:
        data = dict(row)
        location = str(data.pop("location", "") or "")
        data.pop("content", None)
        data.pop("config_revision", None)
        host = ""
        if location:
            try:
                host = str(urlsplit(location).hostname or "")
            except Exception:
                host = ""
        data["location_configured"] = bool(location or data.get("kind") == "upload")
        data["location_host"] = host
        data["enabled"] = bool(data.get("enabled"))
        return data

    @staticmethod
    def _channel_public(row: sqlite3.Row | dict) -> dict[str, object]:
        data = dict(row)
        data.pop("stream_url", None)
        data.pop("user_agent", None)
        data.pop("referrer", None)
        data.pop("identity_key", None)
        for key in ("hidden", "favorite", "added", "active"):
            data[key] = bool(data.get(key))
        return data

    def create_source(
        self,
        *,
        source_id: str,
        name: str,
        kind: str,
        location: str = "",
        content: str = "",
        preset_id: str = "",
        refresh_interval_sec: int = 21600,
    ) -> dict[str, object]:
        now = time.time()
        with self._transaction(changes_sources=True) as conn:
            conn.execute(
                """
                INSERT INTO iptv_sources(
                    id, name, kind, location, content, preset_id, enabled,
                    refresh_interval_sec, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    source_id,
                    name,
                    kind,
                    location,
                    content,
                    preset_id,
                    refresh_interval_sec,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
        assert row is not None
        return self._source_public(row)

    def list_sources(self) -> list[dict[str, object]]:
        # Omit potentially large pasted content that _source_public discards.
        with self._read() as conn:
            rows = conn.execute(
                "SELECT id, name, kind, location, preset_id, enabled, "
                "refresh_interval_sec, created_at, updated_at, last_attempt_at, "
                "last_success_at, etag, last_modified, last_error, channel_count "
                "FROM iptv_sources ORDER BY name COLLATE NOCASE, created_at"
            ).fetchall()
        return [self._source_public(row) for row in rows]

    def status_sources(self) -> list[dict[str, object]]:
        """Cache only redacted, flat source rows for this store's status polls."""
        with _STATUS_LOCK:
            revision = self._source_revision.value
            cached = self._status_sources
        if cached is not None and cached[0] == revision:
            sources = cached[1]
        else:
            sources = self.list_sources()
            with _STATUS_LOCK:
                # An overlapping store can commit while the snapshot is being read.
                if revision == self._source_revision.value:
                    self._status_sources = (revision, sources)
        return [dict(source) for source in sources]

    def get_source(self, source_id: str, *, redacted: bool = False) -> dict[str, object] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            return None
        return self._source_public(row) if redacted else dict(row)

    _FETCH_CONFIG_FIELDS = frozenset({"kind", "location", "content", "etag", "last_modified"})

    def update_source(self, source_id: str, patch: dict[str, object]) -> dict[str, object] | None:
        allowed = {
            "name",
            "kind",
            "enabled",
            "location",
            "content",
            "etag",
            "last_modified",
            "last_attempt_at",
            "last_error",
            "refresh_interval_sec",
        }
        fields = {key: value for key, value in patch.items() if key in allowed}
        if not fields:
            return self.get_source(source_id, redacted=True)
        now = time.time()
        with self._transaction(changes_sources=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT enabled FROM iptv_sources WHERE id = ?",
                (source_id,),
            ).fetchone()
            if existing is None:
                return None
            enabled_changed = "enabled" in fields and int(bool(existing["enabled"])) != int(
                bool(fields["enabled"])
            )
            bump_revision = enabled_changed or any(
                key in self._FETCH_CONFIG_FIELDS for key in fields
            )
            set_clauses = [f"{key} = ?" for key in fields]
            values: list[object] = list(fields.values())
            set_clauses.append("updated_at = ?")
            values.append(now)
            if bump_revision:
                set_clauses.append("config_revision = config_revision + 1")
            values.append(source_id)
            cur = conn.execute(
                f"UPDATE iptv_sources SET {', '.join(set_clauses)} WHERE id = ?",  # noqa: S608
                values,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
        assert row is not None
        return self._source_public(row)

    def delete_source(self, source_id: str) -> bool:
        with self._transaction(changes_sources=True) as conn:
            cur = conn.execute("DELETE FROM iptv_sources WHERE id = ?", (source_id,))
            return cur.rowcount > 0

    def mark_refresh_attempt(
        self,
        source_id: str,
        *,
        expected_revision: int | None = None,
        publish_guard: Callable[[], bool] | None = None,
    ) -> None:
        with self._transaction(changes_sources=True) as conn:
            # The caller's first ownership check happens before it can wait on
            # this store lock. Re-check at the actual publication boundary so
            # a worker retired during that wait cannot advance the schedule or
            # clear the live source's error.
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            conn.execute("BEGIN IMMEDIATE")
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            if expected_revision is not None:
                cur = conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_attempt_at = ?, last_error = ''
                    WHERE id = ? AND config_revision = ?
                    """,
                    (time.time(), source_id, int(expected_revision)),
                )
                if cur.rowcount != 1:
                    raise SourceRevisionMismatch(source_id)
            else:
                conn.execute(
                    "UPDATE iptv_sources SET last_attempt_at = ?, last_error = '' WHERE id = ?",
                    (time.time(), source_id),
                )
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)

    def mark_refresh_not_modified(
        self,
        source_id: str,
        *,
        etag: str = "",
        last_modified: str = "",
        expected_revision: int | None = None,
        publish_guard: Callable[[], bool] | None = None,
    ) -> None:
        now = time.time()
        with self._transaction(changes_sources=True) as conn:
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            conn.execute("BEGIN IMMEDIATE")
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            if expected_revision is not None:
                cur = conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_success_at = ?, last_error = '', etag = ?,
                        last_modified = ?, updated_at = ?
                    WHERE id = ? AND config_revision = ?
                    """,
                    (now, etag, last_modified, now, source_id, int(expected_revision)),
                )
                if cur.rowcount != 1:
                    raise SourceRevisionMismatch(source_id)
            else:
                conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_success_at = ?, last_error = '', etag = ?,
                        last_modified = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, etag, last_modified, now, source_id),
                )
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)

    def mark_refresh_error(
        self,
        source_id: str,
        error: str,
        *,
        expected_revision: int | None = None,
        publish_guard: Callable[[], bool] | None = None,
    ) -> None:
        now = time.time()
        with self._transaction(changes_sources=True) as conn:
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            conn.execute("BEGIN IMMEDIATE")
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)
            if expected_revision is not None:
                cur = conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_error = ?, updated_at = ?
                    WHERE id = ? AND config_revision = ?
                    """,
                    (str(error or "")[:1000], now, source_id, int(expected_revision)),
                )
                if cur.rowcount != 1:
                    raise SourceRevisionMismatch(source_id)
            else:
                conn.execute(
                    "UPDATE iptv_sources SET last_error = ?, updated_at = ? WHERE id = ?",
                    (str(error or "")[:1000], now, source_id),
                )
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)

    def replace_catalog(
        self,
        source_id: str,
        channels: list[dict[str, object]],
        *,
        etag: str = "",
        last_modified: str = "",
        expected_revision: int | None = None,
        publish_guard: Callable[[], bool] | None = None,
    ) -> dict[str, int]:
        def _require_publishable() -> None:
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)

        # Keep first insertion order for ranks and the last upsert's metadata.
        channels = list({entry["channel_id"]: entry for entry in channels}.values())
        now = time.time()
        with self._transaction(changes_sources=True) as conn:
            _require_publishable()
            conn.execute("BEGIN IMMEDIATE")
            _require_publishable()
            if expected_revision is not None:
                source_row = conn.execute(
                    "SELECT config_revision FROM iptv_sources WHERE id = ?",
                    (source_id,),
                ).fetchone()
                if source_row is None or int(source_row["config_revision"]) != int(
                    expected_revision
                ):
                    raise SourceRevisionMismatch(source_id)
            existing_ranks = {}
            missing = set()
            for row in conn.execute(
                "SELECT channel_id, manual_rank, active FROM iptv_channels WHERE source_id = ?",
                (source_id,),
            ):
                existing_ranks[row["channel_id"]] = row["manual_rank"]
                if row["active"]:
                    missing.add(row["channel_id"])
            next_rank = max(existing_ranks.values(), default=0)
            if next_rank + len(channels) * RANK_STEP >= 2**63:
                # Reserve space for the entire batch before building its upserts.
                # Match the manual sort, including ties and inactive channels.
                ordered = sorted(existing_ranks, key=lambda key: (existing_ranks[key], key))
                self._renumber(conn, source_id, ordered)
                existing_ranks = {key: i * RANK_STEP for i, key in enumerate(ordered, 1)}
                next_rank = len(ordered) * RANK_STEP
            inserted = 0
            params = []

            for entry in channels:
                _require_publishable()
                channel_id = entry["channel_id"]
                missing.discard(channel_id)
                if channel_id not in existing_ranks:
                    next_rank += RANK_STEP
                    rank = next_rank
                    inserted += 1
                    existing_ranks[channel_id] = rank
                else:
                    rank = int(existing_ranks[channel_id])

                params.append(
                    (
                        source_id,
                        entry["channel_id"],
                        entry["identity_key"],
                        entry.get("tvg_id", ""),
                        entry.get("tvg_name", ""),
                        entry["name"],
                        entry.get("group_title", ""),
                        entry.get("logo_url", ""),
                        entry["stream_url"],
                        entry.get("user_agent", ""),
                        entry.get("referrer", ""),
                        int(entry.get("upstream_index", 0)),
                        rank,
                        now,
                        now,
                    )
                )

            if params:
                conn.executemany(
                    """
                    INSERT INTO iptv_channels(
                        source_id, channel_id, identity_key, tvg_id, tvg_name,
                        name, group_title, logo_url, stream_url, user_agent,
                        referrer, upstream_index, manual_rank, active,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(source_id, channel_id) DO UPDATE SET
                        identity_key = excluded.identity_key,
                        tvg_id = excluded.tvg_id,
                        tvg_name = excluded.tvg_name,
                        name = excluded.name,
                        group_title = excluded.group_title,
                        logo_url = excluded.logo_url,
                        stream_url = excluded.stream_url,
                        user_agent = excluded.user_agent,
                        referrer = excluded.referrer,
                        upstream_index = excluded.upstream_index,
                        active = 1,
                        last_seen_at = excluded.last_seen_at
                    """,
                    params,
                )

            if missing:
                _require_publishable()
                conn.executemany(
                    "UPDATE iptv_channels SET active = 0 WHERE source_id = ? AND channel_id = ?",
                    ((source_id, channel_id) for channel_id in missing),
                )
            count = len(channels)
            _require_publishable()
            if expected_revision is not None:
                cur = conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_success_at = ?, last_error = '', etag = ?,
                        last_modified = ?, channel_count = ?, updated_at = ?
                    WHERE id = ? AND config_revision = ?
                    """,
                    (now, etag, last_modified, count, now, source_id, int(expected_revision)),
                )
                if cur.rowcount != 1:
                    raise SourceRevisionMismatch(source_id)
            else:
                conn.execute(
                    """
                    UPDATE iptv_sources
                    SET last_success_at = ?, last_error = '', etag = ?,
                        last_modified = ?, channel_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, etag, last_modified, count, now, source_id),
                )
            _require_publishable()
        return {
            "active": count,
            "inserted": inserted,
            "inactive": len(missing),
        }

    def query_channels(
        self,
        *,
        source_id: str = "",
        query: str = "",
        group: str = "",
        visibility: str = "visible",
        include_unavailable: bool = False,
        favorites_only: bool = False,
        added_only: bool = False,
        availability: str = "",
        sort: str = "manual",
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, object]:
        clauses: list[str] = []
        args: list[object] = []
        if source_id:
            clauses.append("c.source_id = ?")
            args.append(source_id)
        if query:
            clauses.append("(c.name LIKE ? ESCAPE '\\' OR c.group_title LIKE ? ESCAPE '\\')")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.extend([f"%{escaped}%", f"%{escaped}%"])
        if group:
            clauses.append("c.group_title = ?")
            args.append(group)
        if visibility == "hidden":
            clauses.append("c.hidden = 1")
        elif visibility == "all":
            pass
        else:
            clauses.extend(["c.hidden = 0", "c.active = 1"])
            if not include_unavailable:
                clauses.append("c.availability != 'unavailable'")
        if favorites_only:
            clauses.append("c.favorite = 1")
        if added_only:
            clauses.append("c.added = 1")
        else:
            # Discovery/browse queries exclude disabled sources; My Channels
            # (added_only) intentionally keeps added entries from disabled or
            # inactive sources so they can be retried or removed.
            clauses.append("c.source_id IN (SELECT id FROM iptv_sources WHERE enabled = 1)")
        if availability:
            clauses.append("c.availability = ?")
            args.append(availability)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        order_by = {
            "name": "c.name COLLATE NOCASE, c.channel_id",
            "group": "c.group_title COLLATE NOCASE, c.name COLLATE NOCASE, c.channel_id",
            "playlist": "c.source_id, c.upstream_index, c.channel_id",
            "manual": "c.source_id, c.manual_rank, c.channel_id",
        }.get(sort, "c.source_id, c.manual_rank, c.channel_id")
        with self._read() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS n FROM iptv_channels c{where}",  # noqa: S608
                args,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT c.*, s.name AS source_name
                FROM iptv_channels c
                JOIN iptv_sources s ON s.id = c.source_id
                {where}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,  # noqa: S608
                [*args, limit, offset],
            ).fetchall()
            groups = conn.execute(
                """
                SELECT DISTINCT group_title FROM iptv_channels
                WHERE (? = '' OR source_id = ?) AND active = 1 AND group_title != ''
                  AND source_id IN (SELECT id FROM iptv_sources WHERE enabled = 1)
                ORDER BY group_title COLLATE NOCASE
                """,
                (source_id, source_id),
            ).fetchall()
        total = int(total_row["n"] if total_row else 0)
        return {
            "items": [self._channel_public(row) for row in rows],
            "count": len(rows),
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(rows)) < total,
            "groups": [str(row["group_title"]) for row in groups],
        }

    def get_channel(
        self, source_id: str, channel_id: str, *, redacted: bool = False
    ) -> dict[str, object] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM iptv_channels WHERE source_id = ? AND channel_id = ?",
                (source_id, channel_id),
            ).fetchone()
        if row is None:
            return None
        return self._channel_public(row) if redacted else dict(row)

    def update_channel(
        self, source_id: str, channel_id: str, patch: dict[str, object]
    ) -> dict[str, object] | None:
        fields: dict[str, object] = {}
        if "hidden" in patch:
            fields["hidden"] = 1 if bool(patch["hidden"]) else 0
        if "favorite" in patch:
            fields["favorite"] = 1 if bool(patch["favorite"]) else 0
        if "added" in patch:
            fields["added"] = 1 if bool(patch["added"]) else 0
        if not fields:
            return self.get_channel(source_id, channel_id, redacted=True)
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._transaction() as conn:
            cur = conn.execute(
                f"UPDATE iptv_channels SET {assignments} WHERE source_id = ? AND channel_id = ?",  # noqa: S608
                [*fields.values(), source_id, channel_id],
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute(
                "SELECT * FROM iptv_channels WHERE source_id = ? AND channel_id = ?",
                (source_id, channel_id),
            ).fetchone()
        assert row is not None
        return self._channel_public(row)

    def set_group_hidden(self, source_id: str, group: str, hidden: bool) -> int:
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE iptv_channels SET hidden = ? WHERE source_id = ? AND group_title = ?",
                (1 if hidden else 0, source_id, group),
            )
            return int(cur.rowcount)

    def channels_due_for_check(self, *, before: float, limit: int) -> list[dict[str, object]]:
        """Return internal favorite channels due for a bounded availability check."""
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT c.* FROM iptv_channels c
                JOIN iptv_sources s ON s.id = c.source_id
                WHERE c.active = 1 AND c.favorite = 1 AND s.enabled = 1
                  AND (c.last_checked_at IS NULL OR c.last_checked_at < ?)
                ORDER BY
                  CASE c.availability WHEN 'suspect' THEN 0 WHEN 'unavailable' THEN 1 ELSE 2 END,
                  COALESCE(c.last_checked_at, 0), c.source_id, c.manual_rank
                LIMIT ?
                """,
                (before, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def channel_identities(self, source_id: str) -> list[dict[str, object]]:
        """Existing identity rows for a source, for identity reconciliation."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT identity_key, tvg_name, name, group_title, active "
                "FROM iptv_channels WHERE source_id = ?",
                (source_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def remove_unavailable(self, *, source_id: str = "") -> int:
        """Physically remove explicitly selected inactive/unavailable entries."""
        clauses = ["(active = 0 OR availability = 'unavailable')"]
        args: list[object] = []
        if source_id:
            clauses.append("source_id = ?")
            args.append(source_id)
        with self._transaction(changes_sources=True) as conn:
            cur = conn.execute(
                f"DELETE FROM iptv_channels WHERE {' AND '.join(clauses)}",  # noqa: S608
                args,
            )
            removed = int(cur.rowcount)
            if removed:
                # Keep iptv_sources.channel_count (active total) consistent so
                # status and the Sources UI do not report a stale total.
                if source_id:
                    conn.execute(
                        "UPDATE iptv_sources SET channel_count = "
                        "(SELECT COUNT(*) FROM iptv_channels WHERE source_id = ? AND active = 1) "
                        "WHERE id = ?",
                        (source_id, source_id),
                    )
                else:
                    conn.execute(
                        "UPDATE iptv_sources SET channel_count = "
                        "(SELECT COUNT(*) FROM iptv_channels WHERE source_id = iptv_sources.id AND active = 1)"
                    )
            return removed

    @staticmethod
    def _renumber(conn: sqlite3.Connection, source_id: str, ordered: list[str]) -> None:
        conn.executemany(
            "UPDATE iptv_channels SET manual_rank = ? WHERE source_id = ? AND channel_id = ?",
            ((idx * RANK_STEP, source_id, item) for idx, item in enumerate(ordered, 1)),
        )

    def reorder_channel(
        self,
        source_id: str,
        channel_id: str,
        *,
        before_channel_id: str = "",
        after_channel_id: str = "",
    ) -> bool:
        with self._transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            anchor = before_channel_id or after_channel_id
            if (anchor and anchor == channel_id) or not conn.execute(
                "SELECT 1 FROM iptv_channels WHERE source_id = ? AND channel_id = ?",
                (source_id, channel_id),
            ).fetchone():
                return False

            if anchor:
                row = conn.execute(
                    "SELECT manual_rank FROM iptv_channels WHERE source_id = ? AND channel_id = ?",
                    (source_id, anchor),
                ).fetchone()
                if row is None:
                    return False
                rank = row["manual_rank"]
                comparison, direction = ("<", "DESC") if before_channel_id else (">", "ASC")
                neighbor = conn.execute(
                    f"""
                    SELECT manual_rank FROM iptv_channels
                    WHERE source_id = ? AND (manual_rank, channel_id) {comparison} (?, ?)
                      AND channel_id != ?
                    ORDER BY manual_rank {direction}, channel_id {direction} LIMIT 1
                    """,  # noqa: S608
                    (source_id, rank, anchor, channel_id),
                ).fetchone()
                if neighbor is None:
                    new_rank = rank - RANK_STEP if before_channel_id else rank + RANK_STEP
                elif abs(neighbor["manual_rank"] - rank) > 1:
                    new_rank = (rank + neighbor["manual_rank"]) // 2
                else:
                    new_rank = None
            else:
                last = conn.execute(
                    "SELECT MAX(manual_rank) FROM iptv_channels WHERE source_id = ? AND channel_id != ?",
                    (source_id, channel_id),
                ).fetchone()
                new_rank = (last[0] or 0) + RANK_STEP

            if new_rank is not None and -(2**63) <= new_rank < 2**63:
                conn.execute(
                    "UPDATE iptv_channels SET manual_rank = ? WHERE source_id = ? AND channel_id = ?",
                    (new_rank, source_id, channel_id),
                )
                return True

            # Exhausted gap or SQLite integer range. Restore spacing in the
            # requested order, including hidden and inactive channels.
            ordered = [
                row["channel_id"]
                for row in conn.execute(
                    "SELECT channel_id FROM iptv_channels WHERE source_id = ? AND channel_id != ? "
                    "ORDER BY manual_rank, channel_id",
                    (source_id, channel_id),
                )
            ]
            index = ordered.index(anchor) + int(not before_channel_id) if anchor else len(ordered)
            ordered.insert(index, channel_id)
            self._renumber(conn, source_id, ordered)
        return True

    def mark_channel_check(
        self,
        source_id: str,
        channel_id: str,
        *,
        available: bool,
        expected_stream: tuple[str, str, str] | None = None,
        publish_guard: Callable[[], bool] | None = None,
    ) -> dict[str, object] | None:
        def _require_publishable() -> None:
            if publish_guard is not None and not publish_guard():
                raise CatalogPublishRetired(source_id)

        now = time.time()
        with self._transaction() as conn:
            _require_publishable()
            # Across store instances, acquire the SQLite writer slot before
            # checking the probed stream and reading its failure counter.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM iptv_channels
                WHERE source_id = ? AND channel_id = ?
                """,
                (source_id, channel_id),
            ).fetchone()
            if row is None:
                return None
            if expected_stream is not None and expected_stream != (
                row["stream_url"], row["user_agent"], row["referrer"]
            ):
                # A refresh replaced the stream while the probe was in flight.
                return self._channel_public(row)
            if available:
                failures = 0
                state = "available"
                last_available = now
            else:
                failures = int(row["consecutive_failures"] or 0) + 1
                state = "unavailable" if failures >= 3 else "suspect"
                last_available = None
            _require_publishable()
            conn.execute(
                """
                UPDATE iptv_channels
                SET availability = ?, consecutive_failures = ?,
                    last_checked_at = ?,
                    last_available_at = COALESCE(?, last_available_at)
                WHERE source_id = ? AND channel_id = ?
                """,
                (state, failures, now, last_available, source_id, channel_id),
            )
            updated = conn.execute(
                "SELECT * FROM iptv_channels WHERE source_id = ? AND channel_id = ?",
                (source_id, channel_id),
            ).fetchone()
            _require_publishable()
        assert updated is not None
        return self._channel_public(updated)
