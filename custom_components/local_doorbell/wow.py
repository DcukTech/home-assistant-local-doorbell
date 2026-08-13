from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

LOGGER = logging.getLogger(__name__)

WOW_XOR_KEY = bytes.fromhex(
    "77247a4b545b47583c3957676a715f5123604055697b264e783a3148564d7276"
)
WOW_FRAME_FIXED = bytes.fromhex("3c70040172067c326c76")
WOW_REPORT_BYTES = 179
# The device can only receive a wake packet over an already-open 9307
# connection (confirmed both here and in the original protocol research --
# there is no way to reach a fully cold/disconnected device). If none is
# open when wake() is called, the packet is queued for the device's next
# natural check-in. Live-observed natural reconnect gaps run up to ~135s;
# the previous 20s queue window routinely expired before that next check-in
# arrived, silently discarding an otherwise-valid queued wake. Set well past
# the observed worst case so a queued wake reliably survives to be delivered.
WOW_WAKE_QUEUE_SECONDS = 150.0
WOW_WAKE_POLL_SECONDS = 0.05
WOW_REPORT_WHAT = 131081
WOW_WAKE_BODY = b'{"what":132000'
WOW_WAKE_COUNTER = 0x47
WOW_ENCRYPTED_PREFIX = bytes(
    value ^ WOW_XOR_KEY[index] for index, value in enumerate(WOW_FRAME_FIXED)
)


def wow_crypt(data: bytes) -> bytes:
    return bytes(value ^ WOW_XOR_KEY[index % len(WOW_XOR_KEY)] for index, value in enumerate(data))


def parse_wow_report(packet: bytes) -> dict | None:
    plain = wow_crypt(packet)
    if len(plain) < 13 or plain[:10] != WOW_FRAME_FIXED or plain[11] != 0x67:
        return None
    try:
        payload = json.loads(plain[12:].decode("ascii").strip())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("what") != WOW_REPORT_WHAT:
        return None
    return {"counter": plain[10], "payload": payload}


def build_real_ack(packet: bytes) -> bytes:
    if len(packet) != WOW_REPORT_BYTES or parse_wow_report(packet) is None:
        raise ValueError("packet is not a valid 179-byte WOW report")
    reply = bytearray(packet)
    reply[10] = (reply[10] + 1) & 0xFF
    reply.append(0x5F)
    return bytes(reply)


def build_wake_packet() -> bytes:
    plain = WOW_FRAME_FIXED + bytes((WOW_WAKE_COUNTER, 0x67)) + WOW_WAKE_BODY
    return wow_crypt(plain)


def extract_wow_messages(buffer: bytearray) -> list[bytes]:
    """Extract complete reset-key WOW frames from a TCP receive buffer."""
    messages = []
    while buffer:
        if not buffer.startswith(WOW_ENCRYPTED_PREFIX):
            start = buffer.find(WOW_ENCRYPTED_PREFIX)
            if start < 0:
                buffer.clear()
                break
            del buffer[:start]

        next_start = buffer.find(WOW_ENCRYPTED_PREFIX, 1)
        if next_start > 0:
            messages.append(bytes(buffer[:next_start]))
            del buffer[:next_start]
            continue
        if len(buffer) >= WOW_REPORT_BYTES:
            messages.append(bytes(buffer[:WOW_REPORT_BYTES]))
            del buffer[:WOW_REPORT_BYTES]
            continue
        break
    return messages


@dataclass(frozen=True)
class WowStatus:
    listening: bool
    port: int
    connections: int
    peers: tuple[str, ...]
    reports: int
    last_report_at: float | None
    wakes: int
    last_wake_sent_at: float | None
    wake_requests: int
    wake_pending: bool
    wake_expired: int
    verified_pir_generation: int
    last_verified_pir_at: float | None
    last_verified_pir_source: str | None


class WowServer:
    """Own the XR806 low-power TCP channel inside Home Assistant."""

    def __init__(self, host: str = "0.0.0.0", port: int = 9307) -> None:
        self._host = host
        self._port = port
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._reports = 0
        self._last_report_at: float | None = None
        self._wakes = 0
        self._last_wake_sent_at: float | None = None
        self._wake_requests = 0
        self._wake_expired = 0
        self._wake_pending_until: float | None = None
        self._wake_task: asyncio.Task | None = None
        self._report_listeners = []
        self._verified_pir_generation = 0
        self._last_verified_pir_at: float | None = None
        self._last_verified_pir_source: str | None = None

    def add_report_listener(self, callback) -> None:
        """Register a callback(timestamp, report_count) for valid reports."""
        self._report_listeners.append(callback)

    def mark_verified_pir(self, source: str = "status_probe") -> None:
        """Record a PIR event corroborated by a native fallback path."""
        self._verified_pir_generation += 1
        self._last_verified_pir_at = time.time()
        self._last_verified_pir_source = source

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection,
            self._host,
            self._port,
        )
        LOGGER.info("WOW listener started on %s:%s", self._host, self._port)

    async def stop(self) -> None:
        server = self._server
        self._server = None
        wake_task = self._wake_task
        self._wake_task = None
        self._wake_pending_until = None
        if wake_task is not None:
            wake_task.cancel()
            await asyncio.gather(wake_task, return_exceptions=True)
        if server is not None:
            server.close()
            await server.wait_closed()
        writers = tuple(self._writers)
        self._writers.clear()
        for writer in writers:
            writer.close()
        if writers:
            await asyncio.gather(
                *(writer.wait_closed() for writer in writers),
                return_exceptions=True,
            )

    async def wake(self) -> int:
        if self._server is None:
            return 0
        self._wake_requests += 1
        self._wake_pending_until = (
            asyncio.get_running_loop().time() + WOW_WAKE_QUEUE_SECONDS
        )
        if self._wake_task is None or self._wake_task.done():
            self._wake_task = asyncio.create_task(self._deliver_pending_wake())
        LOGGER.debug(
            "Queued native WOW wake for the next live socket (%.1fs)",
            WOW_WAKE_QUEUE_SECONDS,
        )
        return 1

    async def _deliver_pending_wake(self) -> None:
        try:
            while (deadline := self._wake_pending_until) is not None:
                if asyncio.get_running_loop().time() > deadline:
                    self._wake_pending_until = None
                    self._wake_expired += 1
                    LOGGER.debug("Discarded expired native WOW wake")
                    return
                for writer in tuple(self._writers):
                    if writer.is_closing():
                        continue
                    try:
                        writer.write(build_wake_packet())
                        await writer.drain()
                    except (ConnectionError, OSError):
                        continue
                    self._wake_pending_until = None
                    self._wakes += 1
                    self._last_wake_sent_at = time.time()
                    LOGGER.info(
                        "Sent queued native WOW wake to %s",
                        writer.get_extra_info("peername"),
                    )
                    return
                await asyncio.sleep(WOW_WAKE_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        finally:
            if self._wake_task is asyncio.current_task():
                self._wake_task = None
                if (
                    self._server is not None
                    and self._wake_pending_until is not None
                ):
                    self._wake_task = asyncio.create_task(
                        self._deliver_pending_wake()
                    )

    def status(self) -> WowStatus:
        peers = []
        for writer in self._writers:
            peer = writer.get_extra_info("peername")
            if peer:
                peers.append(str(peer[0]))
        return WowStatus(
            listening=self._server is not None,
            port=self._port,
            connections=len(self._writers),
            peers=tuple(sorted(set(peers))),
            reports=self._reports,
            last_report_at=self._last_report_at,
            wakes=self._wakes,
            last_wake_sent_at=self._last_wake_sent_at,
            wake_requests=self._wake_requests,
            wake_pending=self._wake_pending_until is not None,
            wake_expired=self._wake_expired,
            verified_pir_generation=self._verified_pir_generation,
            last_verified_pir_at=self._last_verified_pir_at,
            last_verified_pir_source=self._last_verified_pir_source,
        )

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if peer else None
        stale_writers = tuple(
            existing
            for existing in self._writers
            if peer_ip is not None
            and (existing_peer := existing.get_extra_info("peername"))
            and str(existing_peer[0]) == peer_ip
        )
        for stale_writer in stale_writers:
            self._writers.discard(stale_writer)
            stale_writer.close()
        if stale_writers:
            await asyncio.gather(
                *(writer.wait_closed() for writer in stale_writers),
                return_exceptions=True,
            )
            LOGGER.info(
                "Replaced %s stale WOW connection(s) from %s",
                len(stale_writers),
                peer_ip,
            )
        self._writers.add(writer)
        LOGGER.info("WOW connection opened from %s", peer)
        buffer = bytearray()
        try:
            while data := await reader.read(4096):
                buffer.extend(data)
                for message in extract_wow_messages(buffer):
                    if len(message) != WOW_REPORT_BYTES:
                        LOGGER.debug(
                            "Ignoring %s-byte WOW message from %s",
                            len(message),
                            peer,
                        )
                        continue
                    try:
                        reply = build_real_ack(message)
                    except ValueError:
                        LOGGER.warning("Ignoring invalid WOW report from %s", peer)
                        continue
                    writer.write(reply)
                    await writer.drain()
                    self._reports += 1
                    self._last_report_at = time.time()
                    for callback in self._report_listeners:
                        try:
                            callback(self._last_report_at, self._reports)
                        except Exception:  # pragma: no cover - defensive isolation
                            LOGGER.exception("WOW report listener failed")
        except (ConnectionError, OSError):
            LOGGER.debug("WOW connection lost from %s", peer)
        finally:
            self._writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            LOGGER.info("WOW connection closed from %s", peer)
