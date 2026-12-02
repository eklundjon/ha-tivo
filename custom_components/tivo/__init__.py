"""The TiVo integration."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


@dataclass
class TivoRuntimeData:
    """Runtime data attached to a TiVo config entry."""


type TivoConfigEntry = ConfigEntry[TivoRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Set up TiVo from a config entry."""
    entry.runtime_data = TivoRuntimeData()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Unload a TiVo config entry."""
    return True
