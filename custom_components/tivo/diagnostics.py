"""Diagnostics support for the TiVo integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import TivoConfigEntry
from .const import CONF_MAK, CONF_MODEL, CONF_SW_VERSION, CONF_TSN
from .mind_client import probe_mind_port

TO_REDACT = {
    CONF_HOST,
    CONF_MAK,
    CONF_TSN,
    "body_id",
    "mediaAccessKey",
    "serial_number",
    "unique_id",
}


async def _async_capabilities(
    hass: HomeAssistant, entry: TivoConfigEntry
) -> dict[str, Any]:
    """Summarize which local interfaces this box offers, for device-support reports.

    With a MAK the Mind client already knows; without one, probe port 1502 with a
    bare WebSocket handshake (no MAK is sent) so reports from boxes set up without
    a MAK still say whether it's there.
    """
    runtime = entry.runtime_data
    mind = runtime.mind_client
    caps: dict[str, Any] = {
        "model": entry.data.get(CONF_MODEL),
        "sw_version": entry.data.get(CONF_SW_VERSION),
        "remote_port_connected": runtime.coordinator.data.connected,
        "mak_configured": mind is not None,
    }
    if mind is None:
        caps["mind_port"] = await probe_mind_port(
            async_get_clientsession(hass), entry.data[CONF_HOST]
        )
        return caps
    state = mind.state
    if state.connected:
        caps["mind_port"] = "connected"
    else:
        caps["mind_port"] = state.last_error or "not_connected"
    caps["mind_sw_version"] = state.software_version
    caps["mind_schema"] = state.schema_version
    caps["max_mind_version"] = state.max_mind_version
    return caps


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
        "capabilities": await _async_capabilities(hass, entry),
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
