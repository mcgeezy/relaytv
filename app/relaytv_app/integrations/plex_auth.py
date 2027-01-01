# SPDX-License-Identifier: GPL-3.0-only
"""Plex account linking, renewable device credentials, and server selection."""

from __future__ import annotations

import base64
import copy
from concurrent.futures import Future
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from typing import Callable
import urllib.parse

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .. import state
from ..debug import get_logger
from .plex_client import PlexClient, PlexClientIdentity, PlexError, normalize_server_url


logger = get_logger("plex_auth")

AUTH_STATE_FILE = "plex_auth.json"
AUTH_STATE_VERSION = 1
PLEX_CLOUD_URL = "https://clients.plex.tv"
FLOW_MAX_AGE_SEC = 30 * 60
MAX_LINK_FLOWS = 32
REFRESH_WINDOW_SEC = 24 * 60 * 60
JWT_SCOPE = "username,email,friendly_name,restricted,anonymous,joinedAt"

# Serializes Plex playback startup with account/server lifecycle mutations.
# A play holds this until its stream is loaded and session state is published;
# server selection, unlink, and Plex settings changes use the same boundary.
PLEX_LIFECYCLE_LOCK = threading.RLock()


def playback_active() -> bool:
    """Return whether the published session currently depends on primary Plex auth."""
    with state.SESSION_LOCK:
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if not (
            str(state.SESSION_STATE or "").strip().lower() in {"playing", "paused"}
            and now
            and str(now.get("provider") or "").strip().lower() == "plex"
        ):
            return False
        browse_sid = str(now.get("browse_server_id") or "").strip()
        if browse_sid and browse_sid != "plex_primary":
            return False
        plex_item_id = str(now.get("plex_item_id") or "").strip()
        if plex_item_id.startswith(("ms2~", "ms~")):
            return False
        return True


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: object) -> bytes:
    text = str(value or "").strip()
    if not text:
        raise ValueError("missing key material")
    return base64.urlsafe_b64decode(text + ("=" * (-len(text) % 4)))


class PlexAuthError(PlexError):
    pass


_FileSignature = tuple[int, ...] | None
_Selection = tuple[int, _FileSignature]


def _credentials_changed() -> PlexAuthError:
    return PlexAuthError(
        "plex_credentials_changed",
        "Plex account or server changed while the request was in progress",
        status_code=409,
    )


class PlexAuthStore:
    """Versioned, private Plex credential storage outside settings.json."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or state._state_path(AUTH_STATE_FILE)
        self._lock = threading.RLock()
        self._cached: tuple[tuple[int, ...], dict] | None = None

    def _signature(self) -> _FileSignature:
        try:
            stat = os.stat(self.path)
        except FileNotFoundError:
            return None
        except OSError:
            raise PlexAuthError(
                "plex_auth_state_invalid", "Plex account state could not be read", status_code=500
            ) from None
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def load(self) -> dict:
        with self._lock:
            signature = self._signature()
            if self._cached is not None and self._cached[0] == signature:
                return copy.deepcopy(self._cached[1])
            self._cached = None
            if signature is None:
                return self._empty()
            raw = state._load_json(self.path, None)
            # Never associate credentials with a replacement that raced the read.
            if (
                not isinstance(raw, dict)
                or raw.get("version") != AUTH_STATE_VERSION
                or self._signature() != signature
            ):
                raise PlexAuthError(
                    "plex_auth_state_invalid",
                    "Plex account state could not be read",
                    status_code=500,
                )
            self._cached = (signature, raw)
            return copy.deepcopy(raw)

    def snapshot(self) -> tuple[dict, _FileSignature]:
        """Bind the payload to the file actually read, even across atomic replacement."""
        with self._lock:
            payload = self.load()
            return payload, self._cached[0] if self._cached else None

    def require_current(self, signature: _FileSignature) -> None:
        if signature is None or self._signature() != signature:
            raise _credentials_changed()

    def save_if_current(self, payload: dict, signature: _FileSignature) -> None:
        if signature is None:
            raise _credentials_changed()
        self._save(payload, expected=signature)

    def save(self, payload: dict) -> None:
        self._save(payload, expected=None)

    def _save(self, payload: dict, *, expected: _FileSignature) -> None:
        with self._lock:
            self._cached = None
            document = copy.deepcopy(payload)
            document["version"] = AUTH_STATE_VERSION
            directory = os.path.dirname(self.path) or "."
            tmp = None
            try:
                os.makedirs(directory, exist_ok=True)
                fd, tmp = tempfile.mkstemp(
                    dir=directory, prefix=f".{os.path.basename(self.path)}.", suffix=".tmp"
                )
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(document, stream, ensure_ascii=False, indent=2)
                # Serialize first. All Plex writers lock the stable directory
                # inode only for validation and rename, including external
                # store instances. The credential file's inode changes on save.
                lock_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    if expected is not None:
                        self.require_current(expected)
                    os.replace(tmp, self.path)
                    tmp = None
                finally:
                    os.close(lock_fd)
            except PlexAuthError:
                raise
            except (OSError, TypeError, ValueError) as exc:
                state._record_write_failure(self.path, exc)
                raise PlexAuthError(
                    "plex_auth_state_write_failed",
                    "Plex account state could not be saved",
                    status_code=500,
                ) from None
            finally:
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except FileNotFoundError:
                        pass

    def ensure_device(self) -> dict:
        with self._lock:
            payload = self.load()
            device = payload.get("device")
            if isinstance(device, dict) and device.get("private_key") and device.get("kid"):
                return payload
            private_key = Ed25519PrivateKey.generate()
            private_raw = private_key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
            public_raw = private_key.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
            payload["device"] = {
                "private_key": _b64url(private_raw),
                "public_key": _b64url(public_raw),
                "kid": _b64url(hashlib.sha256(public_raw).digest()),
            }
            self.save(payload)
            return payload

    @staticmethod
    def _empty() -> dict:
        return {
            "version": AUTH_STATE_VERSION,
            "device": {},
            "account": {},
            "server": {},
        }


@dataclass(slots=True)
class _LinkFlow:
    flow_id: str
    browser_secret: str
    pin_id: int
    code: str
    expires_at: float
    generation: int
    claimed_token: str = ""


@dataclass(frozen=True, slots=True)
class PlexServerSession:
    """Credential snapshot scoped to one account/server lifecycle generation."""

    client: PlexClient
    account_id: str
    machine_id: str
    generation: int
    reference_key: bytes
    auth_signature: _FileSignature = None


class PlexAuthManager:
    def __init__(
        self,
        *,
        store: PlexAuthStore | None = None,
        client_identity: PlexClientIdentity | None = None,
        client_factory: Callable[[str, str], PlexClient] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store or PlexAuthStore()
        self._identity = client_identity
        self._client_factory = client_factory or self._default_client_factory
        self._clock = clock
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._flows: dict[str, _LinkFlow] = {}
        self._generation = 0
        self._last_server_test: dict[str, object] = {}
        # Scope negative results to a single selection without retaining its token.
        self._unupgradable_server: _Selection | None = None
        self._upgrade_flight: tuple[_Selection, Future[_Selection]] | None = None

    @property
    def identity(self) -> PlexClientIdentity:
        with self._lock:
            if self._identity is None:
                self._identity = PlexClientIdentity.current()
            return self._identity

    def _default_client_factory(self, base_url: str, token: str) -> PlexClient:
        return PlexClient(base_url, token=token, identity=self.identity)

    def _cloud(self, token: str = "") -> PlexClient:
        return self._client_factory(PLEX_CLOUD_URL, token)

    def start_link(self, browser_secret: str) -> dict[str, object]:
        secret = str(browser_secret or "").strip()
        if not secret:
            raise PlexAuthError(
                "plex_flow_not_bound",
                "Plex account linking must be started from this browser",
                status_code=400,
            )
        with self._lock:
            self._prune_flows_locked()
            generation = self._generation
            auth_state = self.store.ensure_device()
            device = auth_state["device"]
            jwk = {
                "kty": "OKP",
                "crv": "Ed25519",
                "x": str(device["public_key"]),
                "kid": str(device["kid"]),
                "alg": "EdDSA",
            }

        response = self._cloud().post(
            "/api/v2/pins",
            body={"jwk": jwk, "strong": True},
            auth=False,
        )
        if not isinstance(response, dict):
            raise PlexAuthError(
                "plex_invalid_response",
                "Plex returned an unexpected account-link response",
                status_code=502,
            )
        try:
            pin_id = int(response.get("id"))
        except (TypeError, ValueError):
            pin_id = 0
        code = str(response.get("code") or "").strip()
        try:
            expires_in = int(response.get("expiresIn") or FLOW_MAX_AGE_SEC)
        except (TypeError, ValueError):
            expires_in = FLOW_MAX_AGE_SEC
        if pin_id <= 0 or not code:
            raise PlexAuthError(
                "plex_invalid_response",
                "Plex returned an incomplete account-link response",
                status_code=502,
            )
        expires_in = max(1, min(FLOW_MAX_AGE_SEC, expires_in))
        flow = _LinkFlow(
            flow_id=secrets.token_urlsafe(24),
            browser_secret=secret,
            pin_id=pin_id,
            code=code,
            expires_at=self._clock() + expires_in,
            generation=generation,
        )
        with self._lock:
            if generation != self._generation:
                raise PlexAuthError(
                    "plex_flow_cancelled",
                    "Plex account linking was cancelled",
                    status_code=409,
                )
            self._prune_flows_locked()
            # Abandoned links live for half an hour. Drop the oldest rather than
            # refuse, so they cannot keep the operator from linking.
            while len(self._flows) >= MAX_LINK_FLOWS:
                self._flows.pop(next(iter(self._flows)))
            self._flows[flow.flow_id] = flow
        query = urllib.parse.urlencode(
            {
                "clientID": self.identity.client_identifier,
                "code": code,
                "context[device][product]": self.identity.product,
            }
        )
        return {
            "flow_id": flow.flow_id,
            "link_url": f"https://app.plex.tv/auth#?{query}",
            "expires_in": expires_in,
        }

    def poll_link(self, flow_id: str, browser_secret: str) -> dict[str, object]:
        if playback_active():
            raise PlexAuthError(
                "plex_playback_active",
                "Stop Plex playback before linking an account",
                status_code=409,
            )
        flow = self._flow(flow_id, browser_secret)
        with self._lock:
            token = str(flow.claimed_token or "").strip()
        if not token:
            auth_state = self.store.load()
            device_jwt = self._signed_device_jwt(auth_state["device"], nonce=None)
            response = self._cloud().get(
                f"/api/v2/pins/{flow.pin_id}",
                query={"deviceJWT": device_jwt},
                auth=False,
            )
            if not isinstance(response, dict):
                raise PlexAuthError(
                    "plex_invalid_response",
                    "Plex returned an unexpected account-link response",
                    status_code=502,
                )
            token = str(response.get("authToken") or response.get("auth_token") or "").strip()
            if not token:
                return {
                    "linked": False,
                    "pending": True,
                    "expires_in": max(0, int(flow.expires_at - self._clock())),
                }
            with self._lock:
                flow.claimed_token = token

        try:
            user = self._cloud(token).get("/api/v2/user")
        except PlexError as exc:
            if exc.status_code in {401, 403}:
                with self._lock:
                    flow.claimed_token = ""
            raise
        account = self._account_record(token, user)
        if "list_servers" in self.__dict__:
            servers = self.list_servers()
        else:
            servers = self._list_servers_for_token(token)

        with PLEX_LIFECYCLE_LOCK:
            if playback_active():
                raise PlexAuthError(
                    "plex_playback_active",
                    "Stop Plex playback before linking an account",
                    status_code=409,
                )
            with self._lock:
                current = self._flows.get(flow.flow_id)
                if current is not flow or flow.generation != self._generation:
                    raise PlexAuthError(
                        "plex_flow_cancelled",
                        "Plex account linking was cancelled",
                        status_code=409,
                    )
                latest = self.store.load()
                latest["account"] = account
                latest["server"] = {}
                self.store.save(latest)
                self._flows.pop(flow.flow_id, None)
                self._generation += 1
                self._last_server_test = {}
                self._unupgradable_server = None
        return {
            "linked": True,
            "pending": False,
            "account": self._public_account(account),
            "servers": servers,
        }

    def cancel_link(self, flow_id: str, browser_secret: str) -> dict[str, bool]:
        flow = self._flow(flow_id, browser_secret)
        with self._lock:
            self._flows.pop(flow.flow_id, None)
        return {"cancelled": True}

    def disconnect(self) -> dict[str, bool]:
        with PLEX_LIFECYCLE_LOCK:
            with self._lock:
                try:
                    payload = self.store.load()
                except PlexAuthError as exc:
                    if exc.code != "plex_auth_state_invalid":
                        raise
                    payload = self.store._empty()
                payload["account"] = {}
                payload["server"] = {}
                self.store.save(payload)
                self._generation += 1
                self._flows.clear()
                self._last_server_test = {}
                self._unupgradable_server = None
            state.update_settings({"plex_server_machine_id": ""})
            return {"linked": False}

    def refresh_token(self, *, force: bool = False) -> bool:
        with self._refresh_lock:
            return self._refresh_token_serialized(force=force)

    def _token_current(self, account: dict) -> bool:
        return bool(str(account.get("auth_token") or "").strip()) and (
            float(account.get("expires_at") or 0) > self._clock() + REFRESH_WINDOW_SEC
        )

    def _refresh_token_serialized(self, *, force: bool) -> bool:
        with self._lock:
            generation = self._generation
            payload, signature = self.store.snapshot()
            account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
            token = str(account.get("auth_token") or "").strip()
            if not token:
                raise PlexAuthError(
                    "plex_not_authenticated",
                    "Plex account is not linked",
                    status_code=503,
                )
            if not force and self._token_current(account):
                return False
            device = payload.get("device") if isinstance(payload.get("device"), dict) else {}

        nonce_response = self._cloud().get("/api/v2/auth/nonce", auth=False)
        nonce = str(nonce_response.get("nonce") if isinstance(nonce_response, dict) else "")
        if not nonce:
            raise PlexAuthError(
                "plex_invalid_response",
                "Plex returned an incomplete token-refresh response",
                status_code=502,
            )
        device_jwt = self._signed_device_jwt(device, nonce=nonce)
        token_response = self._cloud().post(
            "/api/v2/auth/token",
            body={"jwt": device_jwt},
            auth=False,
        )
        refreshed = str(
            token_response.get("auth_token") if isinstance(token_response, dict) else ""
        ).strip()
        if not refreshed:
            raise PlexAuthError(
                "plex_invalid_response",
                "Plex returned an incomplete token-refresh response",
                status_code=502,
            )
        user = self._cloud(refreshed).get("/api/v2/user")
        account_record = self._account_record(refreshed, user)
        with self._lock:
            if generation != self._generation:
                raise PlexAuthError(
                    "plex_credentials_changed",
                    "Plex account changed while credentials were refreshing",
                    status_code=409,
                )
            payload["account"] = account_record
            self.store.save_if_current(payload, signature)
            self._unupgradable_server = None
        return True

    def _list_servers_for_token(self, token: str) -> list[dict[str, object]]:
        resources = self._cloud(token).get(
            "/api/v2/resources",
            query={"includeHttps": 1, "includeRelay": 1, "includeIPv6": 1},
        )
        return [self._public_server(resource) for resource in self._server_resources(resources)]

    def list_servers(self) -> list[dict[str, object]]:
        self.refresh_token(force=False)
        payload = self.store.load()
        account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
        token = str(account.get("auth_token") or "")
        return self._list_servers_for_token(token)

    @staticmethod
    def _looks_like_jwt(token: object) -> bool:
        parts = str(token or "").strip().split(".")
        return len(parts) == 3 and all(parts)

    def _server_device_token(self, account_token: str, machine_id: str) -> str:
        """Return Plex's server-scoped token when a JWT account is linked."""
        devices = self._cloud(account_token).get("/api/v2/devices")
        if not isinstance(devices, list):
            return ""
        for device in devices:
            if not isinstance(device, dict):
                continue
            if str(device.get("clientIdentifier") or "") != machine_id:
                continue
            token = str(device.get("token") or device.get("accessToken") or "").strip()
            if token and not self._looks_like_jwt(token):
                return token
        return ""

    def _upgrade_selected_server_token(
        self,
        *,
        generation: int,
        signature: _FileSignature,
        payload: dict,
    ) -> tuple[str, int, _FileSignature]:
        server = payload["server"]
        server_token = str(server["access_token"])
        if not self._looks_like_jwt(server_token):
            return server_token, generation, signature
        # Shared servers are absent from the account's device list. Avoid a
        # cloud round trip on every artwork request after a definitive miss.
        selection = (generation, signature)
        with self._lock:
            if self._unupgradable_server == selection:
                return server_token, generation, signature
            flight = self._upgrade_flight
            if flight is None or flight[0] != selection:
                if generation != self._generation:
                    raise _credentials_changed()
                self.store.require_current(signature)
                future: Future[_Selection] = Future()
                self._upgrade_flight = (selection, future)
            else:
                future = flight[1]

        if flight is not None and flight[0] == selection:
            # Wait outside the manager lock. Only a verified publication for
            # this exact input snapshot can supply a successor generation.
            resolved_generation, resolved_signature = future.result()
            with self._lock:
                latest, current = self.store.snapshot()
                if resolved_generation != self._generation or current != resolved_signature:
                    raise _credentials_changed()
                return str(latest["server"]["access_token"]), resolved_generation, current

        try:
            token, resolved_generation, resolved_signature = self._perform_server_upgrade(
                generation, signature, payload
            )
        except BaseException as exc:
            with self._lock:
                if self._upgrade_flight == (selection, future):
                    self._upgrade_flight = None
            future.set_exception(exc)
            raise
        # Keep only a successful transition's file identities (no tokens) so
        # a concurrent caller finishing DNS late can join the same upgrade.
        with self._lock:
            if resolved_generation == generation and self._upgrade_flight == (selection, future):
                self._upgrade_flight = None
        future.set_result((resolved_generation, resolved_signature))
        return token, resolved_generation, resolved_signature

    def _perform_server_upgrade(
        self, generation: int, signature: _FileSignature, payload: dict
    ) -> tuple[str, int, _FileSignature]:
        server = payload["server"]
        server_token = str(server["access_token"])
        selection = (generation, signature)
        machine_id = str(server["machine_id"])
        account_token = str(payload["account"]["auth_token"])
        try:
            upgraded = self._server_device_token(account_token, machine_id)
        except PlexError:
            logger.warning("plex_server_token_upgrade_unavailable reason=devices_unreadable")
            return server_token, generation, signature

        with self._lock:
            # Reselecting the same machine can change its URL. Never adopt a
            # newer generation's token into the client built for the old URL.
            if generation != self._generation:
                raise _credentials_changed()
            if not upgraded:
                self.store.require_current(signature)
                self._unupgradable_server = selection
            else:
                server["access_token"] = upgraded
                self.store.save_if_current(payload, signature)
                self._generation += 1
                self._unupgradable_server = None
                saved, signature = self.store.snapshot()
                if saved != payload:
                    raise _credentials_changed()
                return upgraded, self._generation, signature
        logger.warning(
            "plex_server_token_upgrade_unavailable reason=no_matching_device machine_id=%s",
            machine_id,
        )
        return server_token, generation, signature

    def selected_server_session(self) -> PlexServerSession:
        settings = state.get_settings()
        if not bool(settings.get("plex_enabled", False)):
            raise PlexAuthError(
                "plex_disabled",
                "Enable Plex in Settings first",
                status_code=503,
            )
        with self._lock:
            generation = self._generation
            payload, signature = self.store.snapshot()
            account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
        # Valid credentials need only one coherent snapshot. Never wait for
        # the refresh lock or perform cloud I/O while holding the manager lock.
        if not self._token_current(account):
            self.refresh_token(force=False)
            with self._lock:
                if generation != self._generation:
                    raise PlexAuthError(
                        "plex_credentials_changed",
                        "Plex account or server changed while credentials were refreshing",
                        status_code=409,
                    )
                payload, signature = self.store.snapshot()
                account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
                if not str(account.get("auth_token") or "").strip():
                    raise _credentials_changed()
        server = payload.get("server") if isinstance(payload.get("server"), dict) else {}
        device = payload.get("device") if isinstance(payload.get("device"), dict) else {}
        server_url = str(server.get("server_url") or "")
        server_token = str(server.get("access_token") or "")
        machine_id = str(server.get("machine_id") or "")
        account_id = str(account.get("id") or "")
        if not server_url or not server_token or not machine_id:
            raise PlexAuthError(
                "plex_server_not_selected",
                "Choose a Plex Media Server first",
                status_code=503,
            )
        try:
            private_key = _b64url_decode(device.get("private_key"))
        except ValueError:
            raise PlexAuthError(
                "plex_auth_state_invalid",
                "Plex device credentials could not be read",
                status_code=500,
            ) from None
        try:
            server_url = normalize_server_url(server_url)
        except ValueError:
            raise PlexAuthError(
                "plex_server_invalid",
                "The configured Plex server address is invalid",
                status_code=400,
            ) from None
        server_token, generation, signature = self._upgrade_selected_server_token(
            generation=generation, signature=signature, payload=payload
        )
        client = self._client_factory(server_url, server_token)
        # DNS, device-token upgrade and client construction can each outlive
        # a disconnect or reselection. Do not hand out the old client.
        with self._lock:
            if generation != self._generation:
                raise PlexAuthError(
                    "plex_credentials_changed",
                    "Plex account or server changed while opening the session",
                    status_code=409,
                )
            self.store.require_current(signature)
        return PlexServerSession(
            auth_signature=signature,
            client=client,
            account_id=account_id,
            machine_id=machine_id,
            generation=generation,
            reference_key=hashlib.sha256(b"relaytv-plex-reference-v1\0" + private_key).digest(),
        )

    def assert_server_session_current(self, session: PlexServerSession) -> None:
        if not bool(state.get_settings().get("plex_enabled", False)):
            raise PlexAuthError(
                "plex_credentials_changed",
                "Plex settings changed while the request was in progress",
                status_code=409,
            )
        with self._lock:
            payload, signature = self.store.snapshot()
            account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
            server = payload.get("server") if isinstance(payload.get("server"), dict) else {}
            if (
                session.generation != self._generation
                or session.auth_signature != signature
                or session.account_id != str(account.get("id") or "")
                or session.machine_id != str(server.get("machine_id") or "")
            ):
                raise _credentials_changed()

    def select_server(self, machine_id: str) -> dict[str, object]:
        requested = str(machine_id or "").strip()
        if not requested:
            raise PlexAuthError(
                "plex_server_required",
                "Choose a Plex Media Server",
                status_code=400,
            )
        self.refresh_token(force=False)
        with self._lock:
            generation = self._generation
            payload, signature = self.store.snapshot()
            account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
            account_token = str(account.get("auth_token") or "")
        resources = self._cloud(account_token).get(
            "/api/v2/resources",
            query={"includeHttps": 1, "includeRelay": 1, "includeIPv6": 1},
        )
        resource = next(
            (
                item
                for item in self._server_resources(resources)
                if str(item.get("clientIdentifier") or "") == requested
            ),
            None,
        )
        if resource is None:
            raise PlexAuthError(
                "plex_server_not_found",
                "The selected Plex Media Server is no longer available to this account",
                status_code=404,
            )
        server_token = str(resource.get("accessToken") or "").strip()
        if not server_token:
            raise PlexAuthError(
                "plex_server_unauthorized",
                "Plex did not provide access to the selected server",
                status_code=403,
            )
        if self._looks_like_jwt(server_token):
            try:
                server_token = self._server_device_token(account_token, requested) or server_token
            except PlexError:
                pass

        last_error: PlexError | None = None
        for connection in self._connection_candidates(resource):
            try:
                client = self._client_factory(str(connection["uri"]), server_token)
                with self._lock:
                    if generation != self._generation:
                        raise _credentials_changed()
                    self.store.require_current(signature)
                identity = client.get("/identity")
                container = identity.get("MediaContainer") if isinstance(identity, dict) else None
                actual = str(
                    container.get("machineIdentifier") if isinstance(container, dict) else ""
                )
                if actual != requested:
                    continue
            except (PlexError, ValueError) as exc:
                if isinstance(exc, PlexError):
                    if exc.code == "plex_credentials_changed":
                        raise
                    last_error = exc
                continue
            server_record = {
                "machine_id": requested,
                "name": str(resource.get("name") or "Plex Media Server"),
                "server_url": str(connection["uri"]),
                "access_token": server_token,
                "local": bool(connection.get("local")),
                "relay": bool(connection.get("relay")),
                "secure": str(connection["uri"]).lower().startswith("https://"),
            }
            with PLEX_LIFECYCLE_LOCK:
                # Playback may have started while discovery and identity probes ran.
                if playback_active():
                    raise PlexAuthError(
                        "plex_playback_active",
                        "Stop Plex playback before changing the selected server",
                        status_code=409,
                    )
                with self._lock:
                    if generation != self._generation:
                        raise PlexAuthError(
                            "plex_credentials_changed",
                            "Plex account changed while the server was being selected",
                            status_code=409,
                        )
                    payload["server"] = server_record
                    self.store.save_if_current(payload, signature)
                    self._unupgradable_server = None
                    self._generation += 1
                    self._last_server_test = {
                        "reachable": True,
                        "version": str(container.get("version") or ""),
                        "tested_at": int(self._clock()),
                    }
                state.update_settings({"plex_server_machine_id": requested})
                return self._public_selected_server(server_record)
        if last_error is not None:
            raise last_error
        raise PlexAuthError(
            "plex_server_identity_mismatch",
            "No advertised connection matched the selected Plex server",
            status_code=502,
        )

    def test_selected_server(self) -> dict[str, object]:
        with self._lock:
            generation = self._generation
            payload, signature = self.store.snapshot()
            server = payload.get("server") if isinstance(payload.get("server"), dict) else {}
            url = str(server.get("server_url") or "")
            token = str(server.get("access_token") or "")
            machine_id = str(server.get("machine_id") or "")
        if not url or not token or not machine_id:
            raise PlexAuthError(
                "plex_server_not_selected",
                "Choose a Plex Media Server first",
                status_code=503,
            )
        try:
            url = normalize_server_url(url)
        except ValueError:
            raise PlexAuthError(
                "plex_server_invalid",
                "The configured Plex server address is invalid",
                status_code=400,
            ) from None
        client = self._client_factory(url, token)
        with self._lock:
            if generation != self._generation:
                raise _credentials_changed()
            self.store.require_current(signature)
        identity = client.get("/identity")
        container = identity.get("MediaContainer") if isinstance(identity, dict) else None
        actual = str(container.get("machineIdentifier") if isinstance(container, dict) else "")
        if actual != machine_id:
            raise PlexAuthError(
                "plex_server_identity_mismatch",
                "The configured address belongs to a different Plex server",
                status_code=502,
            )
        result = {
            "reachable": True,
            "version": str(container.get("version") or ""),
            "tested_at": int(self._clock()),
        }
        with self._lock:
            if generation != self._generation:
                raise _credentials_changed()
            self.store.require_current(signature)
            self._last_server_test = result
        return dict(result)

    def status(self) -> dict[str, object]:
        payload = self.store.load()
        account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
        server = payload.get("server") if isinstance(payload.get("server"), dict) else {}
        linked = bool(account.get("auth_token"))
        selected = bool(server.get("machine_id") and server.get("access_token"))
        settings = state.get_settings()
        with self._lock:
            active_flows = sum(
                1 for flow in self._flows.values() if flow.expires_at > self._clock()
            )
            last_test = dict(self._last_server_test)
        return {
            "enabled": bool(settings.get("plex_enabled", False)),
            "linked": linked,
            "account": self._public_account(account) if linked else None,
            "token_expires_at": int(float(account.get("expires_at") or 0)) or None,
            "server_selected": selected,
            "server": self._public_selected_server(server) if selected else None,
            # A JWT still in the server slot means the upgrade to a
            # machine-matched server token never happened. Browsing works;
            # playback will fail at PMS without saying why.
            "server_token_unresolved": bool(
                selected and self._looks_like_jwt(server.get("access_token"))
            ),
            "link_in_progress": active_flows > 0,
            "last_server_test": last_test or None,
        }

    def _flow(self, flow_id: str, browser_secret: str) -> _LinkFlow:
        with self._lock:
            self._prune_flows_locked()
            flow = self._flows.get(str(flow_id or ""))
            if flow is None:
                raise PlexAuthError(
                    "plex_flow_expired",
                    "Plex account linking expired; start again",
                    status_code=410,
                )
            if not secrets.compare_digest(
                flow.browser_secret,
                str(browser_secret or ""),
            ):
                raise PlexAuthError(
                    "plex_flow_not_bound",
                    "Plex account linking must finish in the browser that started it",
                    status_code=403,
                )
            return flow

    def _prune_flows_locked(self) -> None:
        now = self._clock()
        self._flows = {
            flow_id: flow for flow_id, flow in self._flows.items() if flow.expires_at > now
        }

    def _signed_device_jwt(self, device: dict, *, nonce: str | None) -> str:
        try:
            private = Ed25519PrivateKey.from_private_bytes(
                _b64url_decode(device.get("private_key"))
            )
            kid = str(device["kid"])
        except (KeyError, TypeError, ValueError):
            raise PlexAuthError(
                "plex_auth_state_invalid",
                "Plex device credentials could not be read",
                status_code=500,
            ) from None
        now = int(self._clock())
        claims: dict[str, object] = {
            "aud": "plex.tv",
            "iss": self.identity.client_identifier,
            "iat": now,
            "exp": now + 5 * 60,
        }
        if nonce:
            claims["nonce"] = nonce
            claims["scope"] = JWT_SCOPE
        return jwt.encode(
            claims,
            private,
            algorithm="EdDSA",
            headers={"kid": kid, "alg": "EdDSA", "typ": "JWT"},
        )

    @staticmethod
    def _account_record(token: str, user: object) -> dict[str, object]:
        details = user if isinstance(user, dict) else {}
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            claims = {}
        try:
            expires_at = int(claims.get("exp") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        return {
            "auth_token": token,
            "expires_at": expires_at,
            "id": str(details.get("id") or claims.get("sub") or ""),
            "username": str(details.get("username") or claims.get("username") or ""),
            "friendly_name": str(
                details.get("friendlyName")
                or details.get("title")
                or claims.get("friendly_name")
                or ""
            ),
        }

    @staticmethod
    def _public_account(account: dict) -> dict[str, object]:
        return {
            "id": str(account.get("id") or ""),
            "username": str(account.get("username") or ""),
            "friendly_name": str(account.get("friendly_name") or ""),
        }

    @staticmethod
    def _server_resources(resources: object) -> list[dict]:
        if not isinstance(resources, list):
            raise PlexAuthError(
                "plex_invalid_response",
                "Plex returned an unexpected server list",
                status_code=502,
            )
        out: list[dict] = []
        for item in resources:
            if not isinstance(item, dict):
                continue
            provides = {
                part.strip().lower()
                for part in str(item.get("provides") or "").split(",")
                if part.strip()
            }
            if "server" in provides:
                out.append(item)
        return out

    @staticmethod
    def _connection_candidates(resource: dict) -> list[dict[str, object]]:
        candidates: list[dict[str, object]] = []
        for raw in resource.get("connections") or []:
            if not isinstance(raw, dict) or bool(raw.get("relay")):
                continue
            try:
                uri = normalize_server_url(raw.get("uri"))
            except ValueError:
                continue
            if not uri:
                continue
            candidates.append(
                {
                    "uri": uri,
                    "local": bool(raw.get("local")),
                    "relay": bool(raw.get("relay")),
                }
            )
        candidates.sort(
            key=lambda item: (
                not bool(item["local"]),
                not str(item["uri"]).lower().startswith("https://"),
            )
        )
        return candidates

    @classmethod
    def _public_server(cls, resource: dict) -> dict[str, object]:
        connections = cls._connection_candidates(resource)
        return {
            "machine_id": str(resource.get("clientIdentifier") or ""),
            "name": str(resource.get("name") or "Plex Media Server"),
            "owned": bool(resource.get("owned")),
            "presence": bool(resource.get("presence")),
            "connections": [
                {
                    "uri": str(connection["uri"]),
                    "local": bool(connection["local"]),
                    "secure": str(connection["uri"]).lower().startswith("https://"),
                }
                for connection in connections
            ],
        }

    @staticmethod
    def _public_selected_server(server: dict) -> dict[str, object]:
        return {
            "machine_id": str(server.get("machine_id") or ""),
            "name": str(server.get("name") or "Plex Media Server"),
            "server_url": str(server.get("server_url") or ""),
            "local": bool(server.get("local")),
            "relay": bool(server.get("relay")),
            "secure": bool(server.get("secure")),
        }


auth_manager = PlexAuthManager()
