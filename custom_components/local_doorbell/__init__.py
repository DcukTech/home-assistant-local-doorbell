from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path

import voluptuous as vol
from aiohttp import ClientError, ClientTimeout

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url, async_register_built_in_panel
from homeassistant.components import network
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    DOMAIN as LOVELACE_DOMAIN,
    MODE_STORAGE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ID, CONF_TYPE, CONF_URL, Platform
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import LocalDoorbellApi
from .cmd import (
    CmdServer,
    build_registration_origin,
    derive_registration_host,
    ensure_self_signed_cert,
)
from .const import (
    CONF_HOST,
    CONF_GDXP_PORT,
    CONF_REGISTRATION_HOST,
    CONF_DEVICE_HOST,
    CONF_DEVICE_HARDWARE_CATEGORY,
    CONF_DEVICE_MCU_VERSION,
    CONF_DEVICE_PIR_COUNT,
    CONF_DEVICE_SOC_VERSION,
    CONF_PORT,
    CONF_TOKEN,
    DATA_API,
    DATA_CAMERAS,
    DATA_CMD_SERVER,
    DATA_COORDINATOR,
    DATA_GDXP_SERVER,
    DATA_REGISTRATION_ORIGIN,
    DATA_STATUS_PROVIDER,
    DATA_WOW_SERVER,
    DEFAULT_CMD_PORT,
    DEFAULT_GDXP_PORT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_WOW_PORT,
    DOMAIN,
    FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
    FRONTEND_CARD_PATH,
    FRONTEND_CARD_URL,
    FRONTEND_URL_PATH,
    MAINTENANCE_NATIVE_WAKE_GRACE_SECONDS,
)
from .gdxp import GdxpServer, load_ota_artifact
from .native_status import NativeMaintenanceError, NativeStatusProvider
from .networking import select_registration_host
from .websocket import websocket_pairing_qr, websocket_talk_audio
from .wow import WowServer

PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.NUMBER,
    Platform.SENSOR,
)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
LOGGER = logging.getLogger(__name__)

SERVICE_START_STREAM = "start_stream"
SERVICE_STOP_STREAM = "stop_stream"
SERVICE_WAKE = "wake"
SERVICE_SET_WOW_TARGET = "set_wow_target"
SERVICE_SET_SERVER_ENDPOINT = "set_server_endpoint"
SERVICE_RESTORE_LOCAL_WOW = "restore_local_wow"
SERVICE_TALK_TEST_TONE = "talk_test_tone"
SERVICE_START_TALK = "start_talk"
SERVICE_STOP_TALK = "stop_talk"
SERVICE_RECYCLE_STREAM = "recycle_stream"
SERVICE_SET_MOTION = "set_motion"
SERVICE_SET_PIR_LIMIT = "set_pir_limit"
SERVICE_RESTORE_PIR_LIMIT_DEFAULTS = "restore_pir_limit_defaults"
SERVICE_START_NATIVE_SESSION = "start_native_session"
SERVICE_STOP_NATIVE_SESSION = "stop_native_session"
SERVICE_START_MAINTENANCE_SSH = "start_maintenance_ssh"
SERVICE_STOP_MAINTENANCE_SSH = "stop_maintenance_ssh"
SERVICE_ENABLE_RELAY = "enable_relay"
SERVICE_PUSH_OTA = "push_ota"
SERVICE_PUSH_PROPERTIES = "push_properties"
SERVICE_ARM_PAIRING = "arm_pairing"
SERVICE_DISARM_PAIRING = "disarm_pairing"
STATUS_UPDATE_INTERVAL = timedelta(seconds=2)
PIR_IMAGE_MAX_BYTES = 2 * 1024 * 1024
PIR_IMAGE_FETCH_TIMEOUT_SECONDS = 3.5
DEFAULT_OTA_FIRMWARE_VERSION = "9.9.9"
DEFAULT_OTA_MCU_VERSION = "1.1.2"

START_STREAM_SCHEMA = vol.Schema(
    {
        vol.Optional("hold_seconds", default=180): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=180)
        ),
        vol.Optional("auto_stop_seconds"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=900)
        ),
    }
)
SET_WOW_TARGET_SCHEMA = vol.Schema({vol.Required("ip"): cv.string})
SET_SERVER_ENDPOINT_SCHEMA = vol.Schema({vol.Optional("origin"): cv.string})
TALK_TEST_TONE_SCHEMA = vol.Schema({vol.Required("enabled", default=True): cv.boolean})
START_TALK_SCHEMA = vol.Schema(
    {
        vol.Optional("timeout_seconds", default=30): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=30)
        )
    }
)
SET_MOTION_SCHEMA = vol.Schema({vol.Required("enabled", default=True): cv.boolean})
START_NATIVE_SESSION_SCHEMA = vol.Schema(
    {
        vol.Optional("hold_seconds", default=180): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=180)
        )
    }
)
START_MAINTENANCE_SSH_SCHEMA = vol.Schema(
    {
        vol.Optional("duration_seconds", default=180): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=180)
        )
    }
)
ENABLE_RELAY_SCHEMA = vol.Schema(
    {
        vol.Optional("ip"): cv.string,
        vol.Optional("video_port"): vol.Coerce(int),
        vol.Optional("audio_port"): vol.Coerce(int),
        vol.Optional("speak_port"): vol.Coerce(int),
    }
)
PUSH_OTA_SCHEMA = vol.Schema(
    {
        vol.Optional("url"): cv.string,
        vol.Optional("path"): cv.string,
        vol.Optional("sha256"): cv.string,
        vol.Optional("url_ttl_seconds", default=300): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=900)
        ),
        vol.Optional(
            "firmware_ver", default=DEFAULT_OTA_FIRMWARE_VERSION
        ): cv.string,
        vol.Optional("mcu_ver", default=DEFAULT_OTA_MCU_VERSION): cv.string,
        vol.Optional("hold_seconds", default=180): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=180)
        ),
    }
)
SET_PIR_LIMIT_SCHEMA = vol.Schema(
    {
        vol.Required("check_second"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=3600)
        ),
        vol.Required("check_count"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=100)
        ),
        vol.Required("sleep_second"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=3600)
        ),
    }
)
# Generic diagnostic escape hatch onto opcode 131092 (property push) for any
# category not already covered by a dedicated service (set_motion,
# set_pir_limit, ...). Native-only -- no PC control API fallback exists for
# this, and none should be added; if the command channel isn't up, the call
# just does nothing rather than silently reaching for a dead endpoint.
PUSH_PROPERTIES_SCHEMA = vol.Schema(
    {
        vol.Required("category"): cv.string,
        vol.Required("value"): vol.Coerce(int),
    }
)
ARM_PAIRING_SCHEMA = vol.Schema(
    {
        vol.Optional("ttl_seconds", default=900): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=900)
        )
    }
)


async def _async_ensure_frontend_resource(hass: HomeAssistant) -> None:
    """Persist the card module so every HA client loads it.

    ``add_extra_js_url`` remains as an early bootstrap path, but the Android
    Companion App can retain a frontend session which never consumes that
    registry. A storage-mode Lovelace resource is fetched by every dashboard
    client and is therefore the cross-client source of truth.
    """
    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    if lovelace_data is None or lovelace_data.resource_mode != MODE_STORAGE:
        LOGGER.warning(
            "Cannot persist the Local Doorbell dashboard module because "
            "Lovelace resources are not in storage mode"
        )
        return

    resources = lovelace_data.resources
    # Loading is lazy on several supported HA releases. async_get_info() is the
    # public, guarded way to load before inspecting or mutating the collection.
    await resources.async_get_info()
    owned_resources = [
        item
        for item in resources.async_items()
        if str(item.get(CONF_URL, "")).split("?", 1)[0] == FRONTEND_CARD_PATH
    ]

    desired = {CONF_RESOURCE_TYPE_WS: "module", CONF_URL: FRONTEND_CARD_URL}
    if not owned_resources:
        await resources.async_create_item(desired)
        return

    primary = owned_resources[0]
    if (
        primary.get(CONF_URL) != FRONTEND_CARD_URL
        or primary.get(CONF_TYPE) != "module"
    ):
        await resources.async_update_item(primary[CONF_ID], desired)

    # Earlier manual setup instructions could leave multiple entries for this
    # integration. They all point at the integration-owned path, so retain one
    # current module and remove only its redundant siblings.
    for duplicate in owned_resources[1:]:
        await resources.async_delete_item(duplicate[CONF_ID])


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    frontend_path = Path(__file__).parent / "frontend"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_URL_PATH, str(frontend_path), False)]
    )
    add_extra_js_url(hass, FRONTEND_CARD_URL)
    await _async_ensure_frontend_resource(hass)
    async_register_built_in_panel(
        hass,
        "local-doorbell-call-card",
        sidebar_title="Doorbell",
        sidebar_icon="mdi:doorbell-video",
        frontend_url_path="local-doorbell",
        require_admin=False,
        update=True,
    )
    async_register_built_in_panel(
        hass,
        "local-doorbell-pairing-card",
        sidebar_title="Doorbell pairing",
        sidebar_icon="mdi:doorbell-video",
        frontend_url_path="local-doorbell-pairing",
        require_admin=True,
        update=True,
    )
    websocket_api.async_register_command(hass, websocket_talk_audio)
    websocket_api.async_register_command(hass, websocket_pairing_qr)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Persist the detected HA LAN identity for entries created before 0.8."""
    if entry.version >= 2:
        return True

    data = dict(entry.data)
    if not data.get(CONF_REGISTRATION_HOST):
        adapters = await network.async_get_adapters(hass)
        registration_host = select_registration_host(
            getattr(hass.config, "internal_url", None), adapters
        )
        if registration_host:
            data[CONF_REGISTRATION_HOST] = registration_host
    data.setdefault(CONF_GDXP_PORT, DEFAULT_GDXP_PORT)
    hass.config_entries.async_update_entry(entry, data=data, version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    api = LocalDoorbellApi(
        session,
        entry.data.get(CONF_HOST, DEFAULT_HOST),
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data.get(CONF_TOKEN, ""),
    )

    wow_server = WowServer(port=DEFAULT_WOW_PORT)
    try:
        await wow_server.start()
    except OSError as exc:
        LOGGER.error("Unable to start native WOW listener: %s", exc)

    registration_port = entry.data.get(CONF_GDXP_PORT, DEFAULT_GDXP_PORT)
    cmd_server = CmdServer(
        port=DEFAULT_CMD_PORT,
        registration_port=registration_port,
    )
    try:
        cert_path = Path(hass.config.path(DOMAIN, "cmd_cert.pem"))
        key_path = Path(hass.config.path(DOMAIN, "cmd_key.pem"))
        registration_host = entry.data.get(CONF_REGISTRATION_HOST) or derive_registration_host(
            getattr(hass.config, "internal_url", None),
            entry.data.get(CONF_HOST, DEFAULT_HOST),
        )
        registration_origin = build_registration_origin(
            registration_host,
            registration_port,
        )
        await hass.async_add_executor_job(
            ensure_self_signed_cert, cert_path, key_path, registration_host
        )
        LOGGER.info("Registration certificate identity is %s", registration_host)
        await cmd_server.start(cert_path, key_path)
    except OSError as exc:
        LOGGER.error("Unable to start native command listener: %s", exc)

    gdxp_server = GdxpServer(
        port=registration_port,
        pir_image_path=Path(
            hass.config.path("www", "local_doorbell_motion.jpg")
        ),
    )
    gdxp_server.set_ports(DEFAULT_CMD_PORT, DEFAULT_WOW_PORT)
    gdxp_server.set_registered_versions(
        entry.data.get(CONF_DEVICE_MCU_VERSION),
        entry.data.get(CONF_DEVICE_SOC_VERSION),
        entry.data.get(CONF_DEVICE_HARDWARE_CATEGORY),
    )

    def persist_pairing_identity(identity: dict) -> None:
        updated = dict(entry.data)
        updated.update(
            {
                CONF_DEVICE_MCU_VERSION: identity["mcu_version"],
                CONF_DEVICE_SOC_VERSION: identity["soc_version"],
                CONF_DEVICE_HARDWARE_CATEGORY: identity["hardware_category"],
            }
        )
        hass.config_entries.async_update_entry(entry, data=updated)

    gdxp_server.add_pairing_listener(persist_pairing_identity)
    try:
        await gdxp_server.start(cert_path, key_path)
    except OSError as exc:
        LOGGER.error("Unable to start native registration listener: %s", exc)

    status_provider = NativeStatusProvider(
        session,
        cmd_server,
        wow_server,
        entry.data.get(CONF_DEVICE_HOST),
    )
    coordinator = DataUpdateCoordinator(
        hass,
        LOGGER,
        name=DOMAIN,
        update_method=status_provider.async_status,
        update_interval=STATUS_UPDATE_INTERVAL,
    )

    def handle_registration_pir() -> None:
        hass.async_create_task(
            coordinator.async_request_refresh(),
            "local_doorbell native PIR refresh",
        )

    pir_image_task: asyncio.Task | None = None

    async def fetch_passive_pir_image() -> None:
        device_ip = _current_device_ip(
            cmd_server,
            wow_server,
            entry.data.get(CONF_DEVICE_HOST),
        )
        if device_ip is None:
            LOGGER.warning(
                "Native PIR image skipped because the device address is unknown"
            )
            return
        payload = await _async_fetch_passive_pir_jpeg(session, device_ip)
        if payload is None:
            LOGGER.debug("Native PIR image was not available from %s", device_ip)
            return
        try:
            await gdxp_server.async_accept_native_pir_jpeg(payload)
        except ValueError as exc:
            LOGGER.warning(
                "Native PIR image from %s was rejected: %s", device_ip, exc
            )
            return
        LOGGER.info(
            "Stored passive native PIR image from %s (%s bytes)",
            device_ip,
            len(payload),
        )

    def handle_pir_direct_image() -> None:
        nonlocal pir_image_task
        if pir_image_task is not None and not pir_image_task.done():
            return
        pir_image_task = hass.async_create_task(
            fetch_passive_pir_image(),
            "local_doorbell passive PIR image",
        )

    def cancel_pir_image_task() -> None:
        if pir_image_task is not None and not pir_image_task.done():
            pir_image_task.cancel()

    gdxp_server.add_pir_listener(handle_registration_pir)
    gdxp_server.add_pir_direct_listener(handle_pir_direct_image)
    entry.async_on_unload(cancel_pir_image_task)
    await coordinator.async_config_entry_first_refresh()

    data = {
        DATA_API: api,
        DATA_COORDINATOR: coordinator,
        DATA_WOW_SERVER: wow_server,
        DATA_CMD_SERVER: cmd_server,
        DATA_GDXP_SERVER: gdxp_server,
        DATA_REGISTRATION_ORIGIN: registration_origin,
        DATA_STATUS_PROVIDER: status_provider,
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = data
    _async_register_services(hass)

    try:
        last_known_pir_count: int | None = int(
            entry.data.get(CONF_DEVICE_PIR_COUNT)
        )
    except (TypeError, ValueError):
        last_known_pir_count = None
    previous_ring_count = _ring_count(coordinator.data)

    async def prewarm_ring_call() -> None:
        try:
            if not await _native_arm_session(
                data, 45, wake_wait_seconds=0, require_media=True
            ):
                LOGGER.warning("Ring call pre-warm had no HA-owned command connection")
        except HomeAssistantError as exc:
            LOGGER.warning("Ring call pre-warm failed: %s", exc)

    def handle_status_update() -> None:
        nonlocal previous_ring_count
        current_ring_count = _ring_count(coordinator.data)
        if (
            previous_ring_count is not None
            and current_ring_count is not None
            and current_ring_count > previous_ring_count
        ):
            hass.async_create_task(
                prewarm_ring_call(),
                "local_doorbell ring call pre-warm",
            )
        previous_ring_count = current_ring_count

    entry.async_on_unload(coordinator.async_add_listener(handle_status_update))

    def handle_native_status(_message: dict) -> None:
        nonlocal last_known_pir_count
        current_pir_count = _pir_count_from_message(_message)
        if (
            current_pir_count is not None
            and current_pir_count != last_known_pir_count
        ):
            last_known_pir_count = current_pir_count
            updated = dict(entry.data)
            updated[CONF_DEVICE_PIR_COUNT] = current_pir_count
            hass.config_entries.async_update_entry(entry, data=updated)
        gdxp_server.mark_ota_reconnected(
            cmd_server.status().connection_generation
        )
        hass.async_create_task(
            coordinator.async_request_refresh(),
            "local_doorbell native status refresh",
        )

    cmd_server.add_status_listener(handle_native_status)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry_data = hass.data[DOMAIN].pop(entry.entry_id)
        await entry_data[DATA_WOW_SERVER].stop()
        await entry_data[DATA_CMD_SERVER].stop()
        await entry_data[DATA_GDXP_SERVER].stop()
        if not hass.data[DOMAIN]:
            for service in (
                SERVICE_START_STREAM,
                SERVICE_STOP_STREAM,
                SERVICE_WAKE,
                SERVICE_SET_WOW_TARGET,
                SERVICE_SET_SERVER_ENDPOINT,
                SERVICE_RESTORE_LOCAL_WOW,
                SERVICE_TALK_TEST_TONE,
                SERVICE_START_TALK,
                SERVICE_STOP_TALK,
                SERVICE_RECYCLE_STREAM,
                SERVICE_SET_MOTION,
                SERVICE_SET_PIR_LIMIT,
                SERVICE_RESTORE_PIR_LIMIT_DEFAULTS,
                SERVICE_START_NATIVE_SESSION,
                SERVICE_STOP_NATIVE_SESSION,
                SERVICE_START_MAINTENANCE_SSH,
                SERVICE_STOP_MAINTENANCE_SSH,
                SERVICE_ENABLE_RELAY,
                SERVICE_PUSH_OTA,
                SERVICE_ARM_PAIRING,
                SERVICE_DISARM_PAIRING,
            ):
                hass.services.async_remove(DOMAIN, service)
    return unload_ok


def _first_entry_data(hass: HomeAssistant):
    entries = hass.data.get(DOMAIN, {})
    if not entries:
        return None
    return next(iter(entries.values()))


async def _ensure_command_connection(
    data, *, wake_wait_seconds: float = FALLBACK_NATIVE_WAKE_GRACE_SECONDS
) -> bool:
    """Wake the device if needed so a command-channel write has somewhere to go.

    Used by property-write handlers (WOW target, motion enable, PIR limit)
    that previously only checked for an *already open* command connection
    and fell straight to the PC control API otherwise -- since the device is
    normally asleep between sessions, that meant they always hit the (now
    permanently stopped) PC fallback. Same wake-and-wait as
    _native_arm_session, without arming a session hold.
    """
    cmd_server = data[DATA_CMD_SERVER]
    if await cmd_server.wait_for_connection(0):
        return True
    if not await data[DATA_WOW_SERVER].wake():
        LOGGER.debug("No HA-owned WOW connection; cannot native-wake")
        return False
    return await cmd_server.wait_for_connection(wake_wait_seconds)


async def _native_arm_session(
    data,
    hold_seconds: int,
    *,
    wake_wait_seconds: float = 20,
    require_media: bool = False,
) -> bool:
    """Wake the device if needed and arm a bounded native session hold.

    Returns True if the native command channel handled it; False if the
    caller should fall back to the PC control API.
    """
    cmd_server = data[DATA_CMD_SERVER]
    if not await cmd_server.wait_for_connection(0):
        if not await data[DATA_WOW_SERVER].wake():
            LOGGER.debug("No HA-owned WOW connection; cannot native-wake")
        if not await cmd_server.wait_for_connection(wake_wait_seconds):
            return False
    if not await cmd_server.start_bounded_session(hold_seconds):
        return False
    if not require_media:
        return True

    device_ip = cmd_server.status().last_peer
    if not device_ip:
        await cmd_server.session_stop()
        raise HomeAssistantError("native command connection has no device address")
    if not await data[DATA_STATUS_PROVIDER].async_wait_for_media_ready(device_ip):
        await cmd_server.session_stop()
        raise HomeAssistantError(
            "native device media service did not become ready within 20 seconds"
        )
    data[DATA_STATUS_PROVIDER].mark_media_active(hold_seconds)
    return True


async def _native_stop_session(data) -> bool:
    stopped = await data[DATA_CMD_SERVER].session_stop()
    data[DATA_STATUS_PROVIDER].clear_media_active()
    data[DATA_STATUS_PROVIDER].clear_maintenance_ssh()
    return stopped


def _ring_count(data) -> int | None:
    value = data.get("device", {}).get("info", {}).get("ring_count")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pir_count_from_message(message) -> int | None:
    info = message.get("info", {}) if isinstance(message, dict) else {}
    try:
        return int(info.get("pir_count"))
    except (AttributeError, TypeError, ValueError):
        return None


def _current_device_ip(cmd_server, wow_server, fallback: str | None) -> str | None:
    command_peer = cmd_server.status().last_peer
    if command_peer:
        return command_peer
    wow_peers = wow_server.status().peers
    if wow_peers:
        return wow_peers[-1]
    return fallback


async def _async_fetch_passive_pir_jpeg(session, device_ip: str) -> bytes | None:
    try:
        async with session.get(
            f"http://{device_ip}:8080/latest.jpg",
            headers={"Accept": "image/jpeg"},
            timeout=ClientTimeout(total=PIR_IMAGE_FETCH_TIMEOUT_SECONDS),
        ) as response:
            if response.status != 200:
                return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > PIR_IMAGE_MAX_BYTES:
                    return None
                chunks.append(chunk)
    except (ClientError, TimeoutError):
        return None
    payload = b"".join(chunks)
    if len(payload) < 4 or not payload.startswith(b"\xff\xd8") or not payload.endswith(
        b"\xff\xd9"
    ):
        return None
    return payload


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_START_STREAM):
        return

    async def refresh_all(*, recycle_stream: bool = False) -> None:
        for data in hass.data.get(DOMAIN, {}).values():
            await data[DATA_COORDINATOR].async_request_refresh()
            for camera in data.get(DATA_CAMERAS, ()):
                if recycle_stream:
                    await camera.async_recycle_stream_provider()
                else:
                    await camera.async_refresh_stream_provider()

    async def handle_recycle_stream(call) -> None:
        for data in hass.data.get(DOMAIN, {}).values():
            for camera in data.get(DATA_CAMERAS, ()):
                await camera.async_recycle_stream_provider()

    async def handle_start_stream(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        if not await _native_arm_session(
            data,
            call.data["hold_seconds"],
            wake_wait_seconds=FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
            require_media=True,
        ):
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].start_stream(
                hold_seconds=call.data["hold_seconds"],
                auto_stop_seconds=call.data.get("auto_stop_seconds"),
            )
            data[DATA_STATUS_PROVIDER].mark_media_active(call.data["hold_seconds"])
        await refresh_all(recycle_stream=True)

    async def handle_stop_stream(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        data[DATA_STATUS_PROVIDER].clear_media_active()
        if not await _native_stop_session(data):
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].stop_stream()
        await refresh_all()

    async def handle_wake(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        sent = await data[DATA_WOW_SERVER].wake()
        if not sent:
            LOGGER.debug("No HA-owned WOW connection; using control API fallback")
            await data[DATA_API].wake_wifi()
        await refresh_all()

    async def handle_set_wow_target(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        ip = call.data["ip"]
        sent = False
        if await _ensure_command_connection(data):
            sent = await data[DATA_CMD_SERVER].set_wow_ip(ip)
        if not sent:
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].set_wow_target_ip(ip)
        await refresh_all()

    async def handle_set_server_endpoint(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        origin = call.data.get("origin", data[DATA_REGISTRATION_ORIGIN])
        if not await _native_arm_session(data, 120):
            raise HomeAssistantError(
                "Doorbell is not connected to this Home Assistant instance; "
                "pair it with the HA registration origin first"
            )
        if not await data[DATA_CMD_SERVER].set_server_endpoint(origin):
            await _native_stop_session(data)
            raise HomeAssistantError("Doorbell rejected the server endpoint update")
        LOGGER.info("Sent transactional server endpoint update for %s", origin)
        await refresh_all()

    async def handle_start_native_session(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        sent = await _native_arm_session(
            data, call.data["hold_seconds"], require_media=False
        )
        if not sent:
            LOGGER.debug("No HA-owned command connection for native session start")
        await refresh_all()

    async def handle_stop_native_session(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        await _native_stop_session(data)
        await refresh_all()

    async def handle_start_maintenance_ssh(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        duration = call.data["duration_seconds"]
        if not await _native_arm_session(
            data,
            duration,
            wake_wait_seconds=MAINTENANCE_NATIVE_WAKE_GRACE_SECONDS,
            require_media=False,
        ):
            raise HomeAssistantError("Doorbell did not open a native maintenance session")
        status_provider = data[DATA_STATUS_PROVIDER]
        # Claim the shared media session before yielding again. Otherwise a
        # background camera snapshot can arm its own 15-second hold and queue
        # an 8-second teardown inside this 180-second maintenance window.
        status_provider.mark_media_active(duration)
        cmd_status = data[DATA_CMD_SERVER].status()
        device_ip = cmd_status.last_peer
        try:
            if not device_ip or not await status_provider.async_wait_for_media_ready(
                device_ip
            ):
                raise NativeMaintenanceError("native device peers did not become ready")
            await status_provider.async_start_maintenance_ssh(device_ip, duration)
        except NativeMaintenanceError as error:
            await _native_stop_session(data)
            raise HomeAssistantError(str(error)) from error
        await refresh_all()

    async def handle_stop_maintenance_ssh(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        cmd_status = data[DATA_CMD_SERVER].status()
        device_ip = cmd_status.last_peer
        if device_ip:
            try:
                await data[DATA_STATUS_PROVIDER].async_stop_maintenance_ssh(device_ip)
            except NativeMaintenanceError as error:
                LOGGER.debug("Device SSH stop endpoint unavailable: %s", error)
        await _native_stop_session(data)
        await refresh_all()

    async def handle_enable_relay(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        fields = {
            key: call.data[key]
            for key in ("ip", "video_port", "audio_port", "speak_port")
            if key in call.data
        }
        await data[DATA_CMD_SERVER].relay_enable(**fields)
        await refresh_all()

    async def handle_push_ota(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        supplied_url = call.data.get("url")
        supplied_path = call.data.get("path")
        if bool(supplied_url) == bool(supplied_path):
            raise HomeAssistantError("Supply exactly one of url or path for OTA")

        gdxp_server = data[DATA_GDXP_SERVER]
        gdxp_server.disarm_ota()
        hosted = bool(supplied_path)
        if supplied_path:
            expected_sha256 = call.data.get("sha256")
            if not expected_sha256:
                raise HomeAssistantError("sha256 is required for an HA-hosted OTA")
            firmware_root = Path(hass.config.path(DOMAIN, "firmware"))
            try:
                payload, filename, actual_sha256 = await hass.async_add_executor_job(
                    load_ota_artifact,
                    firmware_root,
                    supplied_path,
                    expected_sha256,
                )
                ota_path = gdxp_server.arm_ota(
                    payload,
                    filename,
                    actual_sha256,
                    ttl_seconds=call.data["url_ttl_seconds"],
                )
            except (OSError, ValueError) as error:
                raise HomeAssistantError(str(error)) from error
            ota_url = f"{data[DATA_REGISTRATION_ORIGIN]}{ota_path}"
        else:
            ota_url = supplied_url
        content = {
            "url": ota_url,
            "firmware_ver": call.data["firmware_ver"],
            "mcu_ver": call.data["mcu_ver"],
        }
        cmd_server = data[DATA_CMD_SERVER]
        if await _native_arm_session(
            data,
            call.data["hold_seconds"],
            wake_wait_seconds=MAINTENANCE_NATIVE_WAKE_GRACE_SECONDS,
            require_media=False,
        ):
            gdxp_server.begin_ota_command(
                cmd_server.status().connection_generation
            )
            if not await cmd_server.ota_push(content):
                gdxp_server.mark_ota_failed("Device command write failed")
                raise HomeAssistantError("OTA command was not sent to the device")
            gdxp_server.mark_ota_command_sent(hosted=hosted)
        else:
            gdxp_server.mark_ota_failed("Device command connection unavailable")
            raise HomeAssistantError(
                "Device did not open its command connection; OTA was not sent"
            )
        await refresh_all()

    async def handle_restore_local_wow(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        await data[DATA_API].restore_local_wow_target()
        await refresh_all()

    async def handle_talk_test_tone(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        enabled = call.data["enabled"]
        if enabled:
            handled = await _native_arm_session(
                data,
                60,
                wake_wait_seconds=FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
                require_media=True,
            )
        else:
            data[DATA_STATUS_PROVIDER].clear_media_active()
            handled = await _native_stop_session(data)
        if not handled:
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].set_talk_test_tone(enabled)
            if enabled:
                data[DATA_STATUS_PROVIDER].mark_media_active(60)
        await refresh_all()

    async def handle_start_talk(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        session_seconds = call.data["timeout_seconds"] + 35
        # A card's own Answer press (manual or the notification's auto-
        # answer) is exactly the case most likely to race a cold wake --
        # the device may have already gone back to standby by the time the
        # user actually taps through. Worth more patience than the shared
        # 10s default, since there's no HA-imposed ceiling forcing a tight
        # bound here the way camera.snapshot's 10s service timeout does.
        #
        # No PC fallback on failure, deliberately: confirmed live twice
        # (2026-08-06) that a failed native wake fell through to the
        # permanently-dead PC endpoint and hung ~30s
        # (ConnectionTimeoutError to 192.168.1.101:8093/talk/start) before
        # erroring anyway -- pure wasted time for zero chance of success.
        # Fail fast instead so the card's own error handling (and the user)
        # finds out quickly and can just try Answer again.
        if not await _native_arm_session(
            data,
            session_seconds,
            wake_wait_seconds=25,
            require_media=True,
        ):
            raise HomeAssistantError(
                "Device did not wake in time; no PC fallback (permanently "
                "stopped) -- try Answer again"
            )
        await refresh_all(recycle_stream=True)

    async def handle_stop_talk(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        data[DATA_STATUS_PROVIDER].clear_media_active()
        # No PC fallback here, deliberately: if there was nothing native to
        # release (arm never succeeded, or already stopped), that's already
        # the desired end state, not a failure -- reaching for the dead PC
        # endpoint on every such no-op hangup only guarantees a ~30s hang
        # for zero chance of success.
        await _native_stop_session(data)
        await refresh_all()

    async def handle_set_motion(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        enabled = call.data["enabled"]
        properties = [{"category": "motion_enable", "value": 1 if enabled else 0}]
        sent = False
        if await _ensure_command_connection(data):
            sent = await data[DATA_CMD_SERVER].push_properties(properties)
        if not sent:
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].set_motion_enabled(enabled)
        await refresh_all()

    async def _push_pir_limit(
        data, check_second: int, check_count: int, sleep_second: int
    ) -> None:
        properties = [
            {"category": "pir_limit_check_second", "value": check_second},
            {"category": "pir_limit_check_count", "value": check_count},
            {"category": "pir_limit_sleep_second", "value": sleep_second},
        ]
        sent = False
        if await _ensure_command_connection(data):
            sent = await data[DATA_CMD_SERVER].push_properties(properties)
        if not sent:
            LOGGER.debug("No HA-owned command connection; using control API fallback")
            await data[DATA_API].set_pir_limit(check_second, check_count, sleep_second)

    async def handle_set_pir_limit(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        await _push_pir_limit(
            data,
            call.data["check_second"],
            call.data["check_count"],
            call.data["sleep_second"],
        )
        await refresh_all()

    async def handle_restore_pir_limit_defaults(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        await _push_pir_limit(data, 120, 10, 120)
        await refresh_all()

    async def handle_push_properties(call) -> None:
        data = _first_entry_data(hass)
        if data is None:
            return
        properties = [{"category": call.data["category"], "value": call.data["value"]}]
        sent = False
        # Diagnostic-only, no snapshot-style HA-imposed ceiling to race against
        # -- worth waiting well past a typical cold wake rather than making
        # the caller manually pre-wake and retry within a tight window.
        if await _ensure_command_connection(data, wake_wait_seconds=25):
            sent = await data[DATA_CMD_SERVER].push_properties(properties)
        if not sent:
            raise HomeAssistantError(
                "No native command connection; property push not sent "
                "(diagnostic-only service, no PC fallback)"
            )
        await refresh_all()

    async def handle_arm_pairing(call) -> dict:
        user = (
            await hass.auth.async_get_user(call.context.user_id)
            if call.context.user_id
            else None
        )
        if user is None or not user.is_admin:
            raise HomeAssistantError("Administrator approval is required to arm pairing")
        data = _first_entry_data(hass)
        if data is None:
            raise HomeAssistantError("Local Doorbell is not loaded")
        token = data[DATA_GDXP_SERVER].arm_pairing(
            ttl_seconds=call.data["ttl_seconds"]
        )
        await refresh_all()
        return {
            "token": token,
            "registration_origin": data[DATA_REGISTRATION_ORIGIN],
            "expires_in": call.data["ttl_seconds"],
        }

    async def handle_disarm_pairing(call) -> None:
        user = (
            await hass.auth.async_get_user(call.context.user_id)
            if call.context.user_id
            else None
        )
        if user is None or not user.is_admin:
            raise HomeAssistantError(
                "Administrator approval is required to disarm pairing"
            )
        data = _first_entry_data(hass)
        if data is None:
            return
        data[DATA_GDXP_SERVER].disarm_pairing()
        await refresh_all()

    hass.services.async_register(
        DOMAIN,
        SERVICE_START_STREAM,
        handle_start_stream,
        schema=START_STREAM_SCHEMA,
    )
    hass.services.async_register(DOMAIN, SERVICE_STOP_STREAM, handle_stop_stream)
    hass.services.async_register(DOMAIN, SERVICE_WAKE, handle_wake)
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_WOW_TARGET,
        handle_set_wow_target,
        schema=SET_WOW_TARGET_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SERVER_ENDPOINT,
        handle_set_server_endpoint,
        schema=SET_SERVER_ENDPOINT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESTORE_LOCAL_WOW, handle_restore_local_wow
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TALK_TEST_TONE,
        handle_talk_test_tone,
        schema=TALK_TEST_TONE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_TALK,
        handle_start_talk,
        schema=START_TALK_SCHEMA,
    )
    hass.services.async_register(DOMAIN, SERVICE_STOP_TALK, handle_stop_talk)
    hass.services.async_register(
        DOMAIN, SERVICE_RECYCLE_STREAM, handle_recycle_stream
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MOTION,
        handle_set_motion,
        schema=SET_MOTION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PIR_LIMIT,
        handle_set_pir_limit,
        schema=SET_PIR_LIMIT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESTORE_PIR_LIMIT_DEFAULTS,
        handle_restore_pir_limit_defaults,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PUSH_PROPERTIES,
        handle_push_properties,
        schema=PUSH_PROPERTIES_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_NATIVE_SESSION,
        handle_start_native_session,
        schema=START_NATIVE_SESSION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_STOP_NATIVE_SESSION, handle_stop_native_session
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_MAINTENANCE_SSH,
        handle_start_maintenance_ssh,
        schema=START_MAINTENANCE_SSH_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_MAINTENANCE_SSH,
        handle_stop_maintenance_ssh,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ENABLE_RELAY,
        handle_enable_relay,
        schema=ENABLE_RELAY_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PUSH_OTA,
        handle_push_ota,
        schema=PUSH_OTA_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ARM_PAIRING,
        handle_arm_pairing,
        schema=ARM_PAIRING_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISARM_PAIRING,
        handle_disarm_pairing,
    )
