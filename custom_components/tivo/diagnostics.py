"""Diagnostics support for the TiVo integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from . import TivoConfigEntry
from .const import CONF_MAK, CONF_TSN

TO_REDACT = {
    CONF_HOST,
    CONF_MAK,
    CONF_TSN,
    "body_id",
    "mediaAccessKey",
    "serial_number",
    "unique_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TivoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a TiVo config entry."""
    runtime = entry.runtime_data
    mind_state = (
        asdict(runtime.mind_coordinator.data)
        if runtime.mind_coordinator is not None
        else None
    )
    payload: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "unique_id": entry.unique_id,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "state": asdict(runtime.coordinator.data),
        "mind_state": mind_state,
        "recent_traffic": runtime.client.recent_traffic,
    }
    return async_redact_data(payload, TO_REDACT)
