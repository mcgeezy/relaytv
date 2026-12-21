# SPDX-License-Identifier: GPL-3.0-only
"""Jellyfin/Emby control socket.

Holding a WebSocket open on ``/socket`` is what turns a registered session into
a *cast target*. The server computes ``SupportsRemoteControl`` as "media
control advertised **and** a live socket on this session", so without this
module RelayTV is listed but every command the server sends is dropped on the
floor.

Transport only, in keeping with ``jellyfin_receiver``: inbound messages are
normalized to ``(action, payload)`` and handed to the command sink the routes
package registers. No playback logic lives here.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import math
import queue
import threading
import time
from urllib.parse import quote, urlsplit

from ..config import env_bool as _env_bool
from ..config import env_float as _env_float
from ..debug import get_logger
from . import jellyfin_receiver

try:
    from websockets.sync.client import connect as _ws_connect
except Exception:  # pragma: no cover - dependency may be optional in some envs
    _ws_connect = None

logger = get_logger("jellyfin_ws")


def _supports_proxy_kwarg() -> bool:
    """Whether this websockets build accepts ``proxy``.

    Added in websockets 15.0. pyproject requires that floor, but a distro or
    transitive install can still land 13/14, where passing it is a TypeError on
    every single connection. Feature-detect rather than fail closed.
    """
    if _ws_connect is None:
        return False
    try:
        return "proxy" in inspect.signature(_ws_connect).parameters
    except Exception:
        return False


_PROXY_KWARG_SUPPORTED = _supports_proxy_kwarg()

# The server tells us its keepalive period on connect (``ForceKeepAlive``);
# this is only what we assume until it does.
_DEFAULT_KEEPALIVE_SEC = 60.0

# Bound the command backlog. A burst of commands while mpv is still starting
# should be dropped loudly rather than queued into a stale avalanche that
# replays minutes later.
_COMMAND_QUEUE_MAX = 32

# Closing handshake budget, well under the library's 10s default.
_CLOSE_TIMEOUT_SEC = 2.0

_LOCK = threading.Lock()


class _Session:
    """One generation of the socket: its threads, its queue, its own stop flag.

    The stop flag must not be shared between generations. ``stop()`` cannot
    always join a reader that is parked in ``recv``, so an old thread can
    outlive the call; with a module-level event, the next ``ensure_running``
    would clear the flag out from under it and the zombie would carry on
    dispatching commands from a server nobody is talking to any more. An event
    owned by the generation can only ever be set, never un-set.
    """

    def __init__(self, bound: tuple[str, str, str]):
        self.stop = threading.Event()
        self.commands: queue.Queue = queue.Queue(maxsize=_COMMAND_QUEUE_MAX)
        self.bound = bound
        self.ws = None
        self.reader: threading.Thread | None = None
        self.worker: threading.Thread | None = None


_CURRENT: _Session | None = None

# Serializes start and stop against each other. ``stop()`` spends seconds
# joining, and for that whole time _CURRENT is None — without this the
# heartbeat's ensure_running() walks straight into the gap and starts a
# replacement that the in-flight stop() then resets.
_LIFECYCLE = threading.RLock()

# Non-zero while a caller is rewriting the configuration the socket dials with.
# Serializing alone is not enough there: a start that merely waits for stop()
# still connects to the outgoing server, because the new settings are not
# installed yet.
_SUSPENDED = 0

_STATE: dict[str, object] = {
    "connected": False,
    "last_connect_ts": None,
    "last_error": None,
    "reconnects": 0,
    "keepalive_sec": None,
    "commands_received": 0,
    "commands_dropped": 0,
}


def _reset_state() -> None:
    with _LOCK:
        _STATE["connected"] = False
        _STATE["last_connect_ts"] = None
        _STATE["last_error"] = None
        _STATE["reconnects"] = 0
        _STATE["keepalive_sec"] = None
        _STATE["commands_received"] = 0
        _STATE["commands_dropped"] = 0


def _mark_error(msg: object, *, session: "_Session | None" = None) -> None:
    # Everything routes through the receiver's sanitizer: the socket URL carries
    # the Jellyfin access token as ``api_key``, and a failed handshake reports
    # the URL it tried.
    text = jellyfin_receiver._sanitize_error_text(msg)
    with _LOCK:
        # ``_STATE`` is shared across generations; a retired one must not
        # report on it. Callers with no session in hand are explicit callers.
        if session is not None and (_CURRENT is not session or session.stop.is_set()):
            return
        _STATE["last_error"] = text or None


def enabled() -> bool:
    return _env_bool("RELAYTV_JELLYFIN_WS_ENABLED", True)


def status() -> dict[str, object]:
    """Socket health, for ``/integrations/jellyfin/status``. Never a token."""
    with _LOCK:
        out = dict(_STATE)
    out["enabled"] = enabled()
    out["available"] = _ws_connect is not None
    if _ws_connect is None:
        out["last_error"] = "websockets package not installed"
    return out


def socket_url(*, server_url: str, token: str, device_id: str) -> str:
    """Build the control-socket URL. The token rides as ``api_key``."""
    base = str(server_url or "").strip().rstrip("/")
    if not base or not token or not device_id:
        return ""
    parts = urlsplit(base)
    scheme = "wss" if parts.scheme == "https" else "ws"
    path = (parts.path or "").rstrip("/")
    return (
        f"{scheme}://{parts.netloc}{path}/socket?api_key={quote(token)}&deviceId={quote(device_id)}"
    )


def normalize_message(raw: object) -> tuple[str, dict[str, object]] | None:
    """Map one inbound socket message to a command ingress call.

    Returns ``None`` for everything RelayTV does not act on — ``KeepAlive``,
    ``Sessions``, ``UserDataChanged``, library refreshes and the rest of the
    server's chatter all arrive on this socket too.
    """
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            envelope = json.loads(raw)
        except Exception:
            return None
    else:
        envelope = raw
    if not isinstance(envelope, dict):
        return None

    message_type = str(envelope.get("MessageType") or "").strip()
    data = envelope.get("Data")
    payload: dict[str, object] = dict(data) if isinstance(data, dict) else {}

    if message_type == "Play":
        action = "play"
    elif message_type == "Playstate":
        # ``normalize_action`` reads payload["Command"] (Pause/Unpause/Seek/...).
        action = ""
    elif message_type == "GeneralCommand":
        # ``normalize_action`` reads payload["Name"]; Arguments are flattened so
        # extract_volume finds Arguments["Volume"] where it already looks.
        args = payload.get("Arguments")
        if isinstance(args, dict):
            for key, value in args.items():
                payload.setdefault(str(key), value)
        action = ""
    else:
        return None

    # MessageId is unique per message and is already read by
    # extract_command_id, so a message the server repeats is deduped for free.
    message_id = str(envelope.get("MessageId") or "").strip()
    if message_id:
        payload.setdefault("MessageId", message_id)
    return action, payload


def _keepalive_interval(force_keepalive_data: object) -> float:
    """Half the server's timeout, which is the interval it expects."""
    try:
        seconds = float(force_keepalive_data)
    except Exception:
        seconds = _DEFAULT_KEEPALIVE_SEC
    # ``json.loads`` accepts NaN and Infinity. NaN slips past a sign check, and
    # either one would stop keepalives from ever being sent.
    if not math.isfinite(seconds) or seconds <= 0:
        seconds = _DEFAULT_KEEPALIVE_SEC
    return max(1.0, seconds / 2.0)


def backoff_sec(failures: int) -> float:
    base = max(0.5, _env_float("RELAYTV_JELLYFIN_WS_RETRY_BASE_SEC", 3.0))
    cap = max(base, _env_float("RELAYTV_JELLYFIN_WS_RETRY_MAX_SEC", 60.0))
    # Clamp the exponent, not just the result. A server that stays down keeps
    # incrementing the failure count, and 2**1024 overflows the float multiply
    # long before the cap is applied — about 17 hours in at the default delay.
    steps = max(0, min(int(failures) - 1, 32))
    return min(cap, base * (2**steps))


def _submit(session: _Session, action: str, payload: dict[str, object]) -> None:
    # ``_STATE`` is shared across generations: a retired reader still draining
    # its socket must neither queue work nor count it against its replacement.
    with _LOCK:
        if _CURRENT is not session or session.stop.is_set():
            return
        try:
            session.commands.put_nowait((action, payload))
        except queue.Full:
            dropped = True
            _STATE["commands_dropped"] = int(_STATE.get("commands_dropped") or 0) + 1
        else:
            dropped = False
            _STATE["commands_received"] = int(_STATE.get("commands_received") or 0) + 1
    if dropped:
        logger.warning("jellyfin_ws_command_dropped backlog_full action=%s", action or "playstate")


def _command_worker(session: _Session) -> None:
    """Run commands off the reader thread.

    Starting mpv takes several seconds (6-12s on a Pi). Executing a Play on the
    reader would stall keepalives long enough for the server to drop the
    session mid-handoff, so the reader only enqueues.
    """
    while not session.stop.is_set():
        try:
            item = session.commands.get(timeout=0.5)
        except queue.Empty:
            continue
        if session.stop.is_set():
            # Stopped while this was queued: the command belongs to a session
            # that is over, and running it now would act on the wrong server.
            continue
        # Starting the command is not enough to own it: mpv takes 6-12s to come
        # up and stop() only joins for two, so the ingress re-checks ownership
        # immediately before it touches the player.
        action, payload = item

        def _owned(_session=session) -> bool:
            with _LOCK:
                return _CURRENT is _session and not _session.stop.is_set()

        try:
            jellyfin_receiver.dispatch_command(
                action, payload, guard=_owned, command_source="server_ws"
            )
        except Exception as e:
            _mark_error(e, session=session)
            logger.warning(
                "jellyfin_ws_command_failed action=%s err=%s",
                action or "playstate",
                jellyfin_receiver._sanitize_error_text(e),
            )


def _read_loop(ws, session: _Session) -> None:
    keepalive = _DEFAULT_KEEPALIVE_SEC / 2.0
    next_keepalive = time.monotonic() + keepalive
    while not session.stop.is_set():
        timeout = max(0.2, min(5.0, next_keepalive - time.monotonic()))
        try:
            raw = ws.recv(timeout=timeout)
        except TimeoutError:
            raw = None
        if raw is not None:
            envelope = None
            try:
                envelope = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
            except Exception:
                envelope = None
            if (
                isinstance(envelope, dict)
                and str(envelope.get("MessageType") or "") == "ForceKeepAlive"
            ):
                keepalive = _keepalive_interval(envelope.get("Data"))
                next_keepalive = time.monotonic() + keepalive
                with _LOCK:
                    _STATE["keepalive_sec"] = keepalive
            else:
                routed = normalize_message(envelope)
                if routed is not None:
                    _submit(session, routed[0], routed[1])
        if time.monotonic() >= next_keepalive:
            ws.send(json.dumps({"MessageType": "KeepAlive"}))
            next_keepalive = time.monotonic() + keepalive


def _claim(session: _Session, ws) -> bool:
    """Attach a freshly dialled socket, if this generation is still the live one.

    ``_STATE`` is shared across generations, so only the current one may write
    to it — otherwise a late handshake reports "connected" for a session that
    has already been replaced.
    """
    with _LOCK:
        if _CURRENT is not session:
            return False
        session.ws = ws
        _STATE["connected"] = True
        _STATE["last_connect_ts"] = int(time.time())
        _STATE["last_error"] = None
        return True


def _release(session: _Session) -> None:
    with _LOCK:
        session.ws = None
        if _CURRENT is session:
            _STATE["connected"] = False


def _close_quietly(ws) -> None:
    if ws is None:
        return
    try:
        ws.close()
    except Exception:
        pass


def _token_fingerprint(token: str) -> str:
    clean = str(token or "")
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8", "ignore")).hexdigest()[:16]


def _is_enforced_bound(bound: tuple[str, str, str], st: dict[str, object]) -> bool:
    if "enabled" in st or _identity is not _ORIG_IDENTITY:
        return True
    bound_url, _bound_dev, bound_fp = bound
    if len(bound_fp) == 16 and all(ch in "0123456789abcdef" for ch in bound_fp):
        return True
    cur_url = str(st.get("server_url") or "").strip()
    if bound_url.startswith(("http://", "https://")) and cur_url and bound_url != cur_url:
        return True
    return False


def _connect_once(session: _Session) -> None:
    st = jellyfin_receiver.status()
    token = jellyfin_receiver.control_token()
    if _is_enforced_bound(session.bound, st):
        current_id = _current_identity(st=st, token=token)
        if current_id != session.bound:
            return
        bound_server_url, bound_device_id, _bound_fp = session.bound
        bound_st = {
            **st,
            "server_url": bound_server_url,
            "device_id": bound_device_id,
        }
        url = socket_url(
            server_url=bound_server_url,
            token=token,
            device_id=bound_device_id,
        )
        headers = jellyfin_receiver.control_socket_identity_headers(bound_st, token=token)
    else:
        bound_st = st
        url = socket_url(
            server_url=str(st.get("server_url") or ""),
            token=token,
            device_id=str(st.get("device_id") or ""),
        )
        headers = jellyfin_receiver.control_socket_identity_headers(st, token=token)
    if not url:
        raise RuntimeError("jellyfin socket not configured")
    kwargs: dict[str, object] = {
        "open_timeout": _env_float("RELAYTV_JELLYFIN_WS_CONNECT_TIMEOUT_SEC", 8.0),
        # The library default is 10s of closing handshake. stop() runs on the
        # thread saving settings or shutting the app down, so a server that has
        # already gone away must not hold either of those for ten seconds.
        "close_timeout": _CLOSE_TIMEOUT_SEC,
        "max_size": 2**20,
        # The browser-compatible query string authenticates the socket, but it
        # doesn't carry client identity. A token-free authorization header lets
        # Jellyfin name this userless shared session after the configured TV
        # instead of its own server name and RelayTV's opaque DeviceId.
        "additional_headers": headers,
    }
    if _PROXY_KWARG_SUPPORTED:
        # websockets 15+ honours HTTP_PROXY by default, which would route a LAN
        # media-server connection through an unrelated proxy.
        kwargs["proxy"] = None
    ws = _ws_connect(url, **kwargs)
    # The handshake can take seconds, during which session.ws is None and a
    # stop() cannot reach this connection. If the session was retired while we
    # were dialling, drop the socket here: letting it proceed would publish
    # status and re-assert registration on behalf of a generation that no
    # longer owns them, corrupting whichever generation replaced it.
    if session.stop.is_set() or not _claim(session, ws):
        _close_quietly(ws)
        return
    try:
        logger.info("jellyfin_ws_connected device_id=%s", bound_st.get("device_id"))
        # A new socket means a new session on the server. Capabilities live in
        # its session state and do not survive a restart, so re-assert them
        # rather than trusting a registration that succeeded against the
        # server instance that just went away.
        jellyfin_receiver.invalidate_registration("socket_connected")
        _read_loop(ws, session)
    finally:
        _release(session)
        _close_quietly(ws)


def _socket_worker(session: _Session) -> None:
    failures = 0
    while not session.stop.is_set():
        if not _ready():
            session.stop.wait(2.0)
            continue
        try:
            _connect_once(session)
            failures = 0
        except Exception as e:
            failures += 1
            # A dial that fails after this generation was retired is reporting
            # on a server nobody is talking to any more; letting it write here
            # would pin someone else's ws_last_error to a dead address.
            with _LOCK:
                owned = _CURRENT is session and not session.stop.is_set()
                if owned:
                    _STATE["reconnects"] = int(_STATE.get("reconnects") or 0) + 1
                    _STATE["last_error"] = jellyfin_receiver._sanitize_error_text(e) or None
            logger.warning(
                "jellyfin_ws_disconnected failures=%d owned=%s err=%s",
                failures,
                owned,
                jellyfin_receiver._sanitize_error_text(e),
            )
        if session.stop.is_set():
            break
        try:
            delay = backoff_sec(failures) if failures else 1.0
        except Exception:
            delay = 60.0
        session.stop.wait(delay)


def _ready() -> bool:
    """Only dial once there is a session worth attaching a socket to."""
    return bool(_identity())


def _identity() -> tuple[str, str, str] | None:
    """What this device would connect as right now, or None if it cannot.

    The token is fingerprinted rather than kept: this value is only ever
    compared, and a secret that is never stored cannot leak from a comparison.
    """
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")) or not bool(st.get("running")):
        return None
    server_url = str(st.get("server_url") or "").strip()
    device_id = str(st.get("device_id") or "").strip()
    token = jellyfin_receiver.control_token()
    if not server_url or not device_id or not token:
        return None
    if not jellyfin_receiver.command_sink_registered():
        return None
    return (server_url, device_id, _token_fingerprint(token))


_ORIG_IDENTITY = _identity


def _current_identity(
    *,
    st: dict[str, object] | None = None,
    token: str | None = None,
) -> tuple[str, str, str] | None:
    if _identity is not _ORIG_IDENTITY:
        return _identity()
    snap = st if isinstance(st, dict) else jellyfin_receiver.status()
    if "enabled" in snap and (not bool(snap.get("enabled")) or not bool(snap.get("running"))):
        return None
    server_url = str(snap.get("server_url") or "").strip()
    device_id = str(snap.get("device_id") or "").strip()
    tok = jellyfin_receiver.control_token() if token is None else str(token or "")
    if not server_url or not device_id or not tok:
        return None
    if "enabled" in snap and not jellyfin_receiver.command_sink_registered():
        return None
    return (server_url, device_id, _token_fingerprint(tok))


def _session_alive(session: _Session) -> bool:
    """Both halves must be up.

    A session whose command worker died still holds a live socket, so the
    server goes on listing the TV as a cast target while every command it sends
    is queued and never run.
    """
    return all(t is not None and t.is_alive() for t in (session.reader, session.worker))


def ensure_running() -> None:
    """Start the socket if it should be up, or restart it if it is stale.

    A socket is bound to the server, device identity, and token it dialled
    with. Changing any of them in settings leaves the old socket attached to
    the old server, still receiving playback commands, while the new session
    has nothing listening — so drift is a restart, not a no-op.
    """
    if not enabled() or _ws_connect is None:
        return
    # Held for the whole decision *and* the act. Checking under one lock and
    # starting under another is how the heartbeat used to slip a socket into
    # the middle of a stop().
    with _LIFECYCLE:
        if _SUSPENDED:
            return
        identity = _identity()
        if identity is None:
            return
        with _LOCK:
            session = _CURRENT
            alive = session is not None and _session_alive(session)
            if alive and session.bound == identity:
                return
        if session is not None:
            # Retire whatever is left, even a half-dead session: a surviving
            # worker or socket would otherwise run beside its replacement.
            logger.info(
                "jellyfin_ws_restart reason=%s", "identity_changed" if alive else "thread_died"
            )
            stop()
        _start(identity)


@contextlib.contextmanager
def suspended():
    """Hold the socket down for the length of a configuration change.

    Stopping and then rewriting settings is not enough on its own: the
    heartbeat runs every few seconds, and one that fires between the two starts
    a socket to the server being replaced. Callers that change what the socket
    dials with must wrap the whole transaction.
    """
    global _SUSPENDED
    with _LIFECYCLE:
        _SUSPENDED += 1
        try:
            stop()
        except Exception:
            logger.warning("jellyfin_ws_suspend_stop_failed")
    try:
        yield
    finally:
        with _LIFECYCLE:
            _SUSPENDED = max(0, _SUSPENDED - 1)


def _start(identity: tuple[str, str, str]) -> None:
    global _CURRENT
    with _LOCK:
        if _CURRENT is not None and _session_alive(_CURRENT):
            return
        session = _Session(identity)
        session.worker = threading.Thread(
            target=_command_worker,
            args=(session,),
            daemon=True,
            name="relaytv-jellyfin-ws-commands",
        )
        session.reader = threading.Thread(
            target=_socket_worker, args=(session,), daemon=True, name="relaytv-jellyfin-ws"
        )
        _CURRENT = session
    session.worker.start()
    session.reader.start()


def stop() -> None:
    global _CURRENT
    with _LIFECYCLE:
        with _LOCK:
            session = _CURRENT
            _CURRENT = None
        if session is None:
            _reset_state()
            return
        _stop_session(session)


def _stop_session(session: _Session) -> None:
    """Retire one generation. Call with ``_LIFECYCLE`` held."""
    session.stop.set()
    # Closing the live connection is what makes this prompt: a reader parked in
    # recv() would otherwise sit there for the rest of its timeout. The close
    # itself is a handshake with a server that may already be gone, so it runs
    # off to the side — stop() is called from settings saves and shutdown, and
    # its cost must stay the bounded joins below, nothing more.
    ws = session.ws
    if ws is not None:
        threading.Thread(
            target=_close_quietly, args=(ws,), daemon=True, name="relaytv-jellyfin-ws-close"
        ).start()
    for t in (session.reader, session.worker):
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
    _reset_state()
