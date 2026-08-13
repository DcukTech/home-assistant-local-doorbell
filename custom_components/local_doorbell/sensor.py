from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .battery import (
    battery_charging_from_info,
    battery_percent_from_info,
    charge_flag_from_info,
)
from .const import (
    DATA_CMD_SERVER,
    DATA_COORDINATOR,
    DATA_GDXP_SERVER,
    DATA_WOW_SERVER,
    DOMAIN,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data[DATA_COORDINATOR]
    async_add_entities(
        [
            LocalDoorbellStreamSensor(entry.entry_id, coordinator),
            LocalDoorbellSidecarSensor(entry.entry_id, coordinator),
            LocalDoorbellWowSensor(
                entry.entry_id,
                coordinator,
                data[DATA_WOW_SERVER],
            ),
            LocalDoorbellCommandSensor(
                entry.entry_id,
                coordinator,
                data[DATA_CMD_SERVER],
            ),
            LocalDoorbellRegistrationSensor(
                entry.entry_id,
                coordinator,
                data[DATA_GDXP_SERVER],
            ),
            LocalDoorbellFirmwareSensor(
                entry.entry_id,
                coordinator,
                data[DATA_GDXP_SERVER],
            ),
            LocalDoorbellFirmwareUpdateSensor(
                entry.entry_id,
                coordinator,
                data[DATA_GDXP_SERVER],
            ),
            LocalDoorbellMaintenanceSshSensor(entry.entry_id, coordinator),
            LocalDoorbellBatterySensor(entry.entry_id, coordinator),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "reset_counnts", "Reset Count"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "ring_count", "Ring Count"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "pir_count", "PIR Event Count"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "pir_counnts", "PIR Bucket Counts"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "pir_raw_counnts", "PIR Raw Count"
            ),
            LocalDoorbellDeviceMetricSensor(entry.entry_id, coordinator, "rssi", "RSSI"),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "wakeup_type", "Wakeup Type"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "led_state", "LED State"
            ),
            LocalDoorbellDeviceMetricSensor(
                entry.entry_id, coordinator, "led_mode", "LED Mode"
            ),
        ]
    )


def device_info(coordinator):
    return coordinator.data.get("device", {}).get("info", {})


class LocalDoorbellStreamSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_stream_viewer"
        self._attr_name = "Local Doorbell Stream Viewer"

    @property
    def native_value(self):
        viewer = self.coordinator.data.get("stream", {}).get("viewer", {})
        return "running" if viewer.get("running") else "idle"

    @property
    def extra_state_attributes(self):
        return self.coordinator.data.get("stream", {}).get("viewer", {})


class LocalDoorbellSidecarSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_sidecar_media"
        self._attr_name = "Local Doorbell Sidecar Media"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        sidecar = self.coordinator.data.get("stream", {}).get("sidecar", {})
        listeners = sidecar.get("listeners", {})
        return "ready" if listeners and all(listeners.values()) else "not_ready"

    @property
    def extra_state_attributes(self):
        return self.coordinator.data.get("stream", {}).get("sidecar", {})


class LocalDoorbellWowSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator, wow_server):
        super().__init__(coordinator)
        self._wow_server = wow_server
        self._attr_unique_id = f"{entry_id}_wow_server"
        self._attr_name = "Local Doorbell WOW Server"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        status = self._wow_server.status()
        if not status.listening:
            return "not_listening"
        return "connected" if status.connections else "listening"

    @property
    def extra_state_attributes(self):
        status = self._wow_server.status()
        return {
            "port": status.port,
            "connections": status.connections,
            "peers": status.peers,
            "reports": status.reports,
            "wakes": status.wakes,
            "wake_requests": status.wake_requests,
            "wake_pending": status.wake_pending,
            "wake_expired": status.wake_expired,
            "verified_pir_generation": status.verified_pir_generation,
            "last_verified_pir_at": status.last_verified_pir_at,
            "last_verified_pir_source": status.last_verified_pir_source,
        }


class LocalDoorbellCommandSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator, cmd_server):
        super().__init__(coordinator)
        self._cmd_server = cmd_server
        self._attr_unique_id = f"{entry_id}_command_server"
        self._attr_name = "Local Doorbell Command Server"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        status = self._cmd_server.status()
        if not status.listening:
            return "not_listening"
        return "connected" if status.connections else "listening"

    @property
    def extra_state_attributes(self):
        status = self._cmd_server.status()
        return {
            "port": status.port,
            "connections": status.connections,
            "peers": status.peers,
            "last_peer": status.last_peer,
            "last_device_status_at": status.last_device_status_at,
            "connection_generation": status.connection_generation,
        }


class LocalDoorbellRegistrationSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator, gdxp_server):
        super().__init__(coordinator)
        self._gdxp_server = gdxp_server
        self._attr_unique_id = f"{entry_id}_registration_server"
        self._attr_name = "Local Doorbell Registration Server"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return "listening" if self._gdxp_server.status().listening else "not_listening"

    @property
    def extra_state_attributes(self):
        status = self._gdxp_server.status()
        return {
            "port": status.port,
            "ota_armed": status.ota_armed,
            "ota_size": status.ota_size,
            "ota_sha256": status.ota_sha256,
            "ota_expires_in": status.ota_expires_in,
            "ota_state": status.ota_state,
            "ota_progress": status.ota_progress,
            "ota_updated_at": status.ota_updated_at,
            "ota_served_at": status.ota_served_at,
            "ota_last_error": status.ota_last_error,
            "pairing_armed": status.pairing_armed,
            "pairing_expires_in": status.pairing_expires_in,
            "pairing_claimed_udid": status.pairing_claimed_udid,
            "pairing_claimed_chipdid": status.pairing_claimed_chipdid,
            "request_count": status.request_count,
            "request_counts": dict(status.request_counts),
            "last_request_endpoint": status.last_request_endpoint,
            "last_request_at": status.last_request_at,
            "battery_update_requests": status.battery_update_requests,
            "last_battery_update_at": status.last_battery_update_at,
            "last_battery_percent": status.last_battery_percent,
            "last_battery_flag": status.last_battery_flag,
            "pir_event_generation": status.pir_event_generation,
            "last_pir_event_at": status.last_pir_event_at,
            "last_pir_event_has_image": status.last_pir_event_has_image,
            "pir_image_received_at": status.pir_image_received_at,
            "pir_image_size": status.pir_image_size,
            "pir_image_sha256": status.pir_image_sha256,
        }


class LocalDoorbellFirmwareSensor(CoordinatorEntity, SensorEntity):
    """Expose versions reported by the doorbell during signed registration."""

    def __init__(self, entry_id: str, coordinator, gdxp_server):
        super().__init__(coordinator)
        self._gdxp_server = gdxp_server
        self._attr_unique_id = f"{entry_id}_firmware"
        self._attr_name = "Local Doorbell Firmware"
        self._attr_icon = "mdi:chip"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self._gdxp_server.status().pairing_claimed_soc_version

    @property
    def extra_state_attributes(self):
        status = self._gdxp_server.status()
        media = self.coordinator.data.get("stream", {}).get("sidecar", {}).get(
            "native_status", {}
        )
        return {
            "soc_version": status.pairing_claimed_soc_version,
            "mcu_version": status.pairing_claimed_mcu_version,
            "hardware_category": status.pairing_claimed_hardware_category,
            "media_service_version": media.get("version"),
        }


class LocalDoorbellFirmwareUpdateSensor(CoordinatorEntity, SensorEntity):
    """Expose only update phases supported by direct device evidence."""

    def __init__(self, entry_id: str, coordinator, gdxp_server):
        super().__init__(coordinator)
        self._gdxp_server = gdxp_server
        self._attr_unique_id = f"{entry_id}_firmware_update_status"
        self._attr_name = "Local Doorbell Firmware Update Status"
        self._attr_icon = "mdi:update"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self._gdxp_server.status().ota_state

    @property
    def extra_state_attributes(self):
        status = self._gdxp_server.status()
        return {
            "progress": status.ota_progress,
            "updated_at": status.ota_updated_at,
            "package_served_at": status.ota_served_at,
            "last_error": status.ota_last_error,
            "download_url_expires_in": status.ota_expires_in,
        }


class LocalDoorbellMaintenanceSshSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_maintenance_ssh"
        self._attr_name = "Local Doorbell Maintenance SSH"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self.coordinator.data.get("native", {}).get(
            "maintenance_ssh", {}
        ).get("state", "closed")

    @property
    def extra_state_attributes(self):
        return self.coordinator.data.get("native", {}).get(
            "maintenance_ssh", {}
        )


class LocalDoorbellBatterySensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_battery_level"
        self._attr_name = "Local Doorbell Battery"
        self._attr_device_class = SensorDeviceClass.BATTERY
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        return battery_percent_from_info(device_info(self.coordinator))

    @property
    def extra_state_attributes(self):
        info = device_info(self.coordinator)
        return {
            "raw_battery_level": info.get("battery_level"),
            "charging": battery_charging_from_info(info),
            "charge_flag": charge_flag_from_info(info),
            "mcu_powerup_time": info.get("mcu_powerup_time"),
            "last_status": self.coordinator.data.get("device", {}).get("received_at_local"),
        }


class LocalDoorbellDeviceMetricSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, entry_id: str, coordinator, key: str, label: str):
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_name = f"Local Doorbell {label}"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return device_info(self.coordinator).get(self._key)

    @property
    def extra_state_attributes(self):
        return {
            "last_status": self.coordinator.data.get("device", {}).get("received_at_local")
        }
