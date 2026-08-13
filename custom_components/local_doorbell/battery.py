"""Battery and charging telemetry parsed from the device status payload."""
from __future__ import annotations

import re


BATTERY_STATUS_PATTERN = re.compile(r"\[BAT:\s*(-?\d+)\s+(\d+)\b")


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def charge_flag_from_info(info) -> int | None:
    """Return the stock charge flag: 1 charging, 0 not charging."""
    match = BATTERY_STATUS_PATTERN.search(str(info.get("mcu_powerup_time", "")))
    if not match:
        return None
    flag = int(match.group(1))
    return flag if flag in (0, 1) else None


def battery_charging_from_info(info) -> bool | None:
    flag = charge_flag_from_info(info)
    return None if flag is None else flag == 1


def battery_percent_from_info(info) -> int | None:
    status = str(info.get("mcu_powerup_time", ""))
    match = BATTERY_STATUS_PATTERN.search(status)
    if match:
        percent = int(match.group(2))
        if 0 <= percent <= 100:
            return percent

    percent = _as_int(info.get("battery_level"))
    return percent if percent is not None and 0 <= percent <= 100 else None
