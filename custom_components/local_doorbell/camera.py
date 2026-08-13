from __future__ import annotations

import asyncio
from secrets import token_hex
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiohttp import ClientError, ClientTimeout
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import _native_arm_session, _native_stop_session
from .const import (
    DATA_API,
    DATA_CAMERAS,
    DATA_CMD_SERVER,
    DATA_COORDINATOR,
    DATA_STATUS_PROVIDER,
    DOMAIN,
    FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
)


STREAM_SESSION_QUERY = "ha_session"
# m500_rtspd itself waits up to 8s (SNAPSHOT_TIMEOUT_SECONDS) server-side for
# the on-device capture before answering; give the client a bit of headroom
# past that instead of racing it.
NATIVE_SNAPSHOT_TIMEOUT_SECONDS = 10
# Bound for the session async_camera_image arms for itself when nothing else
# already has media active. Only needs to outlast the snapshot fetch above;
# also released explicitly the moment the fetch finishes either way.
NATIVE_SNAPSHOT_HOLD_SECONDS = 15


def _with_stream_session(source: str, token: str) -> str:
    parts = urlsplit(source)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != STREAM_SESSION_QUERY
    ]
    query.append((STREAM_SESSION_QUERY, token))
    return urlunsplit(parts._replace(query=urlencode(query)))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    cameras = [
        LocalDoorbellCamera(
            entry.entry_id,
            data,
            "av",
            "Camera",
            "rtsp_av_url",
        ),
        LocalDoorbellCamera(
            entry.entry_id,
            data,
            "video",
            "Video Only",
            "rtsp_video_url",
        ),
    ]
    data[DATA_CAMERAS] = cameras
    async_add_entities(cameras)


class LocalDoorbellCamera(CoordinatorEntity, Camera):
    def __init__(self, entry_id: str, data: dict, key: str, name: str, url_key: str):
        CoordinatorEntity.__init__(self, data[DATA_COORDINATOR])
        Camera.__init__(self)
        self._data = data
        self._api = data[DATA_API]
        self._url_key = url_key
        self._attr_unique_id = f"{entry_id}_camera_{key}"
        self._attr_name = f"Local Doorbell {name}"
        self._attr_supported_features = CameraEntityFeature.STREAM
        # Stills are served by async_camera_image() below, straight from the
        # device's native snapshot endpoint. Not use_stream_for_stills: this
        # HA core build has no _attr_use_stream_for_stills wiring, so setting
        # it is a silent no-op -- async_camera_image() is the real fallback
        # the snapshot/thumbnail services call, and pointing it at the
        # device avoids needing an active RTSP/ffmpeg session for a still.
        # The entity is a wakeable endpoint; media activity is exposed separately.
        self._attr_is_on = True
        self._stream_session_token: str | None = None
        self._provider_source: str | None = None
        self._provider_refresh_lock = asyncio.Lock()

    def _stream_source_from_data(self) -> str | None:
        sidecar = self.coordinator.data.get("stream", {}).get("sidecar", {})
        source = sidecar.get(self._url_key)
        if not isinstance(source, str) or not source:
            return None
        if self._stream_session_token is None:
            return source
        return _with_stream_session(source, self._stream_session_token)

    async def stream_source(self) -> str | None:
        return self._stream_source_from_data()

    def _snapshot_url_from_data(self) -> str | None:
        sidecar = self.coordinator.data.get("stream", {}).get("sidecar", {})
        url = sidecar.get("snapshot_url")
        return url if isinstance(url, str) and url else None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Fetch a still frame from the device's own native snapshot capture.

        m500_rtspd's /snapshot.jpg does not need an active RTSP viewer --
        confirmed live: it gates purely on talk_peer (media peers attached),
        then signals the device to run its own native capture (the same
        TASK(snap)/FASTBOOT_getJpeg path seen over UART on every wake) and
        serves the result. The HTTP connection is left open server-side
        while that capture completes (up to ~8s), so no client-side
        pre-delay is needed either.

        This method is self-contained: it wakes and arms just enough of a
        session to get talk_peer ready, then releases it again -- callers
        (e.g. camera.snapshot from an automation) do not need to call
        local_doorbell.start_stream/stop_stream themselves. That service is
        for the actual viewer (it also recycles the go2rtc stream-provider
        token via refresh_all(recycle_stream=True), which a background
        notification snapshot has no business triggering, and could
        otherwise interrupt someone already watching). If a session is
        already active for real viewing, this reuses it and leaves it alone
        entirely -- it only tears down a session it armed itself.
        """
        status_provider = self._data[DATA_STATUS_PROVIDER]
        armed_here = False
        if not status_provider.media_active:
            try:
                armed_here = await _native_arm_session(
                    self._data,
                    NATIVE_SNAPSHOT_HOLD_SECONDS,
                    wake_wait_seconds=FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
                    require_media=True,
                )
            except HomeAssistantError:
                # _native_arm_session already released its own partial
                # session before raising (no device address / media never
                # became ready) -- nothing here was left armed to clean up.
                armed_here = False
        try:
            url = self._snapshot_url_from_data()
            if url is not None:
                session = async_get_clientsession(self.hass)
                try:
                    async with session.get(
                        url,
                        timeout=ClientTimeout(total=NATIVE_SNAPSHOT_TIMEOUT_SECONDS),
                    ) as response:
                        if response.status == 200:
                            return await response.read()
                except (ClientError, TimeoutError):
                    pass

            provider = self._webrtc_provider
            if provider is not None:
                try:
                    image = await provider.async_get_image(
                        self, width=width, height=height
                    )
                except Exception:  # noqa: BLE001 - provider internals are not ours
                    image = None
                if image:
                    return image

            return None
        finally:
            if armed_here:
                # Defer rather than hard-close: a same-boot Answer/start_talk
                # racing this background snapshot (both fire off the same
                # ring) must be able to reuse the still-open command
                # connection instead of finding it slammed shut and having
                # to WOW-wake the device from scratch within its own wait
                # budget. UART-confirmed on 2026-08-07: a hard
                # _native_stop_session() here closed the connection ~1.8s
                # after it opened, well inside the chime window, and the
                # following Answer press then lost the reconnect race
                # entirely ("Device did not wake in time").
                await self._data[DATA_CMD_SERVER].defer_session_stop()

    async def async_refresh_stream_provider(self) -> None:
        """Refresh HA's WebRTC provider after the dynamic RTSP URL changes."""
        source = self._stream_source_from_data()
        async with self._provider_refresh_lock:
            if source == self._provider_source:
                return
            await self.async_refresh_providers()
            self._provider_source = source

    async def async_recycle_stream_provider(self) -> None:
        """Give the next go2rtc offer a new producer source identity."""
        async with self._provider_refresh_lock:
            self._stream_session_token = token_hex(8)
            await self.async_refresh_providers()
            self._provider_source = self._stream_source_from_data()

    @callback
    def _handle_coordinator_update(self) -> None:
        source = self._stream_source_from_data()
        if source != self._provider_source:
            self.hass.async_create_task(
                self.async_refresh_stream_provider(),
                f"local_doorbell refresh WebRTC provider for {self.entity_id}",
            )
        super()._handle_coordinator_update()

    async def async_turn_on(self) -> None:
        if not await _native_arm_session(
            self._data,
            180,
            wake_wait_seconds=FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
            require_media=True,
        ):
            await self._api.start_stream()
            self._data[DATA_STATUS_PROVIDER].mark_media_active(180)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        self._data[DATA_STATUS_PROVIDER].clear_media_active()
        if not await _native_stop_session(self._data):
            await self._api.stop_stream()
        await self.coordinator.async_request_refresh()
