"""Diagnostics support for the TiVo integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from . import TivoConfigEntry
from .const import CONF_TSN

TO_REDACT = {CONF_HOST, CONF_TSN, "serial_number", "unique_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TivoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a TiVo config entry."""
    runtime = entry.runtime_data
    payload: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "unique_id": entry.unique_id,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "state": asdict(runtime.coordinator.data),
        "recent_traffic": runtime.client.recent_traffic,
    }
    return async_redact_data(payload, TO_REDACT)
