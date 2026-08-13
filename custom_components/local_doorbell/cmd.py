"""Native HA-owned replacement for the PC's cmd_servers channel.

Ports the opcode protocol captured and reverse engineered in
route_e/local_server/fake_cmd_server.py (see that file's header and
notes/wow_protocol_and_wake_findings.md for the original findings) into an
asyncio TLS server that runs inside Home Assistant, on the same 8891 port
the device already dials. This intentionally drops the file-trigger IPC
mechanism the PC prototype used (watcher threads polling flag files) in
favor of direct async method calls, and drops every hardcoded PC/LAN
address so the same module works unmodified on a different device, LAN, or
HA installation. The device still needs a complete registration origin to
learn this command endpoint. Endpoint-capable firmware accepts that complete
origin transactionally on opcode 131107; the legacy wow_ip form changes only
the WOW destination. The TLS certificate here is generated on first run
rather than checked into the repo.
"""
from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import logging
import os
import shutil
import socket
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

LOGGER = logging.getLogger(__name__)

WHAT_LOGIN = 131073
WHAT_STATUS = 131087
WHAT_CONFIG_SYNC = 131090
WHAT_RELAY_ENABLE = 131091
WHAT_PROPERTIES = 131092
WHAT_OTA_PUSH = 131095
WHAT_SESSION_START = 131096
WHAT_SESSION_STOP = 131101
WHAT_MAINTENANCE_HOLD = 131106
WHAT_SET_WOW_IP = 131107

LOGIN_ACK = b'{"type":"error_info","cmd_err":0}\n'
DEFAULT_STATUS_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_CONFIG_SYNC_FALLBACK_SECONDS = 0.5
DEFAULT_TCP_SLEEP_INTERVAL_SECONDS = 60
DEFAULT_IDLE_CONNECTION_TIMEOUT_SECONDS = 30.0
MAINTENANCE_HOLD_MAX_SECONDS = 180
SESSION_STOP_GRACE_SECONDS = 8.0
COMMAND_CLOSE_TIMEOUT_SECONDS = 1.0
MAX_BUFFER_BYTES = 65536
MAX_SERVER_ORIGIN_BYTES = 63


def _encode(payload: dict) -> bytes:
    return (json.dumps(payload) + "\n").encode()


def normalize_server_origin(origin: str) -> str:
    """Validate the complete HTTPS origin accepted by endpoint firmware."""
    value = origin.strip()
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("server origin must use https:// and include a host")
    if parsed.username or parsed.password:
        raise ValueError("server origin must not include user information")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("server origin must not include a path, query, or fragment")
    host = parsed.hostname.lower()
    if any(
        not (character.isascii() and (character.isalnum() or character in ".-"))
        for character in host
    ):
        raise ValueError("server origin host contains unsupported characters")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("server origin port is invalid") from error
    normalized = f"https://{host}"
    if port is not None:
        normalized += f":{port}"
    if len(normalized.encode("ascii")) > MAX_SERVER_ORIGIN_BYTES:
        raise ValueError("server origin exceeds the firmware's 63-byte limit")
    return normalized


def build_registration_origin(host: str, port: int) -> str:
    """Build the complete origin advertised by this HA registration server."""
    suffix = "" if port == 443 else f":{port}"
    return normalize_server_origin(f"https://{host}{suffix}")


def derive_registration_host(internal_url: str | None, fallback_target: str) -> str:
    """Choose the certificate identity used by the device registration URL."""
    if internal_url:
        parsed = urlsplit(internal_url.strip())
        if parsed.hostname:
            return parsed.hostname.lower()

    target = fallback_target.strip()
    try:
        addresses = socket.getaddrinfo(
            target, 9, socket.AF_INET, socket.SOCK_DGRAM
        )
        if addresses:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route_socket:
                route_socket.connect(addresses[0][4])
                local_ip = route_socket.getsockname()[0]
            parsed_ip = ipaddress.ip_address(local_ip)
            if not parsed_ip.is_loopback and not parsed_ip.is_unspecified:
                return str(parsed_ip)
    except (OSError, ValueError):
        pass
    return "local-doorbell"


def _certificate_matches(cert_path: Path, key_path: Path, common_name: str) -> bool:
    if not cert_path.exists() or not key_path.exists():
        return False

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID

    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names) != 1 or names[0].value.lower() != common_name.lower():
            return False
        if cert.subject != cert.issuer:
            return False

        expected_extension_types = {
            x509.SubjectKeyIdentifier,
            x509.AuthorityKeyIdentifier,
            x509.BasicConstraints,
        }
        if {type(extension.value) for extension in cert.extensions} != expected_extension_types:
            return False

        basic_constraints = cert.extensions.get_extension_for_class(
            x509.BasicConstraints
        )
        if (
            not basic_constraints.critical
            or not basic_constraints.value.ca
            or basic_constraints.value.path_length is not None
        ):
            return False

        subject_key_identifier = cert.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier
        )
        authority_key_identifier = cert.extensions.get_extension_for_class(
            x509.AuthorityKeyIdentifier
        )
        expected_key_identifier = x509.SubjectKeyIdentifier.from_public_key(
            cert.public_key()
        ).digest
        if (
            subject_key_identifier.critical
            or authority_key_identifier.critical
            or subject_key_identifier.value.digest != expected_key_identifier
            or authority_key_identifier.value.key_identifier != expected_key_identifier
        ):
            return False

        public_format = serialization.PublicFormat.SubjectPublicKeyInfo
        cert_key = cert.public_key().public_bytes(serialization.Encoding.DER, public_format)
        private_key = key.public_key().public_bytes(serialization.Encoding.DER, public_format)
        return cert_key == private_key
    except (OSError, TypeError, ValueError, x509.ExtensionNotFound):
        return False


def ensure_self_signed_cert(cert_path: Path, key_path: Path, common_name: str) -> None:
    """Create a self-signed TLS keypair on first run if one isn't present.

    Generated once per HA installation and stored in HA's own config
    directory -- no repo-checked-in certificate, so a fresh install on a
    different network/HA instance just works without copying files around.
    """
    if _certificate_matches(cert_path, key_path, common_name):
        return

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(key, hashes.SHA256())
    )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_backup = cert_path.with_name(f"{cert_path.name}.pre_identity_rotation")
    key_backup = key_path.with_name(f"{key_path.name}.pre_identity_rotation")
    if cert_path.exists() and not cert_backup.exists():
        shutil.copy2(cert_path, cert_backup)
    if key_path.exists() and not key_backup.exists():
        shutil.copy2(key_path, key_backup)

    cert_tmp = cert_path.with_name(f"{cert_path.name}.tmp")
    key_tmp = key_path.with_name(f"{key_path.name}.tmp")
    try:
        cert_tmp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_tmp.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        os.chmod(key_tmp, 0o600)
        os.replace(key_tmp, key_path)
        os.replace(cert_tmp, cert_path)
    finally:
        cert_tmp.unlink(missing_ok=True)
        key_tmp.unlink(missing_ok=True)


@dataclass
class CmdStatus:
    listening: bool
    port: int
    connections: int
    peers: tuple[str, ...]
    last_peer: str | None
    last_device_status: dict | None
    last_device_status_at: float | None
    connection_generation: int = 0
    last_device_status_generation: int | None = None


@dataclass
class _Peer:
    writer: asyncio.StreamWriter
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sent_config_sync: bool = False
    config_sync_task: asyncio.Task | None = None
    poll_task: asyncio.Task | None = None


class CmdServer:
    """Own the device's login/status/config-sync/session-control channel."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8891,
        *,
        status_poll_interval: float = DEFAULT_STATUS_POLL_INTERVAL_SECONDS,
        config_sync_fallback: float = DEFAULT_CONFIG_SYNC_FALLBACK_SECONDS,
        tcp_sleep_interval: int = DEFAULT_TCP_SLEEP_INTERVAL_SECONDS,
        idle_connection_timeout: float = DEFAULT_IDLE_CONNECTION_TIMEOUT_SECONDS,
        registration_port: int = 9443,
    ) -> None:
        self._host = host
        self._port = port
        self._status_poll_interval = status_poll_interval
        self._config_sync_fallback = config_sync_fallback
        self._tcp_sleep_interval = tcp_sleep_interval
        self._idle_connection_timeout = idle_connection_timeout
        self._registration_port = registration_port
        self._server: asyncio.AbstractServer | None = None
        self._peers: dict[asyncio.StreamWriter, _Peer] = {}
        self._last_peer: str | None = None
        self._last_device_status: dict | None = None
        self._last_device_status_at: float | None = None
        self._connection_generation = 0
        self._last_device_status_generation: int | None = None
        self._on_status: list = []
        self._release_handle: asyncio.TimerHandle | None = None
        self._release_deadline: float | None = None
        self._session_lock = asyncio.Lock()
        self._session_active = False
        self._session_stop_task: asyncio.Task | None = None
        self._idle_release_task: asyncio.Task | None = None
        self._last_session_stop_at: float | None = None

    def add_status_listener(self, callback) -> None:
        """Register a callback(dict) invoked on every device status report."""
        self._on_status.append(callback)

    async def start(self, cert_path: Path, key_path: Path) -> None:
        if self._server is not None:
            return
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        await asyncio.to_thread(
            ctx.load_cert_chain, certfile=str(cert_path), keyfile=str(key_path)
        )
        self._server = await asyncio.start_server(
            self._handle_connection, self._host, self._port, ssl=ctx
        )
        LOGGER.info("Command listener started on %s:%s", self._host, self._port)

    async def stop(self) -> None:
        self._cancel_auto_release()
        self._cancel_deferred_session_stop()
        self._cancel_idle_connection_timeout()
        self._session_active = False
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        peers = list(self._peers.items())
        self._peers.clear()
        for writer, peer in peers:
            if peer.config_sync_task is not None:
                peer.config_sync_task.cancel()
            if peer.poll_task is not None:
                peer.poll_task.cancel()
            writer.close()
        for writer, _peer in peers:
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    def status(self) -> CmdStatus:
        peers = []
        for writer in self._peers:
            info = writer.get_extra_info("peername")
            if info:
                peers.append(str(info[0]))
        return CmdStatus(
            listening=self._server is not None,
            port=self._port,
            connections=len(self._peers),
            peers=tuple(sorted(set(peers))),
            last_peer=self._last_peer,
            last_device_status=self._last_device_status,
            last_device_status_at=self._last_device_status_at,
            connection_generation=self._connection_generation,
            last_device_status_generation=self._last_device_status_generation,
        )

    async def wait_for_connection(self, timeout: float) -> bool:
        """Poll until a device is connected on the command channel, or timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._peers:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.25)

    def _newest_writer(self) -> asyncio.StreamWriter | None:
        return next(reversed(self._peers), None) if self._peers else None

    async def _send(self, writer: asyncio.StreamWriter, payload: dict) -> bool:
        return await self._send_raw(writer, _encode(payload))

    async def _send_raw(self, writer: asyncio.StreamWriter, message: bytes) -> bool:
        peer = self._peers.get(writer)
        if peer is None:
            return False
        try:
            async with peer.send_lock:
                writer.write(message)
                await writer.drain()
        except (ConnectionError, OSError) as exc:
            LOGGER.debug("Command send failed: %s", exc)
            return False
        return True

    async def _send_to_newest(self, payload: dict) -> bool:
        writer = self._newest_writer()
        if writer is None:
            LOGGER.debug("No active command connection for %s", payload)
            return False
        return await self._send(writer, payload)

    async def session_start(self) -> bool:
        return await self._send_to_newest({"what": WHAT_SESSION_START})

    async def session_stop(self) -> bool:
        async with self._session_lock:
            return await self._session_stop_locked()

    async def _session_stop_locked(self) -> bool:
        """Stop media and release every command connection back to standby."""
        self._cancel_deferred_session_stop()
        self._cancel_auto_release()
        self._cancel_idle_connection_timeout()
        writer = self._newest_writer()
        self._cancel_status_polls()
        sent = await self._send_to_newest({"what": WHAT_SESSION_STOP})
        if sent:
            self._session_active = False
            self._last_session_stop_at = asyncio.get_running_loop().time()
        if writer is not None:
            self._session_active = False
            await self._close_command_connections("session stop")
        return sent

    def _cancel_status_polls(self) -> None:
        for peer in self._peers.values():
            task = peer.poll_task
            peer.poll_task = None
            if task is not None:
                task.cancel()

    def _arm_idle_connection_timeout(self) -> None:
        """Bound a command login that never becomes an owned media session."""
        self._cancel_idle_connection_timeout()
        if (
            self._idle_connection_timeout <= 0
            or self._session_active
            or not self._peers
        ):
            return

        async def delayed_release() -> None:
            try:
                await asyncio.sleep(self._idle_connection_timeout)
                async with self._session_lock:
                    if self._session_active or not self._peers:
                        return
                    LOGGER.info(
                        "Releasing idle command connection after %.1f seconds",
                        self._idle_connection_timeout,
                    )
                    await self._session_stop_locked()
            except asyncio.CancelledError:
                pass

        self._idle_release_task = asyncio.create_task(delayed_release())

    def _cancel_idle_connection_timeout(self) -> None:
        task = self._idle_release_task
        self._idle_release_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _close_command_connections(self, reason: str) -> None:
        peers = list(self._peers.items())
        self._peers.clear()
        for writer, peer in peers:
            if peer.config_sync_task is not None:
                peer.config_sync_task.cancel()
                peer.config_sync_task = None
            if peer.poll_task is not None:
                peer.poll_task.cancel()
                peer.poll_task = None
            writer.close()
        for writer, _peer in peers:
            try:
                await asyncio.wait_for(
                    writer.wait_closed(), COMMAND_CLOSE_TIMEOUT_SECONDS
                )
            except (TimeoutError, ConnectionError, OSError):
                pass
        if peers:
            LOGGER.info(
                "Closed %s command connection(s) after %s", len(peers), reason
            )

    async def defer_session_stop(
        self, grace_seconds: float = SESSION_STOP_GRACE_SECONDS
    ) -> bool:
        """Schedule a bounded stop that a rapid reconnect can cancel."""
        if not self._session_active:
            return False
        self._cancel_auto_release()
        if self._session_stop_task is not None:
            return True

        async def delayed_stop() -> None:
            try:
                await asyncio.sleep(max(0.0, grace_seconds))
                await self.session_stop()
            except asyncio.CancelledError:
                pass

        self._session_stop_task = asyncio.create_task(delayed_stop())
        return True

    def _cancel_deferred_session_stop(self) -> None:
        task = self._session_stop_task
        self._session_stop_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def start_bounded_session(self, seconds: int) -> bool:
        """Start media and arm the firmware's independent standby hold."""
        self._cancel_idle_connection_timeout()
        async with self._session_lock:
            self._cancel_deferred_session_stop()
            if self._session_active:
                return await self.maintenance_hold(seconds)

            # No artificial delay before restarting -- removed per request
            # (2026-08-07). No documented firmware requirement was found for
            # it; _last_session_stop_at is kept only for diagnostics.
            if not await self.session_start():
                return False
            self._session_active = True
            if await self.maintenance_hold(seconds):
                return True
            await self._session_stop_locked()
            return False

    async def set_wow_ip(self, ip: str) -> bool:
        return await self._send_to_newest({"what": WHAT_SET_WOW_IP, "wow_ip": ip})

    async def set_server_endpoint(self, origin: str) -> bool:
        """Send the transactional complete-origin payload on opcode 131107."""
        server_url = normalize_server_origin(origin)
        return await self._send_to_newest(
            {"what": WHAT_SET_WOW_IP, "server_url": server_url}
        )

    async def push_properties(self, properties: list[dict]) -> bool:
        return await self._send_to_newest(
            {"what": WHAT_PROPERTIES, "properties": properties}
        )

    async def relay_enable(self, **fields) -> bool:
        payload = {"what": WHAT_RELAY_ENABLE}
        payload.update(fields)
        return await self._send_to_newest(payload)

    async def request_status(self) -> bool:
        """Request one immediate device status report."""
        return await self._send_to_newest({"what": WHAT_STATUS})

    async def ota_push(self, content: dict) -> bool:
        return await self._send_to_newest({"what": WHAT_OTA_PUSH, "content": content})

    async def maintenance_hold(self, seconds: int, *, auto_release: bool = True) -> bool:
        seconds = max(1, min(int(seconds), MAINTENANCE_HOLD_MAX_SECONDS))
        loop = asyncio.get_running_loop()
        requested_deadline = loop.time() + seconds
        if (
            auto_release
            and self._release_handle is not None
            and self._release_deadline is not None
            and requested_deadline <= self._release_deadline
        ):
            # A shared snapshot/talk request must never shorten a longer
            # owner-held session or replace its device-side deadline.
            self._cancel_idle_connection_timeout()
            return True
        sent = await self._send_to_newest(
            {"what": WHAT_MAINTENANCE_HOLD, "seconds": seconds}
        )
        if sent:
            self._cancel_idle_connection_timeout()
            self._cancel_auto_release()
            if auto_release:
                self._release_deadline = requested_deadline
                self._release_handle = loop.call_later(
                    max(0.0, requested_deadline - loop.time()),
                    lambda: asyncio.ensure_future(self.session_stop()),
                )
        return sent

    def _cancel_auto_release(self) -> None:
        handle = self._release_handle
        self._release_handle = None
        self._release_deadline = None
        if handle is not None:
            handle.cancel()

    def build_config_sync(
        self,
        *,
        ip: str,
        video_port: int = 20060,
        audio_port: int = 20061,
        speak_port: int = 20062,
    ) -> dict:
        return {
            "what": WHAT_CONFIG_SYNC,
            "ip": ip,
            "video_port": video_port,
            "audio_port": audio_port,
            "speak_port": speak_port,
            "time": int(time.time()),
            "tcp_sleep_interval": self._tcp_sleep_interval,
            "web_domain": ip,
            "oss_info": {
                # The stock OSS client refuses to start with blank credentials.
                # HA verifies neither these local-only placeholders nor the
                # resulting signature; they never leave the LAN listener.
                "access_key_id": "local-doorbell",
                "access_key_secret": "local-doorbell",
                "security_token": "local-doorbell",
                "oss_from_id": 9,
                "endpoint": build_registration_origin(
                    ip, self._registration_port
                ),
                "bucket": "local-doorbell",
            },
        }

    async def _ensure_config_sync(self, writer: asyncio.StreamWriter, peer: _Peer) -> None:
        if peer.sent_config_sync:
            return
        task = peer.config_sync_task
        peer.config_sync_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        local_ip = writer.get_extra_info("sockname")
        ip = local_ip[0] if local_ip else "0.0.0.0"
        sent = await self._send(writer, self.build_config_sync(ip=ip))
        if not sent:
            return
        peer.sent_config_sync = True
        LOGGER.debug("Sent config-sync to %s", writer.get_extra_info("peername"))
        if self._status_poll_interval > 0:
            peer.poll_task = asyncio.ensure_future(
                self._status_poll_loop(writer, peer)
            )
        self._arm_idle_connection_timeout()

    def _schedule_config_sync_fallback(
        self, writer: asyncio.StreamWriter, peer: _Peer
    ) -> None:
        """Preserve login-only compatibility without preceding native status."""
        if peer.sent_config_sync or peer.config_sync_task is not None:
            return

        async def delayed_sync() -> None:
            try:
                await asyncio.sleep(max(0.0, self._config_sync_fallback))
                await self._ensure_config_sync(writer, peer)
            except asyncio.CancelledError:
                pass

        peer.config_sync_task = asyncio.create_task(delayed_sync())

    async def _status_poll_loop(self, writer: asyncio.StreamWriter, peer: _Peer) -> None:
        try:
            while True:
                await asyncio.sleep(self._status_poll_interval)
                if not await self._send(writer, {"what": WHAT_STATUS}):
                    return
        except asyncio.CancelledError:
            pass

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer_addr = writer.get_extra_info("peername")
        self._connection_generation += 1
        if peer_addr:
            self._last_peer = str(peer_addr[0])
        peer = _Peer(writer=writer)
        self._peers[writer] = peer
        LOGGER.info("Command connection opened from %s", peer_addr)
        decoder = json.JSONDecoder()
        buffer = b""
        try:
            while data := await reader.read(4096):
                buffer += data
                while True:
                    stripped = buffer.lstrip()
                    if not stripped:
                        buffer = b""
                        break
                    try:
                        text = stripped.decode("utf-8")
                        msg, end = decoder.raw_decode(text)
                    except UnicodeDecodeError:
                        buffer = b""
                        break
                    except json.JSONDecodeError:
                        if len(stripped) > MAX_BUFFER_BYTES:
                            LOGGER.warning(
                                "Command buffer exceeded %s bytes without a "
                                "complete JSON object; dropping",
                                MAX_BUFFER_BYTES,
                            )
                            buffer = b""
                        else:
                            buffer = stripped
                        break
                    consumed = len(text[:end].encode("utf-8"))
                    buffer = stripped[consumed:]
                    if isinstance(msg, dict):
                        await self._handle_message(writer, peer, msg)
        except (ConnectionError, OSError) as exc:
            LOGGER.debug("Command connection error from %s: %s", peer_addr, exc)
        finally:
            if peer.config_sync_task is not None:
                peer.config_sync_task.cancel()
            if peer.poll_task is not None:
                peer.poll_task.cancel()
            self._peers.pop(writer, None)
            if not self._peers:
                self._session_active = False
                self._cancel_deferred_session_stop()
                self._cancel_idle_connection_timeout()
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            LOGGER.info("Command connection closed from %s", peer_addr)

    async def _handle_message(
        self, writer: asyncio.StreamWriter, peer: _Peer, msg: dict
    ) -> None:
        what = msg.get("what")
        if what == WHAT_STATUS:
            self._last_device_status = msg
            self._last_device_status_at = time.time()
            self._last_device_status_generation = self._connection_generation
            for callback in self._on_status:
                callback(msg)
            await self._ensure_config_sync(writer, peer)
        elif what == WHAT_LOGIN:
            await self._send_raw(writer, LOGIN_ACK)
            self._schedule_config_sync_fallback(writer, peer)
        elif what == WHAT_CONFIG_SYNC and msg.get("err_no") == 0:
            await self._send(writer, {"what": WHAT_STATUS})
