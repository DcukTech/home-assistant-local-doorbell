from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from homeassistant import config_entries
from homeassistant.components import network
import voluptuous as vol

from .cmd import build_registration_origin
from .const import (
    CONF_GDXP_PORT,
    CONF_DEVICE_HOST,
    CONF_DEVICE_MAC,
    CONF_REGISTRATION_HOST,
    DEFAULT_GDXP_PORT,
    DOMAIN,
)
from .networking import is_supported_doorbell_mac, normalize_mac, select_registration_host


class LocalDoorbellConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._discovered_device: dict[str, str] = {}

    async def _async_default_registration_host(self) -> str:
        adapters = await network.async_get_adapters(self.hass)
        return select_registration_host(
            getattr(self.hass.config, "internal_url", None), adapters
        )

    async def _async_entry_data(
        self, registration_host: str, registration_port: int
    ) -> dict[str, Any]:
        origin = build_registration_origin(registration_host, registration_port)
        data: dict[str, Any] = {
            CONF_REGISTRATION_HOST: urlsplit(origin).hostname,
            CONF_GDXP_PORT: registration_port,
        }
        data.update(self._discovered_device)
        return data

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                entry_data = await self._async_entry_data(
                    user_input[CONF_REGISTRATION_HOST],
                    user_input[CONF_GDXP_PORT],
                )
            except (TypeError, ValueError):
                errors["base"] = "invalid_registration_host"
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Local Doorbell",
                    data=entry_data,
                )

        default_host = await self._async_default_registration_host()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_REGISTRATION_HOST, default=default_host
                ): str,
                vol.Optional(
                    CONF_GDXP_PORT, default=DEFAULT_GDXP_PORT
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: Any
    ) -> config_entries.ConfigFlowResult:
        """Offer setup and retain the latest DHCP identity for this device."""
        if not is_supported_doorbell_mac(discovery_info.macaddress):
            return self.async_abort(reason="not_supported")

        device_mac = normalize_mac(discovery_info.macaddress)
        self._discovered_device = {
            CONF_DEVICE_HOST: discovery_info.ip,
            CONF_DEVICE_MAC: device_mac,
        }
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(updates=self._discovered_device)
        self.context["title_placeholders"] = {"name": "Local Doorbell"}
        return await self.async_step_dhcp_confirm()

    async def async_step_dhcp_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm discovery before creating the singleton HA listener entry."""
        if user_input is not None:
            registration_host = await self._async_default_registration_host()
            if not registration_host:
                return await self.async_step_user()
            entry_data = await self._async_entry_data(
                registration_host, DEFAULT_GDXP_PORT
            )
            return self.async_create_entry(title="Local Doorbell", data=entry_data)
        return self.async_show_form(
            step_id="dhcp_confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "device_ip": self._discovered_device.get(CONF_DEVICE_HOST, "unknown")
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the HA LAN origin used by pairing and recovery QR codes."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                updates = await self._async_entry_data(
                    user_input[CONF_REGISTRATION_HOST],
                    user_input[CONF_GDXP_PORT],
                )
            except (TypeError, ValueError):
                errors["base"] = "invalid_registration_host"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=updates,
                )

        default_host = entry.data.get(CONF_REGISTRATION_HOST)
        if not default_host:
            default_host = await self._async_default_registration_host()
        schema = vol.Schema(
            {
                vol.Required(CONF_REGISTRATION_HOST, default=default_host): str,
                vol.Optional(
                    CONF_GDXP_PORT,
                    default=entry.data.get(CONF_GDXP_PORT, DEFAULT_GDXP_PORT),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
        )
