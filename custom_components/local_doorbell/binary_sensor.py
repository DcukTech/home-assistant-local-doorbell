from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .battery import battery_charging_from_info, charge_flag_from_info
from .const import DATA_COORDINATOR, DATA_GDXP_SERVER, DOMAIN
from .events import as_int, pir_event_generation


# Motion keeps a long "recently happened" window for dashboards. A genuine
# event is promoted once per new command session whose device-reported wake
# reason is PIR; pir_count alone also rises during manual WIFI sessions.
EVENT_WINDOW = timedelta(seconds=45)

# Ring must not have a call-suppressing cooldown: two doorbell presses close
# together are two separate calls, not one. This only needs to outlast a
# couple of the coordinator's own 2s poll cycles (STATUS_UPDATE_INTERVAL in
# __init__.py) so the state trigger reliably observes the "on" edge at all;
# it does not need to outlast a human's fastest realistic re-press.
RING_EVENT_WINDOW = timedelta(seconds=5)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
    gdxp_server = hass.data[DOMAIN][entry.entry_id][DATA_GDXP_SERVER]
    async_add_entities(
        [
            LocalDoorbellCounterEventSensor(
                entry.entry_id,
                coordinator,
                "ring_count",
                "Ring",
                None,
                event_window=RING_EVENT_WINDOW,
            ),
            LocalDoorbellCounterEventSensor(
                entry.entry_id,
                coordinator,
                "pir_count",
                "Motion",
                BinarySensorDeviceClass.MOTION,
                required_wakeup_type="PIR",
                registration_server=gdxp_server,
            ),
            LocalDoorbellWowActivitySensor(entry.entry_id, coordinator),
            LocalDoorbellChargingSensor(entry.entry_id, coordinator),
            LocalDoorbellConnectivitySensor(entry.entry_id, coordinator),
        ]
    )


def device_info(coordinator):
    return coordinator.data.get("device", {}).get("info", {})


class LocalDoorbellCounterEventSensor(CoordinatorEntity, BinarySensorEntity):
    def __init__(
        self,
        entry_id: str,
        coordinator,
        key: str,
        label: str,
        device_class,
        *,
        event_window: timedelta = EVENT_WINDOW,
        required_wakeup_type: str | None = None,
        registration_server=None,
    ):
        super().__init__(coordinator)
        self._key = key
        self._previous_count: int | None = None
        self._last_event_at: datetime | None = None
        self._last_event_generation: int | None = None
        self._event_window = event_window
        self._required_wakeup_type = required_wakeup_type
        self._registration_server = registration_server
        self._last_registration_generation = 0
        self._last_verified_pir_generation = 0
        self._event_source: str | None = None
        self._native_image_available = False
        self._native_image_received_at: float | None = None
        self._attr_unique_id = f"{entry_id}_{key}_event"
        self._attr_name = f"Local Doorbell Recent {label}"
        self._attr_device_class = device_class

    def _handle_coordinator_update(self) -> None:
        info = device_info(self.coordinator)
        count = as_int(info.get(self._key))
        if self._required_wakeup_type is None:
            if count is not None:
                if self._previous_count is not None and count > self._previous_count:
                    self._last_event_at = datetime.now(UTC)
                self._previous_count = count
        else:
            registration_generation = (
                self._registration_server.status().pir_event_generation
                if self._registration_server is not None
                else 0
            )
            if registration_generation > self._last_registration_generation:
                registration_status = self._registration_server.status()
                self._last_event_at = datetime.now(UTC)
                self._last_registration_generation = registration_generation
                self._event_source = "registration"
                self._native_image_available = (
                    registration_status.last_pir_event_has_image
                )
                self._native_image_received_at = (
                    registration_status.pir_image_received_at
                    if self._native_image_available
                    else None
                )
            else:
                wow = self.coordinator.data.get("native", {}).get("wow", {})
                verified_generation = as_int(
                    wow.get("verified_pir_generation")
                )
                if (
                    verified_generation is not None
                    and verified_generation > self._last_verified_pir_generation
                ):
                    self._last_event_at = datetime.now(UTC)
                    self._last_verified_pir_generation = verified_generation
                    self._event_source = (
                        wow.get("last_verified_pir_source")
                        or "verified_wow_probe"
                    )
                    self._native_image_available = False
                    self._native_image_received_at = None
                else:
                    command = self.coordinator.data.get("native", {}).get(
                        "command", {}
                    )
                    generation = pir_event_generation(
                        info, command, self._last_event_generation
                    )
                    if generation is not None:
                        self._last_event_at = datetime.now(UTC)
                        self._last_event_generation = generation
                        self._event_source = "command_status"
                        self._native_image_available = False
                        self._native_image_received_at = None
            self._previous_count = count
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool:
        if self._last_event_at is None:
            return False
        return datetime.now(UTC) - self._last_event_at <= self._event_window

    @property
    def extra_state_attributes(self):
        return {
            "counter": device_info(self.coordinator).get(self._key),
            "last_event_at": self._last_event_at.isoformat()
            if self._last_event_at is not None
            else None,
            "event_window_seconds": int(self._event_window.total_seconds()),
            "wakeup_type": device_info(self.coordinator).get("wakeup_type"),
            "event_connection_generation": self._last_event_generation,
            "registration_event_generation": self._last_registration_generation,
            "verified_pir_generation": self._last_verified_pir_generation,
            "event_source": self._event_source,
            "native_image_available": self._native_image_available,
            "native_image_received_at": (
                datetime.fromtimestamp(self._native_image_received_at, UTC).isoformat()
                if self._native_image_received_at is not None
                else None
            ),
            "last_status": self.coordinator.data.get("device", {}).get(
                "received_at_local"
            ),
        }


class LocalDoorbellWowActivitySensor(CoordinatorEntity, BinarySensorEntity):
    """Expose generic WOW/standby activity, excluding a wake HA sent itself.

    Opcode 131081 is an identical keepalive sent when the device prepares its
    low-power WOW socket after multiple wake types, including WiFi and battery
    maintenance. It contains no wake reason and is therefore diagnostic
    activity, not evidence of PIR motion. A report close to an HA-sent WOW
    packet is additionally suppressed so Answer does not create an activity
    edge from its own control path.

    Use binary_sensor.local_doorbell_recent_motion for motion automations. It
    reflects the explicit pir_count reported by the command channel. Passive
    XR806 PIR callbacks that do not wake the main processor produce neither a
    new 131081 packet nor a snapshot-capable media session, so they cannot be
    promoted safely from this generic keepalive.
    """

    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_wow_activity_event"
        self._attr_name = "Local Doorbell WOW Activity"

    def _last_report_at(self) -> datetime | None:
        raw = self.coordinator.data.get("native", {}).get("wow", {}).get(
            "last_report_at"
        )
        if raw is None:
            return None
        return datetime.fromtimestamp(raw, UTC)

    def _last_ha_wake_at(self) -> datetime | None:
        raw = self.coordinator.data.get("native", {}).get("wow", {}).get(
            "last_wake_sent_at"
        )
        if raw is None:
            return None
        return datetime.fromtimestamp(raw, UTC)

    def _suppressed_by_ha_wake(self, last_report_at: datetime | None) -> bool:
        last_ha_wake_at = self._last_ha_wake_at()
        return (
            last_report_at is not None
            and last_ha_wake_at is not None
            and abs(last_report_at - last_ha_wake_at) <= EVENT_WINDOW
        )

    @property
    def is_on(self) -> bool:
        last_report_at = self._last_report_at()
        if last_report_at is None:
            return False
        if self._suppressed_by_ha_wake(last_report_at):
            return False
        return datetime.now(UTC) - last_report_at <= EVENT_WINDOW

    @property
    def extra_state_attributes(self):
        last_report_at = self._last_report_at()
        last_ha_wake_at = self._last_ha_wake_at()
        return {
            "last_report_at": last_report_at.isoformat()
            if last_report_at is not None
            else None,
            "last_ha_wake_at": last_ha_wake_at.isoformat()
            if last_ha_wake_at is not None
            else None,
            "suppressed_by_ha_wake": self._suppressed_by_ha_wake(last_report_at),
            "event_window_seconds": int(EVENT_WINDOW.total_seconds()),
        }


class LocalDoorbellChargingSensor(CoordinatorEntity, BinarySensorEntity):
    """Expose the charge flag embedded in the stock status string."""

    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_battery_charging"
        self._attr_name = "Local Doorbell Charging"
        self._attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    @property
    def is_on(self) -> bool | None:
        return battery_charging_from_info(device_info(self.coordinator))

    @property
    def extra_state_attributes(self):
        return {
            "charge_flag": charge_flag_from_info(device_info(self.coordinator)),
            "last_status": self.coordinator.data.get("device", {}).get(
                "received_at_local"
            ),
        }


class LocalDoorbellConnectivitySensor(CoordinatorEntity, BinarySensorEntity):
    """Report the persistent native WOW control path as device connectivity."""

    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_connectivity"
        self._attr_name = "Local Doorbell Connectivity"
        self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool:
        wow = self.coordinator.data.get("native", {}).get("wow", {})
        return bool(wow.get("connections"))

    @property
    def extra_state_attributes(self):
        wow = self.coordinator.data.get("native", {}).get("wow", {})
        return {
            "peers": wow.get("peers", []),
            "last_report_at": wow.get("last_report_at"),
        }
