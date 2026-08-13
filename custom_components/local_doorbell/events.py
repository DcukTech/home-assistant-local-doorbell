"""Classify device status updates into owner-facing events."""

from __future__ import annotations

from typing import Any


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def pir_event_generation(
    info: dict[str, Any],
    command: dict[str, Any],
    last_event_generation: int | None,
) -> int | None:
    """Return a new PIR wake generation, excluding motion during other wakes."""
    generation = as_int(command.get("last_device_status_generation"))
    wakeup_type = str(info.get("wakeup_type") or "").upper()
    if (
        generation is not None
        and generation > 0
        and generation != last_event_generation
        and wakeup_type == "PIR"
    ):
        return generation
    return None
