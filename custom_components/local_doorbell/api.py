from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession

TALK_WAKE_GRACE_SECONDS = 35
TALK_TEST_SESSION_SECONDS = 60
WIFI_WAKE_SESSION_TIMEOUT_SECONDS = 30
RING_PREWARM_VIEWER_SECONDS = 90
RING_PREWARM_AUTO_STOP_SECONDS = 45
RTSP_READY_TIMEOUT_SECONDS = 20.0
RTSP_PROBE_TIMEOUT_SECONDS = 1.0
RTSP_PROBE_INTERVAL_SECONDS = 0.5


class LocalDoorbellApiError(Exception):
    """Raised when the local doorbell control API rejects a request."""


async def _rtsp_stream_ready(url: str) -> bool:
    writer = None
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "rtsp" or not parsed.hostname:
            return False
        port = parsed.port or 554
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(parsed.hostname, port),
            timeout=RTSP_PROBE_TIMEOUT_SECONDS,
        )
        request = (
            f"DESCRIBE {url} RTSP/1.0\r\n"
            "CSeq: 1\r\n"
            "Accept: application/sdp\r\n"
            "User-Agent: Home-Assistant-Local-Doorbell\r\n"
            "\r\n"
        )
        writer.write(request.encode("ascii"))
        await asyncio.wait_for(
            writer.drain(),
            timeout=RTSP_PROBE_TIMEOUT_SECONDS,
        )
        status_line = await asyncio.wait_for(
            reader.readline(),
            timeout=RTSP_PROBE_TIMEOUT_SECONDS,
        )
        return status_line.startswith(b"RTSP/1.0 200 ")
    except (OSError, TimeoutError, ValueError):
        return False
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError, TimeoutError):
                await writer.wait_closed()


async def wait_for_rtsp_ready(
    url: str, timeout_seconds: float = RTSP_READY_TIMEOUT_SECONDS
) -> bool:
    """Wait until the device answers a real RTSP DESCRIBE successfully."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout_seconds)
    while loop.time() < deadline:
        if await _rtsp_stream_ready(url):
            return True
        await asyncio.sleep(RTSP_PROBE_INTERVAL_SECONDS)
    return False


class LocalDoorbellApi:
    def __init__(self, session: ClientSession, host: str, port: int, token: str) -> None:
        self._session = session
        self._base_url = f"http://{host}:{port}"
        self._headers = {"Authorization": f"Bearer {token}"}

    async def get(self, path: str) -> dict[str, Any]:
        try:
            async with self._session.get(
                f"{self._base_url}{path}", headers=self._headers
            ) as response:
                data = await response.json()
        except ClientError as exc:
            raise LocalDoorbellApiError(str(exc)) from exc
        if not data.get("ok"):
            raise LocalDoorbellApiError(str(data.get("error", "request failed")))
        return data

    async def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with self._session.post(
                f"{self._base_url}{path}",
                headers=self._headers,
                json=body or {},
            ) as response:
                data = await response.json()
        except ClientError as exc:
            raise LocalDoorbellApiError(str(exc)) from exc
        if not data.get("ok"):
            raise LocalDoorbellApiError(str(data.get("error", "request failed")))
        return data

    async def post_audio(self, raw: bytes) -> dict[str, Any]:
        try:
            async with self._session.post(
                f"{self._base_url}/talk/audio",
                headers={
                    **self._headers,
                    "Content-Type": "application/octet-stream",
                },
                data=raw,
            ) as response:
                data = await response.json()
        except ClientError as exc:
            raise LocalDoorbellApiError(str(exc)) from exc
        if not data.get("ok"):
            raise LocalDoorbellApiError(str(data.get("error", "request failed")))
        return data

    async def status(self) -> dict[str, Any]:
        return await self.get("/status")

    async def events(self) -> dict[str, Any]:
        return await self.get("/events")

    async def latest_snapshot(self) -> dict[str, Any]:
        return await self.get("/snapshot/latest")

    async def start_stream(
        self,
        *,
        hold_seconds: int = 180,
        auto_stop_seconds: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "wake": True,
            "wake_seconds": 20,
            "hold_seconds": hold_seconds,
            "app_video_recv_rate": 1024,
            "maintain_app_session": True,
            "auto_stop": True,
        }
        if auto_stop_seconds is not None:
            body["auto_stop_seconds"] = auto_stop_seconds
        return await self.post(
            "/stream/start",
            body,
        )

    async def stop_stream(self) -> dict[str, Any]:
        return await self.post("/stream/stop")

    async def prewarm_ring_call(self) -> dict[str, Any]:
        return await self.post(
            "/stream/start",
            {
                "wake": False,
                "hold_seconds": RING_PREWARM_VIEWER_SECONDS,
                "auto_stop": True,
                "auto_stop_seconds": RING_PREWARM_AUTO_STOP_SECONDS,
                "maintain_app_session": True,
                "native_talkback_live": True,
                "live_talkback_seconds": 30,
            },
        )

    async def wake_wifi(self) -> dict[str, Any]:
        return await self.post(
            "/doorbell/wake",
            {
                "seconds": 1.5,
                "session_timeout_seconds": WIFI_WAKE_SESSION_TIMEOUT_SECONDS,
            },
        )

    async def set_wow_target_ip(self, ip: str) -> dict[str, Any]:
        return await self.post("/wow-target-ip", {"ip": ip})

    async def restore_local_wow_target(self) -> dict[str, Any]:
        return await self.post("/wow-target-ip", {"restore_local": True})

    async def set_talk_test_tone(self, enabled: bool) -> dict[str, Any]:
        if not enabled:
            await self.post("/talk/stop")
            return await self.post("/stream/stop")
        return await self.post(
            "/stream/start",
            {
                "wake": True,
                "wake_seconds": 8,
                "hold_seconds": TALK_TEST_SESSION_SECONDS,
                "auto_stop": True,
                "auto_stop_seconds": TALK_TEST_SESSION_SECONDS,
                "maintain_app_session": True,
                "native_talkback_test": True,
                "talkback_seconds": 1.0,
            },
        )

    async def start_talk(self, timeout_seconds: int = 30) -> dict[str, Any]:
        timeout_seconds = max(1, min(timeout_seconds, 30))
        session_seconds = timeout_seconds + TALK_WAKE_GRACE_SECONDS
        await self.post("/talk/start")
        result = await self.post(
            "/stream/start",
            {
                "wake": True,
                "wake_seconds": 8,
                "hold_seconds": session_seconds,
                "auto_stop": True,
                "auto_stop_seconds": session_seconds,
                "maintain_app_session": True,
                "native_talkback_live": True,
                "live_talkback_seconds": timeout_seconds,
            },
        )
        try:
            await self._wait_for_rtsp_ready(result)
        except LocalDoorbellApiError:
            with suppress(LocalDoorbellApiError):
                await self.stop_talk()
            raise
        return result

    async def _wait_for_rtsp_ready(self, result: dict[str, Any]) -> None:
        stream_url = (
            result.get("stream", {})
            .get("sidecar", {})
            .get("rtsp_av_url")
        )
        if not isinstance(stream_url, str) or not stream_url:
            raise LocalDoorbellApiError("stream start response omitted the RTSP URL")

        if await wait_for_rtsp_ready(stream_url):
            return
        raise LocalDoorbellApiError(
            "RTSP stream did not become ready within 20 seconds"
        )

    async def stop_talk(self) -> dict[str, Any]:
        await self.post("/talk/stop")
        return await self.post("/stream/stop")

    async def send_talk_audio(self, raw: bytes) -> dict[str, Any]:
        if not raw or len(raw) % 640:
            raise LocalDoorbellApiError(
                "talk audio must contain whole 640-byte PCM frames"
            )
        return await self.post_audio(raw)

    async def set_motion_enabled(self, enabled: bool) -> dict[str, Any]:
        return await self.post("/motion/set", {"enabled": enabled})

    async def set_pir_limit(
        self,
        check_second: int,
        check_count: int,
        sleep_second: int,
    ) -> dict[str, Any]:
        return await self.post(
            "/pir-limit/set",
            {
                "check_second": check_second,
                "check_count": check_count,
                "sleep_second": sleep_second,
            },
        )

    async def restore_pir_limit_defaults(self) -> dict[str, Any]:
        return await self.post("/pir-limit/set", {"restore_defaults": True})

    async def start_talk_test_tone(self) -> dict[str, Any]:
        return await self.set_talk_test_tone(True)

    async def stop_talk_test_tone(self) -> dict[str, Any]:
        return await self.set_talk_test_tone(False)

    async def stream_status(self) -> dict[str, Any]:
        return await self.get("/stream/status")
