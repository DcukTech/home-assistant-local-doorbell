"""In-memory QR provisioning helpers for the stock doorbell format."""
from __future__ import annotations

import base64
from decimal import Decimal, InvalidOperation
import io
import re
from urllib.parse import urlsplit

PAIRING_TOKEN_PATTERN = re.compile(r"^[a-z0-9]{8}$")
LANGUAGE_PATTERN = re.compile(r"^[A-Za-z]{2,8}(?:-[A-Za-z]{2,8})?$")


def _wire_field(name: str, value: str, *, minimum: int, maximum: int) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError(f"{name} must not contain a line break")
    size = len(value.encode("utf-8"))
    if not minimum <= size <= maximum:
        raise ValueError(f"{name} must be {minimum}-{maximum} UTF-8 bytes")
    return value


def validate_pairing_fields(
    ssid: str,
    password: str,
    language: str,
    time_zone: str,
) -> None:
    """Validate values before arming a one-time registration token."""
    _wire_field("SSID", ssid, minimum=1, maximum=32)
    _wire_field("Wi-Fi password", password, minimum=0, maximum=63)
    if not LANGUAGE_PATTERN.fullmatch(language):
        raise ValueError("language must be a short language code")
    try:
        offset = Decimal(time_zone)
    except InvalidOperation as exc:
        raise ValueError("time zone must be a UTC offset") from exc
    if not offset.is_finite() or not Decimal("-12") <= offset <= Decimal("14"):
        raise ValueError("time zone must be between -12 and +14")


def build_pairing_payload(
    server: str,
    ssid: str,
    password: str,
    token: str,
    language: str = "en",
    time_zone: str = "1.0",
) -> str:
    """Return the exact six-line payload parsed by the stock firmware."""
    validate_pairing_fields(ssid, password, language, time_zone)
    parsed = urlsplit(server)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("registration server must be a complete HTTPS origin")
    try:
        parsed.port
        server.encode("ascii")
    except (UnicodeEncodeError, ValueError) as exc:
        raise ValueError("registration server must be a valid ASCII origin") from exc
    server = server.rstrip("/")
    if not PAIRING_TOKEN_PATTERN.fullmatch(token):
        raise ValueError("pairing token has an invalid format")
    return f"{server}\n{ssid}\n{password}\n{token}\n{language}\n{time_zone}\n"


def pairing_qr_data_url(payload: str) -> str:
    """Render a QR as an in-memory PNG data URL."""
    import segno

    buffer = io.BytesIO()
    qr = segno.make(payload, error="L", micro=False)
    qr.save(buffer, kind="png", scale=8, border=4, dark="#000", light="#fff")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"
