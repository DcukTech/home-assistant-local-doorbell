from __future__ import annotations

from dataclasses import dataclass
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DATA_API, DATA_CMD_SERVER, DATA_COORDINATOR, DATA_WOW_SERVER, DOMAIN


@dataclass(frozen=True)
class ButtonDescription:
    key: str
    name: str
    service: str
    service_data: dict | None = None


BUTTONS = (
    ButtonDescription("stream_start", "Start Stream", "start_stream"),
    ButtonDescription("stream_stop", "Stop Stream", "stop_stream"),
    ButtonDescription(
        "restore_local_wow",
        "Restore Local WOW",
        "restore_local_wow",
    ),
    ButtonDescription(
        "talk_test_tone_start",
        "Start Talk Test Tone",
        "talk_test_tone",
        {"enabled": True},
    ),
    ButtonDescription(
        "talk_test_tone_stop",
        "Stop Talk Test Tone",
        "talk_test_tone",
        {"enabled": False},
    ),
    ButtonDescription(
        "talk_start",
        "Start Talk",
        "start_talk",
    ),
    ButtonDescription(
        "talk_stop",
        "Stop Talk",
        "stop_talk",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    entities = [
        LocalDoorbellButton(
            entry.entry_id,
            hass,
            desc,
        )
        for desc in BUTTONS
    ]
    entities.append(
        LocalDoorbellWakeButton(
            entry.entry_id,
            data[DATA_API],
            data[DATA_COORDINATOR],
            data[DATA_WOW_SERVER],
        )
    )
    entities.append(
        LocalDoorbellMotionButton(
            entry.entry_id,
            data[DATA_API],
            data[DATA_CMD_SERVER],
            data[DATA_COORDINATOR],
            "motion_on",
            "Motion On",
            True,
        )
    )
    entities.append(
        LocalDoorbellMotionButton(
            entry.entry_id,
            data[DATA_API],
            data[DATA_CMD_SERVER],
            data[DATA_COORDINATOR],
            "motion_off",
            "Motion Off",
            False,
        )
    )
    entities.append(
        LocalDoorbellNativeSessionButton(
            entry.entry_id,
            data[DATA_CMD_SERVER],
            data[DATA_COORDINATOR],
            "native_session_start",
            "Start Native Session",
            start=True,
        )
    )
    entities.append(
        LocalDoorbellNativeSessionButton(
            entry.entry_id,
            data[DATA_CMD_SERVER],
            data[DATA_COORDINATOR],
            "native_session_stop",
            "Stop Native Session",
            start=False,
        )
    )
    async_add_entities(entities)


class LocalDoorbellButton(ButtonEntity):
    def __init__(
        self, entry_id: str, hass: HomeAssistant, description: ButtonDescription
    ):
        self._hass = hass
        self._description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_name = f"Local Doorbell {description.name}"

    async def async_press(self) -> None:
        await self._hass.services.async_call(
            DOMAIN,
            self._description.service,
            self._description.service_data or {},
            blocking=True,
        )


class LocalDoorbellWakeButton(ButtonEntity):
    def __init__(self, entry_id: str, api, coordinator, wow_server):
        self._api = api
        self._coordinator = coordinator
        self._wow_server = wow_server
        self._attr_unique_id = f"{entry_id}_wake_wifi"
        self._attr_name = "Local Doorbell Wake"

    async def async_press(self) -> None:
        if not await self._wow_server.wake():
            await self._api.wake_wifi()
        await self._coordinator.async_request_refresh()


class LocalDoorbellMotionButton(ButtonEntity):
    """Push motion_enable (opcode 131092) natively, falling back to the PC API."""

    def __init__(self, entry_id, api, cmd_server, coordinator, key, name, enabled):
        self._api = api
        self._cmd_server = cmd_server
        self._coordinator = coordinator
        self._enabled = enabled
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_name = f"Local Doorbell {name}"

    async def async_press(self) -> None:
        properties = [{"category": "motion_enable", "value": 1 if self._enabled else 0}]
        if not await self._cmd_server.push_properties(properties):
            await self._api.set_motion_enabled(self._enabled)
        await self._coordinator.async_request_refresh()


class LocalDoorbellNativeSessionButton(ButtonEntity):
    """Arm/release the native bounded maintenance hold (opcodes 131106/131101)."""

    def __init__(self, entry_id, cmd_server, coordinator, key, name, *, start: bool):
        self._cmd_server = cmd_server
        self._coordinator = coordinator
        self._start = start
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_name = f"Local Doorbell {name}"

    async def async_press(self) -> None:
        if self._start:
            await self._cmd_server.start_bounded_session(180)
        else:
            await self._cmd_server.session_stop()
        await self._coordinator.async_request_refresh()
