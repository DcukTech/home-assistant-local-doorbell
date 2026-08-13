"""HA-owned status model assembled from native doorbell channels."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import math
import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout


NATIVE_STATUS_TIMEOUT_SECONDS = 1.5
NATIVE_MEDIA_READY_TIMEOUT_SECONDS = 20.0
NATIVE_MEDIA_READY_INTERVAL_SECONDS = 0.5
MAINTENANCE_CONTROL_PORT = 8022
MAINTENANCE_CONTROL_TIMEOUT_SECONDS = 2.0


class NativeMaintenanceError(RuntimeError):
    """The device-native maintenance control rejected or lost a request."""


def native_media_status_ready(media_status: dict[str, Any]) -> bool:
    """Return whether the device daemon has all native media peers attached."""
    return media_status.get("service") == "m500-native" and all(
        media_status.get(peer) is True
        for peer in ("video_source", "audio_source", "talk_peer")
    )


def _status_dict(status) -> dict[str, Any]:
    return {
        "listening": status.listening,
        "port": status.port,
        "connections": status.connections,
        "peers": list(status.peers),
    }


def build_native_status(
    cmd_status,
    wow_status,
    media_status: dict,
    *,
    session_expected: bool = False,
    maintenance_status: dict[str, Any] | None = None,
    fallback_device_ip: str | None = None,
) -> dict:
    """Build the coordinator payload expected by existing HA entities."""
    message = cmd_status.last_device_status or {}
    info = message.get("info", {}) if isinstance(message, dict) else {}
    if not isinstance(info, dict):
        info = {}

    device_ip = cmd_status.last_peer
    if device_ip is None and wow_status.peers:
        device_ip = wow_status.peers[-1]
    if device_ip is None:
        device_ip = fallback_device_ip
    native_http_ready = media_status.get("service") == "m500-native"
    native_media_ready = native_media_status_ready(media_status)
    sidecar: dict[str, Any] = {
        "transport": "device-native",
        "device_ip": device_ip,
        "listeners": {
            "native_rtsp_8554": native_media_ready,
            "native_http_8080": native_http_ready,
        },
        "native_status": media_status,
        "captures": {},
    }
    if device_ip:
        sidecar.update(
            {
                "rtsp_video_url": f"rtsp://{device_ip}:8554/live",
                "rtsp_av_url": f"rtsp://{device_ip}:8554/live",
                "snapshot_url": f"http://{device_ip}:8080/snapshot.jpg",
                "status_url": f"http://{device_ip}:8080/api/v1/status",
            }
        )

    received_at = cmd_status.last_device_status_at
    return {
        "ok": True,
        "stream": {
            "viewer": {
                "running": native_media_ready or session_expected,
                "transport": "device-native",
                "device_ip": device_ip,
            },
            "sidecar": sidecar,
        },
        "device": {
            "available": bool(message),
            "received_at": received_at,
            "received_at_local": (
                datetime.fromtimestamp(received_at, UTC).isoformat()
                if received_at is not None
                else None
            ),
            "peer": device_ip,
            "what": message.get("what") if isinstance(message, dict) else None,
            "info": info,
            "raw": message,
        },
        "native": {
            "command": {
                **_status_dict(cmd_status),
                "last_peer": cmd_status.last_peer,
                "last_device_status_at": cmd_status.last_device_status_at,
                "connection_generation": cmd_status.connection_generation,
                "last_device_status_generation": (
                    cmd_status.last_device_status_generation
                ),
            },
            "wow": {
                **_status_dict(wow_status),
                "reports": wow_status.reports,
                "last_report_at": wow_status.last_report_at,
                "wakes": wow_status.wakes,
                "last_wake_sent_at": wow_status.last_wake_sent_at,
                "verified_pir_generation": wow_status.verified_pir_generation,
                "last_verified_pir_at": wow_status.last_verified_pir_at,
                "last_verified_pir_source": wow_status.last_verified_pir_source,
            },
            "maintenance_ssh": maintenance_status
            or {
                "state": "closed",
                "device_ip": device_ip,
                "port": 22,
                "control_port": MAINTENANCE_CONTROL_PORT,
                "remaining_seconds": 0,
                "expires_at": None,
            },
        },
    }


class NativeStatusProvider:
    """Poll only the device itself; command and WOW state are in memory."""

    def __init__(
        self,
        session: ClientSession,
        cmd_server,
        wow_server,
        fallback_device_ip: str | None = None,
    ) -> None:
        self._session = session
        self._cmd_server = cmd_server
        self._wow_server = wow_server
        self._fallback_device_ip = fallback_device_ip
        self._media_probe_until = 0.0
        self._maintenance_peer: str | None = None
        self._maintenance_deadline = 0.0
        self._maintenance_expires_at: str | None = None

    def mark_media_active(self, seconds: float) -> None:
        """Allow native media probes during a bounded fallback session."""
        self._media_probe_until = max(
            self._media_probe_until,
            time.monotonic() + max(0.0, seconds),
        )

    def clear_media_active(self) -> None:
        self._media_probe_until = 0.0

    def clear_maintenance_ssh(self) -> None:
        """Clear HA's bounded maintenance-window diagnostic latch."""
        self._maintenance_deadline = 0.0
        self._maintenance_expires_at = None

    @property
    def maintenance_status(self) -> dict[str, Any]:
        """Return the HA-observed bounded SSH request state."""
        remaining = max(0, math.ceil(self._maintenance_deadline - time.monotonic()))
        if remaining == 0:
            self._maintenance_deadline = 0.0
            self._maintenance_expires_at = None
        return {
            "state": "open" if remaining else "closed",
            "device_ip": self._maintenance_peer,
            "port": 22,
            "control_port": MAINTENANCE_CONTROL_PORT,
            "remaining_seconds": remaining,
            "expires_at": self._maintenance_expires_at,
        }

    @property
    def media_active(self) -> bool:
        """Return whether HA still owns a bounded media session."""
        return time.monotonic() < self._media_probe_until

    async def async_status(self) -> dict:
        cmd_status = self._cmd_server.status()
        wow_status = self._wow_server.status()
        media_status: dict = {}
        device_ip = cmd_status.last_peer
        if device_ip is None and wow_status.peers:
            device_ip = wow_status.peers[-1]
        if device_ip is None:
            device_ip = self._fallback_device_ip
        session_expected = self.media_active
        should_probe = bool(cmd_status.connections) or session_expected
        if should_probe and device_ip:
            media_status = await self._fetch_media_status(device_ip)
        return build_native_status(
            cmd_status,
            wow_status,
            media_status,
            session_expected=session_expected,
            maintenance_status=self.maintenance_status,
            fallback_device_ip=self._fallback_device_ip,
        )

    async def async_wait_for_media_ready(
        self,
        device_ip: str,
        timeout_seconds: float = NATIVE_MEDIA_READY_TIMEOUT_SECONDS,
    ) -> bool:
        """Wait for native peers without opening the single-client RTSP socket."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_seconds)
        while loop.time() < deadline:
            status = await self._fetch_media_status(device_ip)
            if native_media_status_ready(status):
                return True
            await asyncio.sleep(NATIVE_MEDIA_READY_INTERVAL_SECONDS)
        return False

    async def async_start_maintenance_ssh(
        self, device_ip: str, seconds: int
    ) -> dict[str, Any]:
        """Open one key-only SSH window through the device-native control."""
        payload = await self._maintenance_request(
            device_ip,
            f"/api/v1/maintenance/ssh/start?seconds={seconds}",
        )
        if payload.get("started") is True:
            self._maintenance_peer = device_ip
            self._maintenance_deadline = time.monotonic() + seconds
            self._maintenance_expires_at = datetime.fromtimestamp(
                time.time() + seconds, UTC
            ).isoformat()
        return payload

    async def async_stop_maintenance_ssh(self, device_ip: str) -> dict[str, Any]:
        """Close the current key-only SSH window, if one exists."""
        payload = await self._maintenance_request(
            device_ip,
            "/api/v1/maintenance/ssh/stop",
        )
        if payload.get("stopped") is True:
            self.clear_maintenance_ssh()
        return payload

    async def _maintenance_request(
        self, device_ip: str, path: str
    ) -> dict[str, Any]:
        try:
            async with self._session.post(
                f"http://{device_ip}:{MAINTENANCE_CONTROL_PORT}{path}",
                headers={"Accept": "application/json"},
                timeout=ClientTimeout(total=MAINTENANCE_CONTROL_TIMEOUT_SECONDS),
            ) as response:
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, TypeError):
                    payload = {}
                if response.status != 200:
                    reason = payload.get("error") if isinstance(payload, dict) else None
                    raise NativeMaintenanceError(
                        reason or f"device maintenance control returned {response.status}"
                    )
        except NativeMaintenanceError:
            raise
        except (ClientError, TimeoutError) as error:
            raise NativeMaintenanceError(
                "device maintenance control is unreachable"
            ) from error
        if not isinstance(payload, dict):
            raise NativeMaintenanceError("device maintenance control returned invalid data")
        return payload

    async def _fetch_media_status(self, device_ip: str) -> dict:
        try:
            async with self._session.get(
                f"http://{device_ip}:8080/api/v1/status",
                headers={"Accept": "application/json"},
                timeout=ClientTimeout(total=NATIVE_STATUS_TIMEOUT_SECONDS),
            ) as response:
                if response.status != 200:
                    return {}
                payload = await response.json()
        except (ClientError, TimeoutError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}
