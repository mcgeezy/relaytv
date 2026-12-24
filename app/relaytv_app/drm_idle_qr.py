# SPDX-License-Identifier: GPL-3.0-only
"""Prepare the phone remote QR for the private DRM idle splash."""

from functools import lru_cache
from ipaddress import IPv6Address, ip_address

from . import config, device_identity, state
from .settings_registry import normalize_idle_qr_size


def payload() -> dict:
    settings = state.get_settings()
    if settings.get("idle_qr_enabled") is False:
        return {}

    # Discovery allows an advertised IP override. Only encode a usable IP,
    # never a request Host header, arbitrary URL, credentials or token.
    # Only the idle tracker may run address discovery. Launch and settings
    # can hold playback locks, so they use the latest cached address.
    host = device_identity.local_ipv4(cached_only=True)
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ip_address(host)
    except ValueError:
        return {}
    if isinstance(address, IPv6Address):
        if address.scope_id:
            return {}
        address = address.ipv4_mapped or address
    if address.is_loopback or address.is_unspecified or address.is_multicast:
        return {}
    if isinstance(address, IPv6Address) and address.is_link_local:
        return {}
    authority = f"[{address}]" if address.version == 6 else str(address)

    return {
        "size": normalize_idle_qr_size(settings.get("idle_qr_size")),
        "rows": _rows(f"http://{authority}:{config.server_port()}/ui"),
    }


@lru_cache(maxsize=1)
def _rows(url: str) -> tuple[str, ...]:
    import qrcode

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    return tuple("".join("1" if bit else "0" for bit in row) for row in qr.get_matrix())
