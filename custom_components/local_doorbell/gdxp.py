"""Native HA-owned replacement for the PC's api.v2.gdxp.com stand-in.

Ports route_e/local_server/fake_gdxp.py's registration/config responses
(device_check, device_replenish_v3, get_oss_config_v3, check_chip,
device_ota_latest) into a small HTTPS server. Port 9443 is the conflict-free
default because HA hosts commonly reserve 443 for another service. The device's
HTTP client requires the HTTP/1.0 response framing used by the vendor-compatible
reference server, so this listener intentionally does not use aiohttp's HTTP/1.1
server. As with cmd.py, every response is built fresh per-request from the
connecting device's own view of this host (no hardcoded PC/LAN IP), and OTA is
never advertised here -- OTA delivery is the HA-owned push_ota service (opcode
131095) over the command channel, not this legacy HTTP poll path.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email.utils import formatdate
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import ssl
import string
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 9443
HTTP_HEADER_LIMIT = 16 * 1024
HTTP_BODY_LIMIT = 64 * 1024
JPEG_UPLOAD_BODY_LIMIT = 2 * 1024 * 1024
HTTP_READ_TIMEOUT_SECONDS = 5.0
OTA_PATH_PREFIX = "/_local_doorbell_ota/"
OTA_SERVED_FILENAME = "fw.bin"
MAX_OTA_ARTIFACT_BYTES = 8 * 1024 * 1024
BATTERY_UPDATE_PATH_PREFIX = "/device_update_battery_level_v3/"
FILE_NOTIFICATION_PATH = "/file_notification"
FILE_NOTIFICATION_RETRY_WINDOW_SECONDS = 5.0
PIR_DIRECT_FALLBACK_SECONDS = 8.0
PIR_EVENT_COHERENCE_WINDOW_SECONDS = 30.0
PIR_IMAGE_FRESHNESS_SECONDS = 30.0
LOCAL_OSS_BUCKET = "local-doorbell"
PAIRING_PATH_PREFIX = "/device_replenish_v3/"
PAIRING_TOKEN_LENGTH = 8
PAIRING_TOKEN_ALPHABET = string.ascii_lowercase + string.digits
MIN_PAIRING_TTL_SECONDS = 30
MAX_PAIRING_TTL_SECONDS = 900
PAIRING_SIGNATURE_SALT = "EKDB_ni&Hb&Zt&zz^7qn9"
PAIRING_FAILED_RESPONSE = {
    "resultCode": -1,
    "msg": "pairing session unavailable",
    "content": [],
}

_PAIRING_FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_PAIRING_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_PAIRING_SIGNATURE_PATTERN = re.compile(r"^[0-9a-fA-F]{32}$")


@dataclass(frozen=True)
class GdxpStatus:
    listening: bool
    port: int
    ota_armed: bool
    ota_size: int | None
    ota_sha256: str | None
    ota_expires_in: int | None
    ota_state: str
    ota_progress: int | None
    ota_updated_at: float | None
    ota_served_at: float | None
    ota_last_error: str | None
    pairing_armed: bool
    pairing_expires_in: int | None
    pairing_claimed_udid: str | None
    pairing_claimed_chipdid: str | None
    pairing_claimed_mcu_version: str | None
    pairing_claimed_soc_version: str | None
    pairing_claimed_hardware_category: str | None
    request_count: int
    request_counts: tuple[tuple[str, int], ...]
    last_request_endpoint: str | None
    last_request_at: float | None
    battery_update_requests: int
    last_battery_update_at: float | None
    last_battery_percent: int | None
    last_battery_flag: int | None
    pir_event_generation: int
    last_pir_event_at: float | None
    last_pir_event_has_image: bool
    pir_image_received_at: float | None
    pir_image_size: int | None
    pir_image_sha256: str | None


@dataclass(frozen=True)
class PairingSession:
    token: str
    expires_at: float


@dataclass(frozen=True)
class OtaArtifact:
    path: str
    filename: str
    payload: bytes
    sha256: str
    expires_at: float


def _local_ip(writer: asyncio.StreamWriter) -> str:
    sock = writer.get_extra_info("sockname")
    return sock[0] if sock else "0.0.0.0"


def _https_origin(ip: str, port: int) -> str:
    return f"https://{ip}" if port == 443 else f"https://{ip}:{port}"


def build_local_oss_setting(ip: str, registration_port: int) -> dict:
    """Advertise HA's bounded local upload receiver as the OSS target."""
    return {
        "bucket": LOCAL_OSS_BUCKET,
        "endpoint": _https_origin(ip, registration_port),
        "ossFromId": 9,
    }


def build_check_server_ip_response(
    ip: str,
    cmd_port: int,
    wow_port: int,
    registration_port: int = DEFAULT_PORT,
) -> dict:
    now = time.time()
    https_ip = _https_origin(ip, registration_port)
    http_ip = f"http://{ip}"
    oss_setting = build_local_oss_setting(ip, registration_port)
    return {
        "resultCode": 0,
        "msg": "",
        "content": {
            "cmd_servers": [
                {"ip": ip, "port": 8888, "ssl_port": 8890, "tls_port": cmd_port, "udp_port": 25050}
            ],
            "current_time": int(now),
            "enable_encryption": 0,
            "enable_encryption2": 1,
            "enable_tls_encryption": 1,
            "heartbeat_protocol": "tcp",
            "heartbeat_xor_encryption": 1,
            "is_test": 0,
            "iso_code": "gb",
            "local_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "id_servers": "",
            "oss_setting": dict(oss_setting),
            "oss_setting_v2": dict(oss_setting),
            "p2p_encrypt_servers": [{"ip": ip, "port": 37051}],
            "p2p_servers": [{"ip": ip, "port": 17051}],
            "push_servers": [f"{http_ip}:58720"],
            "push_servers_https": [https_ip],
            "reverse_proxy_servers": [{"cmd_port": 9007, "ip": ip, "stream_port": 9008}],
            "sleep_interval": 15,
            "stun_servers": [{"ip": ip, "port": 17051}],
            "tcp_servers": [{"ip": ip, "port": 9007, "ssl_port": 9207, "xor_port": wow_port}],
            "tcp_sleep_interval": 60,
            "tcp_xor_servers": [{"ip": ip, "port": wow_port}],
            "udp_servers": [{"ip": ip, "port": 25050}],
        },
    }


def build_dev_register_qr_response(
    ip: str,
    cmd_port: int,
    wow_port: int,
    registration_port: int = DEFAULT_PORT,
) -> dict:
    fields = build_check_server_ip_response(
        ip, cmd_port, wow_port, registration_port
    )["content"]
    return {
        "resultCode": 0,
        "msg": "",
        "content": [
            {
                "ip": ip,
                "port": cmd_port,
                "cmd_servers": list(fields["cmd_servers"]),
                "oss_setting_v2": dict(fields["oss_setting_v2"]),
                "p2p_encrypt_servers": list(fields["p2p_encrypt_servers"]),
                "p2p_servers": list(fields["p2p_servers"]),
                "push_servers": list(fields["push_servers"]),
                "push_servers_https": list(fields["push_servers_https"]),
                "reverse_proxy_servers": list(fields["reverse_proxy_servers"]),
                "stun_servers": list(fields["stun_servers"]),
                "heartbeat_protocol": "tcp",
                "heartbeat_xor_encryption": fields["heartbeat_xor_encryption"],
                "sleep_interval": fields["sleep_interval"],
                "tcp_servers": list(fields["tcp_servers"]),
                "tcp_xor_servers": list(fields["tcp_xor_servers"]),
                "tcp_sleep_interval": fields["tcp_sleep_interval"],
                "udp_servers": list(fields["udp_servers"]),
            }
        ],
    }


def build_get_oss_config_response(ip: str, registration_port: int) -> dict:
    return {
        "resultCode": 0,
        "msg": "",
        "content": [build_local_oss_setting(ip, registration_port)],
    }


CHECK_CHIP_RESPONSE = {"resultCode": 0, "msg": "", "content": {}}
EMPTY_OK_RESPONSE = {"resultCode": 0, "msg": "", "content": {}}


def _request_path(header: bytes) -> str:
    """Extract the request target from a bounded HTTP request header."""
    first_line = header.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    parts = first_line.split(" ")
    return parts[1] if len(parts) >= 2 and parts[1].startswith("/") else "/"


def _request_method(header: bytes) -> str:
    """Extract a bounded uppercase HTTP method."""
    first_line = header.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    method = first_line.partition(" ")[0].upper()
    return method if re.fullmatch(r"[A-Z]{1,12}", method) else ""


def _content_length(header: bytes) -> int:
    for raw_line in header.split(b"\r\n")[1:]:
        name, separator, value = raw_line.partition(b":")
        if separator and name.strip().lower() == b"content-length":
            try:
                return max(0, int(value.strip()))
            except ValueError:
                return 0
    return 0


def _header_value(header: bytes, wanted_name: bytes) -> bytes | None:
    wanted = wanted_name.lower()
    for raw_line in header.split(b"\r\n")[1:]:
        name, separator, value = raw_line.partition(b":")
        if separator and name.strip().lower() == wanted:
            return value.strip()
    return None


def _endpoint_name(path: str) -> str:
    """Return a bounded endpoint label without device IDs or signatures."""
    endpoint = path.partition("?")[0].strip("/").partition("/")[0]
    if endpoint and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", endpoint):
        return endpoint
    return "unknown"


def _battery_update_fields(path: str) -> tuple[int, int] | None:
    """Extract only the two non-secret numeric battery-update fields."""
    if not path.startswith(BATTERY_UPDATE_PATH_PREFIX):
        return None
    parts = path.partition("?")[0].strip("/").split("/")
    if len(parts) != 5:
        return None
    try:
        return int(parts[2]), int(parts[3])
    except ValueError:
        return None


def _file_notification_event(path: str) -> str | None:
    """Return the bounded event label from a native file notification."""
    parsed = urlsplit(path)
    if parsed.path != FILE_NOTIFICATION_PATH:
        return None
    values = parse_qs(parsed.query, keep_blank_values=False).get("event", [])
    if len(values) != 1:
        return None
    event = values[0].upper()
    return event if re.fullmatch(r"[A-Z0-9_-]{1,16}", event) else None


def _is_native_jpeg_upload(method: str, path: str) -> bool:
    """Recognize the OSS client's object upload without trusting its filename."""
    clean_path = urlsplit(path).path.lower()
    return method in {"PUT", "POST"} and clean_path.endswith((".jpg", ".jpeg"))


def _valid_jpeg(payload: bytes) -> bool:
    return (
        4 <= len(payload) <= JPEG_UPLOAD_BODY_LIMIT
        and payload.startswith(b"\xff\xd8")
        and payload.endswith(b"\xff\xd9")
    )


def _encode_http_response(payload: dict, *, now: float | None = None) -> bytes:
    """Mirror BaseHTTPRequestHandler's known-working HTTP/1.0 response."""
    body = json.dumps(payload).encode("utf-8")
    timestamp = time.time() if now is None else now
    headers = (
        "HTTP/1.0 200 OK\r\n"
        f"Server: BaseHTTP/0.6 Python/{platform.python_version()}\r\n"
        f"Date: {formatdate(timestamp, usegmt=True)}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "\r\n"
    ).encode("ascii")
    return headers + body


def _encode_ota_response(artifact: OtaArtifact, *, now: float | None = None) -> bytes:
    timestamp = time.time() if now is None else now
    headers = (
        "HTTP/1.0 200 OK\r\n"
        f"Server: BaseHTTP/0.6 Python/{platform.python_version()}\r\n"
        f"Date: {formatdate(timestamp, usegmt=True)}\r\n"
        "Content-Type: application/octet-stream\r\n"
        "Cache-Control: no-store\r\n"
        f"Content-Length: {len(artifact.payload)}\r\n"
        f"X-Content-SHA256: {artifact.sha256}\r\n"
        "\r\n"
    ).encode("ascii")
    return headers + artifact.payload


def _encode_not_found(*, now: float | None = None) -> bytes:
    timestamp = time.time() if now is None else now
    body = b"not found\n"
    return (
        "HTTP/1.0 404 Not Found\r\n"
        f"Date: {formatdate(timestamp, usegmt=True)}\r\n"
        "Content-Type: text/plain\r\n"
        "Cache-Control: no-store\r\n"
        f"Content-Length: {len(body)}\r\n"
        "\r\n"
    ).encode("ascii") + body


def _encode_upload_response(payload: bytes, *, now: float | None = None) -> bytes:
    """Return the minimal Alibaba OSS-compatible success response."""
    timestamp = time.time() if now is None else now
    etag = hashlib.md5(payload, usedforsecurity=False).hexdigest().upper()
    request_id = hashlib.sha256(payload).hexdigest()[:24].upper()
    return (
        "HTTP/1.0 200 OK\r\n"
        f"Date: {formatdate(timestamp, usegmt=True)}\r\n"
        f'ETag: "{etag}"\r\n'
        f"x-oss-request-id: {request_id}\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")


def load_ota_artifact(
    firmware_root: Path, requested_name: str, expected_sha256: str
) -> tuple[bytes, str, str]:
    """Read one hash-pinned OTA artifact from the integration firmware folder."""
    expected = expected_sha256.strip().lower()
    if len(expected) != 64 or any(character not in "0123456789abcdef" for character in expected):
        raise ValueError("OTA SHA-256 must contain 64 hexadecimal characters")
    requested = Path(requested_name)
    if requested.is_absolute() or ".." in requested.parts:
        raise ValueError("OTA path must stay inside the integration firmware folder")
    root = firmware_root.resolve()
    candidate = (root / requested).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ValueError("OTA path escaped the integration firmware folder") from error
    if not candidate.is_file():
        raise ValueError("OTA artifact does not exist")
    payload = candidate.read_bytes()
    if not payload or len(payload) > MAX_OTA_ARTIFACT_BYTES:
        raise ValueError("OTA artifact size is outside the supported range")
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise ValueError(f"OTA artifact hash mismatch: received {actual}")
    filename = candidate.name
    if not filename.isascii() or any(
        not (character.isalnum() or character in "._-") for character in filename
    ):
        raise ValueError("OTA filename contains unsupported characters")
    return payload, filename, actual


class GdxpServer:
    """Own the device's registration/config HTTPS channel."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        *,
        pir_image_path: Path | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._server: asyncio.AbstractServer | None = None
        self._cmd_port = 8891
        self._wow_port = 9307
        self._ota_artifact: OtaArtifact | None = None
        self._ota_state = "idle"
        self._ota_updated_at: float | None = None
        self._ota_served_at: float | None = None
        self._ota_last_error: str | None = None
        self._ota_start_connection_generation: int | None = None
        self._pairing_session: PairingSession | None = None
        self._pairing_claimed_udid: str | None = None
        self._pairing_claimed_chipdid: str | None = None
        self._pairing_claimed_mcu_version: str | None = None
        self._pairing_claimed_soc_version: str | None = None
        self._pairing_claimed_hardware_category: str | None = None
        self._pairing_listeners = []
        self._request_count = 0
        self._request_counts: dict[str, int] = {}
        self._last_request_endpoint: str | None = None
        self._last_request_at: float | None = None
        self._battery_update_requests = 0
        self._last_battery_update_at: float | None = None
        self._last_battery_percent: int | None = None
        self._last_battery_flag: int | None = None
        self._pir_event_generation = 0
        self._last_pir_event_at: float | None = None
        self._last_pir_fingerprint: bytes | None = None
        self._last_pir_fingerprint_at: float | None = None
        self._last_pir_promoted_at: float | None = None
        self._last_pir_promoted_event: str | None = None
        self._last_pir_event_has_image = False
        self._pending_pir_direct: asyncio.TimerHandle | None = None
        self._pir_image_path = pir_image_path
        self._pir_image_received_at: float | None = None
        self._pir_image_size: int | None = None
        self._pir_image_sha256: str | None = None
        self._pir_listeners = []
        self._pir_direct_listeners = []

    def set_ports(self, cmd_port: int, wow_port: int) -> None:
        self._cmd_port = cmd_port
        self._wow_port = wow_port

    def set_registered_versions(
        self,
        mcu_version: str | None,
        soc_version: str | None,
        hardware_category: str | None,
    ) -> None:
        """Restore the last device-reported registration identity."""
        self._pairing_claimed_mcu_version = mcu_version
        self._pairing_claimed_soc_version = soc_version
        self._pairing_claimed_hardware_category = hardware_category

    def add_pairing_listener(self, callback) -> None:
        self._pairing_listeners.append(callback)

    def add_pir_listener(self, callback) -> None:
        """Subscribe to deduplicated native PIR notification requests."""
        self._pir_listeners.append(callback)

    def add_pir_direct_listener(self, callback) -> None:
        """Subscribe to new PIR_DIRECT requests before fallback promotion."""
        self._pir_direct_listeners.append(callback)

    def status(self) -> GdxpStatus:
        artifact = self._ota_artifact
        remaining = None
        if artifact is not None:
            remaining = max(0, int(artifact.expires_at - time.monotonic()))
            if remaining == 0:
                self._ota_artifact = None
                artifact = None
                if self._ota_state == "awaiting_download":
                    self._set_ota_state("expired", "OTA download URL expired")
        pairing = self._active_pairing_session()
        pairing_remaining = (
            max(0, int(pairing.expires_at - time.monotonic()))
            if pairing is not None
            else None
        )
        return GdxpStatus(
            listening=self._server is not None,
            port=self._port,
            ota_armed=artifact is not None,
            ota_size=len(artifact.payload) if artifact else None,
            ota_sha256=artifact.sha256 if artifact else None,
            ota_expires_in=remaining if artifact else None,
            ota_state=self._ota_state,
            ota_progress={
                "idle": 0,
                "sending": 10,
                "awaiting_download": 25,
                "awaiting_reconnect": 70,
                "completed": 100,
            }.get(self._ota_state),
            ota_updated_at=self._ota_updated_at,
            ota_served_at=self._ota_served_at,
            ota_last_error=self._ota_last_error,
            pairing_armed=pairing is not None,
            pairing_expires_in=pairing_remaining,
            pairing_claimed_udid=self._pairing_claimed_udid,
            pairing_claimed_chipdid=self._pairing_claimed_chipdid,
            pairing_claimed_mcu_version=self._pairing_claimed_mcu_version,
            pairing_claimed_soc_version=self._pairing_claimed_soc_version,
            pairing_claimed_hardware_category=(
                self._pairing_claimed_hardware_category
            ),
            request_count=self._request_count,
            request_counts=tuple(sorted(self._request_counts.items())),
            last_request_endpoint=self._last_request_endpoint,
            last_request_at=self._last_request_at,
            battery_update_requests=self._battery_update_requests,
            last_battery_update_at=self._last_battery_update_at,
            last_battery_percent=self._last_battery_percent,
            last_battery_flag=self._last_battery_flag,
            pir_event_generation=self._pir_event_generation,
            last_pir_event_at=self._last_pir_event_at,
            last_pir_event_has_image=self._last_pir_event_has_image,
            pir_image_received_at=self._pir_image_received_at,
            pir_image_size=self._pir_image_size,
            pir_image_sha256=self._pir_image_sha256,
        )

    def _record_request(self, path: str, *, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        endpoint = _endpoint_name(path)
        self._request_count += 1
        self._request_counts[endpoint] = self._request_counts.get(endpoint, 0) + 1
        self._last_request_endpoint = endpoint
        self._last_request_at = timestamp
        battery_fields = _battery_update_fields(path)
        if battery_fields is not None:
            self._battery_update_requests += 1
            self._last_battery_update_at = timestamp
            self._last_battery_percent, self._last_battery_flag = battery_fields
        pir_event = _file_notification_event(path)
        if pir_event in {"PIR", "PIR_DIRECT"}:
            fingerprint = hashlib.sha256(path.encode("utf-8")).digest()
            is_retry = (
                fingerprint == self._last_pir_fingerprint
                and self._last_pir_fingerprint_at is not None
                and timestamp - self._last_pir_fingerprint_at
                <= FILE_NOTIFICATION_RETRY_WINDOW_SECONDS
            )
            if not is_retry:
                self._last_pir_fingerprint = fingerprint
                self._last_pir_fingerprint_at = timestamp
                if pir_event == "PIR":
                    self._cancel_pending_pir_direct()
                    has_image = (
                        self._pir_image_received_at is not None
                        and abs(timestamp - self._pir_image_received_at)
                        <= PIR_IMAGE_FRESHNESS_SECONDS
                    )
                    self._promote_pir(
                        timestamp, has_image=has_image, event="PIR"
                    )
                else:
                    self._schedule_pir_direct_fallback(timestamp)
                    for callback in self._pir_direct_listeners:
                        try:
                            callback()
                        except Exception:  # pragma: no cover - defensive isolation
                            LOGGER.exception("Native PIR image listener failed")

    def _promote_pir(
        self, timestamp: float, *, has_image: bool, event: str
    ) -> None:
        if (
            self._last_pir_promoted_at is not None
            and self._last_pir_promoted_event != event
            and timestamp - self._last_pir_promoted_at
            <= PIR_EVENT_COHERENCE_WINDOW_SECONDS
        ):
            if has_image:
                self._last_pir_event_has_image = True
            return
        self._last_pir_promoted_at = timestamp
        self._last_pir_promoted_event = event
        self._pir_event_generation += 1
        self._last_pir_event_at = timestamp
        self._last_pir_event_has_image = has_image
        for callback in self._pir_listeners:
            try:
                callback()
            except Exception:  # pragma: no cover - defensive isolation
                LOGGER.exception("Native PIR event listener failed")

    def _schedule_pir_direct_fallback(self, timestamp: float) -> None:
        if self._pending_pir_direct is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._promote_pir(
                timestamp, has_image=False, event="PIR_DIRECT"
            )
            return
        self._pending_pir_direct = loop.call_later(
            PIR_DIRECT_FALLBACK_SECONDS,
            self._promote_pending_pir_direct,
            timestamp,
        )

    def _promote_pending_pir_direct(self, timestamp: float) -> None:
        self._pending_pir_direct = None
        self._promote_pir(
            time.time(), has_image=False, event="PIR_DIRECT"
        )

    def _cancel_pending_pir_direct(self) -> None:
        handle = self._pending_pir_direct
        self._pending_pir_direct = None
        if handle is not None:
            handle.cancel()

    def _store_native_jpeg(self, payload: bytes) -> None:
        target = self._pir_image_path
        if target is None:
            raise ValueError("native PIR image path is not configured")
        if not _valid_jpeg(payload):
            raise ValueError("native PIR upload is not a complete JPEG")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(
            f".{target.name}.{secrets.token_hex(4)}.tmp"
        )
        try:
            temporary.write_bytes(payload)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        self._pir_image_received_at = time.time()
        self._pir_image_size = len(payload)
        self._pir_image_sha256 = hashlib.sha256(payload).hexdigest()

    async def async_accept_native_pir_jpeg(self, payload: bytes) -> None:
        """Store a passive device image and complete a pending PIR_DIRECT event."""
        await asyncio.to_thread(self._store_native_jpeg, payload)
        self._cancel_pending_pir_direct()
        self._promote_pir(time.time(), has_image=True, event="PIR_DIRECT")

    def arm_pairing(self, *, ttl_seconds: int = 180) -> str:
        """Arm one short-lived QR registration claim and return its secret."""
        ttl = int(ttl_seconds)
        if not MIN_PAIRING_TTL_SECONDS <= ttl <= MAX_PAIRING_TTL_SECONDS:
            raise ValueError(
                f"pairing TTL must be {MIN_PAIRING_TTL_SECONDS}-"
                f"{MAX_PAIRING_TTL_SECONDS} seconds"
            )
        token = "".join(
            secrets.choice(PAIRING_TOKEN_ALPHABET)
            for _ in range(PAIRING_TOKEN_LENGTH)
        )
        self._pairing_session = PairingSession(
            token=token,
            expires_at=time.monotonic() + ttl,
        )
        self._pairing_claimed_udid = None
        self._pairing_claimed_chipdid = None
        return token

    def disarm_pairing(self) -> None:
        self._pairing_session = None

    def _active_pairing_session(self) -> PairingSession | None:
        session = self._pairing_session
        if session is not None and session.expires_at <= time.monotonic():
            self._pairing_session = None
            return None
        return session

    def _claim_pairing(self, path: str) -> tuple[str, str] | None:
        """Validate and consume one stock QR registration request."""
        session = self._active_pairing_session()
        if session is None:
            return None
        clean_path = urlsplit(path).path
        if not clean_path.startswith(PAIRING_PATH_PREFIX):
            return None
        fields = clean_path[len(PAIRING_PATH_PREFIX) :].split("/")
        if len(fields) != 7:
            return None
        udid, token, chipdid, mcu_ver, soc_ver, hardware_category, signature = fields
        if not (
            _PAIRING_FIELD_PATTERN.fullmatch(udid)
            and _PAIRING_FIELD_PATTERN.fullmatch(chipdid)
            and _PAIRING_VERSION_PATTERN.fullmatch(mcu_ver)
            and _PAIRING_VERSION_PATTERN.fullmatch(soc_ver)
            and hardware_category.isascii()
            and hardware_category.isdigit()
            and 1 <= len(hardware_category) <= 5
            and _PAIRING_SIGNATURE_PATTERN.fullmatch(signature)
            and secrets.compare_digest(token, session.token)
        ):
            return None
        signed_fields = "/".join(fields[:6]) + PAIRING_SIGNATURE_SALT
        expected = hashlib.md5(
            signed_fields.encode("ascii"), usedforsecurity=False
        ).hexdigest()
        if not secrets.compare_digest(signature.lower(), expected):
            return None

        self._pairing_session = None
        self._pairing_claimed_udid = udid
        self._pairing_claimed_chipdid = chipdid
        self._pairing_claimed_mcu_version = mcu_ver
        self._pairing_claimed_soc_version = soc_ver
        self._pairing_claimed_hardware_category = hardware_category
        identity = {
            "mcu_version": mcu_ver,
            "soc_version": soc_ver,
            "hardware_category": hardware_category,
        }
        for callback in self._pairing_listeners:
            callback(identity)
        return udid, chipdid

    def arm_ota(
        self,
        payload: bytes,
        filename: str,
        expected_sha256: str,
        *,
        ttl_seconds: int = 300,
    ) -> str:
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected_sha256.lower():
            raise ValueError("OTA payload does not match its expected SHA-256")
        ttl = max(1, min(int(ttl_seconds), 900))
        token = secrets.token_urlsafe(24)
        # The device copies the URL into a 128-byte buffer before downloading.
        # Keep the served path compact regardless of the owner's source filename.
        path = f"{OTA_PATH_PREFIX}{token}/{OTA_SERVED_FILENAME}"
        self._ota_artifact = OtaArtifact(
            path=path,
            filename=filename,
            payload=payload,
            sha256=actual,
            expires_at=time.monotonic() + ttl,
        )
        self._ota_served_at = None
        self._ota_last_error = None
        self._ota_start_connection_generation = None
        self._set_ota_state("armed")
        return path

    def disarm_ota(self, *, reset_state: bool = True) -> None:
        self._ota_artifact = None
        if reset_state:
            self._set_ota_state("idle")

    def begin_ota_command(self, connection_generation: int) -> None:
        self._ota_start_connection_generation = connection_generation
        self._ota_last_error = None
        self._set_ota_state("sending")

    def mark_ota_command_sent(self, *, hosted: bool) -> None:
        if hosted and self._ota_state == "awaiting_reconnect":
            return
        self._set_ota_state("awaiting_download" if hosted else "awaiting_reconnect")

    def mark_ota_failed(self, reason: str) -> None:
        self._ota_artifact = None
        self._set_ota_state("failed", reason)

    def mark_ota_reconnected(self, connection_generation: int) -> None:
        start = self._ota_start_connection_generation
        if (
            self._ota_state == "awaiting_reconnect"
            and start is not None
            and connection_generation > start
        ):
            self._set_ota_state("completed")

    def _set_ota_state(self, state: str, error: str | None = None) -> None:
        self._ota_state = state
        self._ota_updated_at = time.time()
        self._ota_last_error = error

    def _claim_ota(self, path: str) -> OtaArtifact | None:
        artifact = self._ota_artifact
        if artifact is None or artifact.expires_at <= time.monotonic() or path != artifact.path:
            if artifact is not None and artifact.expires_at <= time.monotonic():
                self._ota_artifact = None
                self._set_ota_state("expired", "OTA download URL expired")
            return None
        self._ota_artifact = None
        self._ota_served_at = time.time()
        self._set_ota_state("awaiting_reconnect")
        return artifact

    async def start(self, cert_path: Path, key_path: Path) -> None:
        if self._server is not None:
            return
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        await asyncio.to_thread(
            ctx.load_cert_chain, certfile=str(cert_path), keyfile=str(key_path)
        )
        self._server = await asyncio.start_server(
            self._handle_connection,
            self._host,
            self._port,
            ssl=ctx,
            limit=HTTP_HEADER_LIMIT,
        )
        LOGGER.info("Registration listener started on %s:%s", self._host, self._port)

    async def stop(self) -> None:
        self.disarm_ota()
        self.disarm_pairing()
        self._cancel_pending_pir_direct()
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()

    def _response_for_path(self, path: str, ip: str) -> dict:
        if "/device_check/" in path:
            return build_check_server_ip_response(
                ip, self._cmd_port, self._wow_port, self._port
            )
        if path.startswith(PAIRING_PATH_PREFIX):
            claimed = self._claim_pairing(path)
            if claimed is None:
                LOGGER.info("Rejected unarmed or invalid QR registration claim")
                return PAIRING_FAILED_RESPONSE
            LOGGER.info(
                "Accepted one-shot QR registration claim for udid=%s chipdid=%s",
                claimed[0],
                claimed[1],
            )
            return build_dev_register_qr_response(
                ip, self._cmd_port, self._wow_port, self._port
            )
        if "/get_oss_config_v3/" in path:
            return build_get_oss_config_response(ip, self._port)
        if "/check_chip/" in path:
            return CHECK_CHIP_RESPONSE
        if path.startswith(BATTERY_UPDATE_PATH_PREFIX):
            # Static analysis confirms this endpoint consumes resultCode only.
            return EMPTY_OK_RESPONSE
        return EMPTY_OK_RESPONSE

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        try:
            header = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), HTTP_READ_TIMEOUT_SECONDS
            )
            if len(header) > HTTP_HEADER_LIMIT:
                raise ValueError("registration request header is too large")
            method = _request_method(header)
            path = _request_path(header)
            is_jpeg_upload = _is_native_jpeg_upload(method, path)
            body_limit = JPEG_UPLOAD_BODY_LIMIT if is_jpeg_upload else HTTP_BODY_LIMIT
            body_length = _content_length(header)
            if body_length > body_limit:
                raise ValueError("registration request body is too large")
            body = b""
            if body_length:
                expect = _header_value(header, b"expect")
                if expect is not None and expect.lower() == b"100-continue":
                    writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    await writer.drain()
                body = await asyncio.wait_for(
                    reader.readexactly(body_length), HTTP_READ_TIMEOUT_SECONDS
                )

            self._record_request(path)
            ip = _local_ip(writer)
            if is_jpeg_upload:
                await asyncio.to_thread(self._store_native_jpeg, body)
                response = _encode_upload_response(body)
                LOGGER.info(
                    "Stored native PIR JPEG (%s bytes, sha256=%s) from %s",
                    len(body),
                    self._pir_image_sha256,
                    peer,
                )
            elif path.startswith(OTA_PATH_PREFIX):
                artifact = self._claim_ota(path)
                if artifact is None:
                    response = _encode_not_found()
                else:
                    response = _encode_ota_response(artifact)
                    LOGGER.info(
                        "Claimed one-shot OTA artifact (%s bytes, sha256=%s) for %s",
                        len(artifact.payload),
                        artifact.sha256,
                        peer,
                    )
            else:
                LOGGER.debug("Registration request %s from %s", path, peer)
                response = _encode_http_response(self._response_for_path(path, ip))
            writer.write(response)
            await writer.drain()
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
            ValueError,
        ) as exc:
            LOGGER.debug("Registration request rejected from %s: %s", peer, exc)
        except (ConnectionError, OSError) as exc:
            LOGGER.debug("Registration connection failed for %s: %s", peer, exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
