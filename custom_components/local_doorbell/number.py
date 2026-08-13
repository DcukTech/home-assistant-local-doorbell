from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DATA_CMD_SERVER,
    DATA_COORDINATOR,
    DATA_WOW_SERVER,
    DOMAIN,
    FALLBACK_NATIVE_WAKE_GRACE_SECONDS,
)


@dataclass(frozen=True)
class NumberDescription:
    key: str
    name: str
    category: str
    minimum: float
    maximum: float
    step: float
    icon: str


NUMBERS = (
    NumberDescription(
        "ai_motion_sensitivity",
        "AI Motion Sensitivity",
        "nn_sens",
        0,
        10,
        1,
        "mdi:motion-sensor",
    ),
    NumberDescription(
        "speaker_volume",
        "Speaker Volume",
        "ring_volume",
        0,
        100,
        1,
        "mdi:volume-high",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        LocalDoorbellNumber(
            entry.entry_id,
            data[DATA_COORDINATOR],
            data[DATA_CMD_SERVER],
            data[DATA_WOW_SERVER],
            description,
        )
        for description in NUMBERS
    )


class LocalDoorbellNumber(CoordinatorEntity, RestoreNumber):
    """A setting written directly over the HA-owned device command channel."""

    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry_id, coordinator, cmd_server, wow_server, description):
        super().__init__(coordinator)
        self._cmd_server = cmd_server
        self._wow_server = wow_server
        self._description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_name = f"Local Doorbell {description.name}"
        self._attr_icon = description.icon
        self._attr_native_min_value = description.minimum
        self._attr_native_max_value = description.maximum
        self._attr_native_step = description.step
        self._attr_native_value = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        restored = await self.async_get_last_number_data()
        if restored is not None and restored.native_value is not None:
            self._attr_native_value = restored.native_value

    async def async_set_native_value(self, value: float) -> None:
        value = round(value)
        if not await self._cmd_server.wait_for_connection(0):
            if not await self._wow_server.wake():
                raise HomeAssistantError("Doorbell has no HA-owned WOW connection")
            if not await self._cmd_server.wait_for_connection(
                FALLBACK_NATIVE_WAKE_GRACE_SECONDS
            ):
                raise HomeAssistantError(
                    "Doorbell command channel did not connect after wake"
                )

        properties = [{"category": self._description.category, "value": value}]
        if not await self._cmd_server.push_properties(properties):
            raise HomeAssistantError("Doorbell did not accept the property update")

        self._attr_native_value = value
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
