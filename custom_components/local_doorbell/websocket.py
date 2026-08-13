from __future__ import annotations

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .api import LocalDoorbellApiError
from .audio import decode_audio_chunk
from .const import (
    DATA_API,
    DATA_GDXP_SERVER,
    DATA_REGISTRATION_ORIGIN,
    DOMAIN,
)
from .pairing import (
    build_pairing_payload,
    pairing_qr_data_url,
    validate_pairing_fields,
)


def first_api(hass: HomeAssistant):
    for entry_data in hass.data.get(DOMAIN, {}).values():
        if isinstance(entry_data, dict) and DATA_API in entry_data:
            return entry_data[DATA_API]
    return None


def first_entry_data(hass: HomeAssistant):
    for entry_data in hass.data.get(DOMAIN, {}).values():
        if isinstance(entry_data, dict) and DATA_GDXP_SERVER in entry_data:
            return entry_data
    return None


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/talk_audio",
        vol.Required("audio"): str,
    }
)
@websocket_api.async_response
async def websocket_talk_audio(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    try:
        raw = decode_audio_chunk(msg["audio"])
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_format", str(exc))
        return

    api = first_api(hass)
    if api is None:
        connection.send_error(msg["id"], "not_loaded", "Local Doorbell is not loaded")
        return

    try:
        result = await api.send_talk_audio(raw)
    except LocalDoorbellApiError as exc:
        connection.send_error(msg["id"], "send_failed", str(exc))
        return

    connection.send_result(
        msg["id"],
        {
            "queued_frames": result.get("queued_frames"),
            "encoded_frames": result.get("encoded_frames"),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/pairing_qr",
        vol.Required("ssid"): str,
        vol.Required("password"): str,
        vol.Optional("ttl_seconds", default=900): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=900)
        ),
        vol.Optional("language", default="en"): str,
        vol.Optional("time_zone", default="1.0"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_pairing_qr(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Arm pairing and return its QR without persisting Wi-Fi credentials."""
    try:
        validate_pairing_fields(
            msg["ssid"], msg["password"], msg["language"], msg["time_zone"]
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_format", str(exc))
        return

    entry_data = first_entry_data(hass)
    if entry_data is None:
        connection.send_error(msg["id"], "not_loaded", "Local Doorbell is not loaded")
        return

    server = entry_data[DATA_GDXP_SERVER]
    token = server.arm_pairing(ttl_seconds=msg["ttl_seconds"])
    try:
        payload = build_pairing_payload(
            entry_data[DATA_REGISTRATION_ORIGIN],
            msg["ssid"],
            msg["password"],
            token,
            msg["language"],
            msg["time_zone"],
        )
        image = pairing_qr_data_url(payload)
    except Exception as exc:
        server.disarm_pairing()
        connection.send_error(msg["id"], "qr_failed", str(exc))
        return

    connection.send_result(
        msg["id"],
        {
            "image": image,
            "registration_origin": entry_data[DATA_REGISTRATION_ORIGIN],
            "expires_in": msg["ttl_seconds"],
        },
    )
