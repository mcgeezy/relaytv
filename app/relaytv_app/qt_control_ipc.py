# SPDX-License-Identifier: GPL-3.0-only
"""Queued UNIX domain socket control IPC for the RelayTV Qt shell.

Replaces single-slot JSON control-file polling with a FIFO-queued ``AF_UNIX``
``SOCK_STREAM`` request/ack channel while keeping the socket path derived
deterministically from ``control_file`` (with zero new environment variables)
and falling back cleanly to the JSON control file when no socket server is
listening.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
import selectors
import socket
import stat
import struct
import threading
import time
from typing import Any, Callable

from .debug import get_logger

logger = get_logger("qt_control_ipc")

_MAX_UNIX_PATH_BYTES = 96
_DEFAULT_MAX_LINE_BYTES = 256 * 1024
_DEFAULT_IDLE_CLIENT_TIMEOUT_SEC = 10.0
_MAX_CLIENTS = 64
_MAX_PENDING_REQUESTS = 64
_MAX_OUTBOUND_RESPONSES = 128


def control_socket_path(control_file: str) -> str:
    """Deterministically derive the Qt control UNIX socket path from ``control_file``.

    Linux ``AF_UNIX`` paths fail above ~104–108 bytes (common under pytest
    ``tmp_path``). When ``f"{control_file}.sock"`` fits within 96 UTF-8 bytes,
    use it directly; otherwise hash the canonical path into ``/tmp``.
    """
    cleaned = str(control_file or "").strip()
    if not cleaned:
        return ""
    candidate = f"{cleaned}.sock"
    if len(candidate.encode("utf-8")) <= _MAX_UNIX_PATH_BYTES:
        return candidate
    digest = hashlib.sha256(os.path.abspath(cleaned).encode("utf-8")).hexdigest()[:16]
    return f"/tmp/relaytv-qtctl-{digest}.sock"


def _verify_same_uid_peer(sock: socket.socket) -> bool:
    """Verify the connected UNIX socket peer belongs to our UID via ``SO_PEERCRED``."""
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None or not hasattr(os, "getuid"):
        return True
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return int(uid) == int(os.getuid())
    except OSError:
        return False


def _send_and_close_conn(conn: socket.socket, data: bytes) -> None:
    try:
        conn.setblocking(True)
        conn.settimeout(0.5)
        conn.sendall(data)
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


@dataclass
class _PendingControlRequest:
    payload: dict[str, Any]
    request_id: str
    conn: socket.socket


@dataclass
class _ClientReadState:
    conn: socket.socket
    buf: bytearray
    connected_mono: float


class QtControlSocketServer:
    """Threaded ``AF_UNIX`` ``SOCK_STREAM`` server with FIFO main-thread dispatch."""

    def __init__(
        self,
        *,
        control_file: str,
        dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]],
        schedule_main_thread: Callable[[Callable[[], None]], None] | None = None,
        max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES,
        idle_client_timeout_sec: float = _DEFAULT_IDLE_CLIENT_TIMEOUT_SEC,
    ) -> None:
        self.control_file = str(control_file or "").strip()
        self.socket_path = control_socket_path(self.control_file)
        self._dispatch_fn = dispatch_fn
        self._schedule_main_thread = schedule_main_thread
        self._max_line_bytes = max(1024, int(max_line_bytes))
        self._idle_client_timeout_sec = max(0.5, float(idle_client_timeout_sec))

        self._lifecycle_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._pending: deque[_PendingControlRequest] = deque()
        self._outbound: deque[tuple[socket.socket, bytes]] = deque()
        self._draining = False
        self._drain_scheduled = False

        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._wake_r: socket.socket | None = None
        self._wake_w: socket.socket | None = None
        self._bound_inode: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return bool(
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop_event.is_set()
            )

    def start(self) -> str:
        """Bind the UNIX socket (mode 0600) and start the background accept/read thread."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return self.socket_path
            if not self.socket_path:
                raise ValueError("control_file required to derive control socket path")

            self._stop_event.clear()
            parent = os.path.dirname(self.socket_path) or "."
            os.makedirs(parent, exist_ok=True)
            try:
                existing_st = os.lstat(self.socket_path)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None:
                if not stat.S_ISSOCK(existing_st.st_mode):
                    raise OSError(f"refusing to unlink non-socket path: {self.socket_path}")
                if hasattr(os, "getuid") and existing_st.st_uid != os.getuid():
                    raise PermissionError(
                        f"control socket owned by another uid: {self.socket_path}"
                    )
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(0.1)
                    probe.connect(self.socket_path)
                except OSError:
                    try:
                        os.unlink(self.socket_path)
                    except FileNotFoundError:
                        pass
                else:
                    raise OSError(f"control socket already active: {self.socket_path}")
                finally:
                    try:
                        probe.close()
                    except OSError:
                        pass

            self._bound_inode = None
            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server_sock.bind(self.socket_path)
                st = os.lstat(self.socket_path)
                self._bound_inode = (int(st.st_dev), int(st.st_ino))
                os.chmod(self.socket_path, 0o600)
                server_sock.listen(64)
                server_sock.setblocking(False)
            except Exception:
                try:
                    server_sock.close()
                except Exception:
                    pass
                self._unlink_bound_socket()
                raise

            wake_r, wake_w = socket.socketpair()
            wake_r.setblocking(False)
            wake_w.setblocking(False)

            self._server_sock = server_sock
            self._wake_r = wake_r
            self._wake_w = wake_w

            thread = threading.Thread(
                target=self._serve_loop,
                name="qt-control-ipc",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self.socket_path

    def _poke_io_loop(self) -> None:
        wake_w = self._wake_w
        if wake_w is None:
            return
        try:
            wake_w.send(b"\x01")
        except OSError:
            pass

    def _enqueue_response(self, conn: socket.socket, ack: dict[str, Any]) -> None:
        encoded = (
            json.dumps(ack, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n"
        )
        direct_send = False
        overflow = False
        with self._queue_lock:
            if self._stop_event.is_set() or self._wake_w is None:
                direct_send = True
            elif len(self._outbound) >= _MAX_OUTBOUND_RESPONSES:
                overflow = True
            else:
                self._outbound.append((conn, encoded))
        if overflow:
            try:
                conn.close()
            except OSError:
                pass
            return
        if direct_send:
            _send_and_close_conn(conn, encoded)
            return
        self._poke_io_loop()

    def _schedule_drain(self) -> None:
        with self._queue_lock:
            if self._drain_scheduled or self._draining:
                return
            self._drain_scheduled = True
        if self._schedule_main_thread is not None:
            try:
                self._schedule_main_thread(self.drain_pending)
            except Exception as exc:
                logger.warning("qt_control_schedule_failed error=%s", exc)
                # Fail what is queued rather than leave it to run at some later,
                # arbitrary time after its caller has given up.
                with self._queue_lock:
                    self._drain_scheduled = False
                    failed = list(self._pending)
                    self._pending.clear()
                for req in failed:
                    self._reject(req.conn, "schedule_failed", req.request_id)
        else:
            self.drain_pending()

    def _reject(self, conn: socket.socket, error: str, request_id: str = "") -> None:
        self._enqueue_response(
            conn, {"ok": False, "result": None, "error": error, "request_id": request_id}
        )

    def drain_pending(self) -> int:
        """Execute queued control requests sequentially in strict FIFO order.

        Intended to run on the Qt main thread. Re-entrancy safe: nested calls
        (e.g. if a handler pumps Qt events) return immediately while the outer
        loop drains every newly queued item before returning.
        """
        with self._queue_lock:
            if self._draining:
                return 0
            self._draining = True
            self._drain_scheduled = False
        processed = 0
        cleared_cleanly = False
        try:
            while True:
                with self._queue_lock:
                    if not self._pending:
                        self._draining = False
                        cleared_cleanly = True
                        return processed
                    req = self._pending.popleft()
                try:
                    ack = self._dispatch_fn(req.payload)
                    if not isinstance(ack, dict):
                        ack = {
                            "ok": True,
                            "result": ack,
                            "error": "",
                            "request_id": req.request_id,
                        }
                    else:
                        ack = dict(ack)
                        ack.setdefault("request_id", req.request_id)
                        ack.setdefault("ok", True)
                        ack.setdefault("result", None)
                        ack.setdefault("error", "")
                except Exception as exc:
                    ack = {
                        "ok": False,
                        "result": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        "request_id": req.request_id,
                    }
                self._enqueue_response(req.conn, ack)
                processed += 1
        finally:
            if not cleared_cleanly:
                with self._queue_lock:
                    self._draining = False

    def _flush_outbound(self) -> None:
        while True:
            with self._queue_lock:
                if not self._outbound:
                    return
                conn, data = self._outbound.popleft()
            _send_and_close_conn(conn, data)

    def _handle_client_line(self, conn: socket.socket, raw_line: bytes) -> None:
        try:
            decoded = json.loads(raw_line.decode("utf-8"))
        except Exception as exc:
            self._enqueue_response(
                conn,
                {
                    "ok": False,
                    "result": None,
                    "error": f"invalid_json: {exc}",
                    "request_id": "",
                },
            )
            return
        if not isinstance(decoded, dict):
            self._enqueue_response(
                conn,
                {
                    "ok": False,
                    "result": None,
                    "error": "invalid_payload",
                    "request_id": "",
                },
            )
            return
        request_id = str(decoded.get("request_id") or "").strip()
        req = _PendingControlRequest(payload=decoded, request_id=request_id, conn=conn)
        with self._queue_lock:
            full = len(self._pending) >= _MAX_PENDING_REQUESTS
            if not full:
                self._pending.append(req)
        if full:
            self._reject(conn, "control_queue_full", request_id)
            return
        self._schedule_drain()

    def _serve_loop(self) -> None:
        server_sock = self._server_sock
        wake_r = self._wake_r
        if server_sock is None or wake_r is None:
            return
        sel = selectors.DefaultSelector()
        clients: dict[socket.socket, _ClientReadState] = {}
        try:
            sel.register(server_sock, selectors.EVENT_READ, data="accept")
            sel.register(wake_r, selectors.EVENT_READ, data="wake")
            while not self._stop_event.is_set():
                self._flush_outbound()
                try:
                    events = sel.select(timeout=0.2)
                except OSError:
                    if self._stop_event.is_set():
                        break
                    continue

                now_mono = time.monotonic()
                for key, _mask in events:
                    if key.data == "wake":
                        try:
                            while wake_r.recv(1024):
                                pass
                        except OSError:
                            pass
                        self._flush_outbound()
                        continue

                    if key.data == "accept":
                        while True:
                            try:
                                conn, _addr = server_sock.accept()
                            except BlockingIOError:
                                break
                            except OSError:
                                break
                            if not _verify_same_uid_peer(conn):
                                logger.warning("qt_control_socket_rejected_peer_uid")
                                try:
                                    conn.close()
                                except OSError:
                                    pass
                                continue
                            if len(clients) >= _MAX_CLIENTS:
                                logger.warning("qt_control_socket_client_limit")
                                try:
                                    conn.close()
                                except OSError:
                                    pass
                                continue
                            conn.setblocking(False)
                            state = _ClientReadState(
                                conn=conn,
                                buf=bytearray(),
                                connected_mono=now_mono,
                            )
                            clients[conn] = state
                            sel.register(conn, selectors.EVENT_READ, data=state)
                        continue

                    state = key.data
                    if not isinstance(state, _ClientReadState):
                        continue
                    conn = state.conn
                    try:
                        chunk = conn.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""

                    if not chunk:
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        clients.pop(conn, None)
                        try:
                            conn.close()
                        except OSError:
                            pass
                        continue

                    state.buf.extend(chunk)
                    if len(state.buf) > self._max_line_bytes:
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        clients.pop(conn, None)
                        self._enqueue_response(
                            conn,
                            {
                                "ok": False,
                                "result": None,
                                "error": "payload_too_large",
                                "request_id": "",
                            },
                        )
                        continue

                    nl_idx = state.buf.find(b"\n")
                    if nl_idx != -1:
                        raw_line = bytes(state.buf[:nl_idx]).strip()
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        clients.pop(conn, None)
                        if not raw_line:
                            self._enqueue_response(
                                conn,
                                {
                                    "ok": False,
                                    "result": None,
                                    "error": "empty_payload",
                                    "request_id": "",
                                },
                            )
                        else:
                            self._handle_client_line(conn, raw_line)

                # Reap stalled clients that never terminated their JSON line.
                if clients:
                    stale = [
                        c
                        for c, st in clients.items()
                        if (now_mono - st.connected_mono) > self._idle_client_timeout_sec
                    ]
                    for conn in stale:
                        try:
                            sel.unregister(conn)
                        except Exception:
                            pass
                        clients.pop(conn, None)
                        try:
                            conn.close()
                        except OSError:
                            pass

            self._flush_outbound()
        finally:
            for conn in list(clients):
                try:
                    sel.unregister(conn)
                except Exception:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
            clients.clear()
            try:
                sel.close()
            except Exception:
                pass

    def _unlink_bound_socket(self) -> None:
        bound_inode = self._bound_inode
        self._bound_inode = None
        if not self.socket_path or bound_inode is None:
            return
        try:
            st = os.lstat(self.socket_path)
            if (int(st.st_dev), int(st.st_ino)) == bound_inode:
                os.unlink(self.socket_path)
        except OSError:
            pass

    def stop(self) -> None:
        """Stop the server thread and clean up sockets idempotently."""
        with self._lifecycle_lock:
            self._stop_event.set()
            self._poke_io_loop()
            thread = self._thread
            self._thread = None

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

        leftover_outbound: list[tuple[socket.socket, bytes]] = []
        with self._lifecycle_lock:
            with self._queue_lock:
                wake_w = self._wake_w
                self._wake_w = None
                while self._pending:
                    req = self._pending.popleft()
                    try:
                        req.conn.close()
                    except OSError:
                        pass
                while self._outbound:
                    leftover_outbound.append(self._outbound.popleft())
                self._drain_scheduled = False

            for sock in (self._server_sock, self._wake_r, wake_w):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            self._server_sock = None
            self._wake_r = None
            self._unlink_bound_socket()

        for conn, data in leftover_outbound:
            _send_and_close_conn(conn, data)

    close = stop


def send_control_command_socket(
    control_file: str,
    payload: dict[str, Any],
    timeout_sec: float = 1.5,
) -> dict[str, Any] | None:
    """Send one control command over the Qt UNIX socket and wait synchronously for its ack.

    Returns ``None`` ONLY when the socket does not exist or cannot be connected
    to before the request is sent — allowing callers to fall back to the legacy
    JSON ``control_file`` protocol safely.

    Once the request bytes have been sent to a live server, a read timeout or
    premature close returns a structured failure dict (``timed_out=True``)
    instead of ``None`` so callers never replay non-idempotent commands.
    """
    sock_path = control_socket_path(control_file)
    if not sock_path or not os.path.exists(sock_path):
        return None

    request_id = str((payload or {}).get("request_id") or "").strip()
    wire = (
        json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n"
    )
    eff_timeout = max(0.05, float(timeout_sec if timeout_sec is not None else 1.5))

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sent = False
    try:
        client.settimeout(eff_timeout)
        try:
            client.connect(sock_path)
        except OSError:
            return None

        if not _verify_same_uid_peer(client):
            logger.warning("qt_control_socket_peer_uid_mismatch path=%s", sock_path)
            return None

        try:
            client.sendall(wire)
            sent = True
        except OSError:
            if not sent:
                return None

        buf = b""
        deadline = time.monotonic() + eff_timeout
        while b"\n" not in buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return {
                    "ok": False,
                    "result": None,
                    "error": "timeout_or_unavailable",
                    "timed_out": True,
                    "request_id": request_id,
                }
            client.settimeout(max(0.01, remaining))
            try:
                chunk = client.recv(65536)
            except (TimeoutError, socket.timeout):
                return {
                    "ok": False,
                    "result": None,
                    "error": "timeout_or_unavailable",
                    "timed_out": True,
                    "request_id": request_id,
                }
            except OSError as exc:
                return {
                    "ok": False,
                    "result": None,
                    "error": f"socket_read_error: {exc}",
                    "timed_out": True,
                    "request_id": request_id,
                }
            if not chunk:
                break
            buf += chunk

        line = buf.split(b"\n", 1)[0].strip()
        if not line:
            return {
                "ok": False,
                "result": None,
                "error": "socket_closed",
                "timed_out": True,
                "request_id": request_id,
            }
        try:
            parsed = json.loads(line.decode("utf-8", errors="replace"))
        except Exception as exc:
            return {
                "ok": False,
                "result": None,
                "error": f"invalid_ack_json: {exc}",
                "timed_out": False,
                "request_id": request_id,
            }
        if not isinstance(parsed, dict):
            return {
                "ok": False,
                "result": None,
                "error": "invalid_ack_payload",
                "timed_out": False,
                "request_id": request_id,
            }
        out = dict(parsed)
        out.setdefault("ok", False)
        out.setdefault("result", None)
        out.setdefault("error", "")
        out.setdefault("request_id", request_id)
        return out
    finally:
        try:
            client.close()
        except OSError:
            pass
