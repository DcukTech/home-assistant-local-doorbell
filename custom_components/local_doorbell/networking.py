"""Pure helpers for portable LAN discovery and registration setup."""

from __future__ import annotations

import ipaddress
from typing import Any, Iterable
from urllib.parse import urlsplit


DOORBELL_MAC_PREFIX = "10b550"


def normalize_mac(value: str | None) -> str | None:
    """Return a compact lower-case MAC address, or None when invalid."""
    if not value:
        return None
    compact = "".join(character for character in value.lower() if character.isalnum())
    if len(compact) != 12 or any(character not in "0123456789abcdef" for character in compact):
        return None
    return compact


def is_supported_doorbell_mac(value: str | None) -> bool:
    """Return whether DHCP reported the MAC family proven on these devices."""
    compact = normalize_mac(value)
    return compact is not None and compact.startswith(DOORBELL_MAC_PREFIX)


def _usable_ipv4(value: str | None) -> str | None:
    if not value:
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if (
        address.version != 4
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
    ):
        return None
    return str(address)


def _internal_url_host(internal_url: str | None) -> str | None:
    if not internal_url:
        return None
    parsed = urlsplit(internal_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if all(
            character.isascii() and (character.isalnum() or character in ".-")
            for character in host
        ):
            return host
        return None
    return _usable_ipv4(str(address))


def registration_host_candidates(
    internal_url: str | None,
    adapters: Iterable[dict[str, Any]],
) -> tuple[str, ...]:
    """Return reachable HA LAN identities in deterministic preference order."""
    candidates: list[str] = []
    configured_host = _internal_url_host(internal_url)
    if configured_host is not None:
        candidates.append(configured_host)

    ranked: list[tuple[int, str]] = []
    for adapter in adapters:
        if adapter.get("enabled") is False:
            continue
        rank = 0 if adapter.get("default") else 1
        for address_info in adapter.get("ipv4", ()):
            address = _usable_ipv4(address_info.get("address"))
            if address is not None:
                ranked.append((rank, address))

    for _rank, address in sorted(ranked, key=lambda item: (item[0], item[1])):
        if address not in candidates:
            candidates.append(address)
    return tuple(candidates)


def select_registration_host(
    internal_url: str | None,
    adapters: Iterable[dict[str, Any]],
) -> str:
    """Select the best current HA LAN identity without a compiled default."""
    candidates = registration_host_candidates(internal_url, adapters)
    return candidates[0] if candidates else ""
