"""Shared entity base class and DeviceInfo helper for TiVo entities."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL, CONF_SW_VERSION, CONF_TSN, DOMAIN
from .coordinator import TivoCoordinator, TivoMindCoordinator


def device_identifier(entry: ConfigEntry) -> str:
    """Return the stable device identifier for a TiVo config entry."""
    return entry.unique_id or entry.entry_id


def build_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Build DeviceInfo shared by all entities belonging to a TiVo config entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, device_identifier(entry))},
        manufacturer="TiVo",
        name=entry.title,
        model=entry.data.get(CONF_MODEL),
        sw_version=entry.data.get(CONF_SW_VERSION),
        serial_number=entry.data.get(CONF_TSN),
    )


class TivoEntity(CoordinatorEntity[TivoCoordinator]):
    """Base entity attached to a TiVo device and driven by push coordinator updates."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TivoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_device_info = build_device_info(entry)

    @property
    def available(self) -> bool:
        """Return True while the persistent port-31339 session is connected."""
        return self.coordinator.data.connected


class TivoMindEntity(CoordinatorEntity[TivoMindCoordinator]):
    """Base entity driven by the optional port-1502 Mind WebSocket coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TivoMindCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_device_info = build_device_info(entry)

    @property
    def available(self) -> bool:
        """Return True while the Mind WebSocket session is connected."""
        return self.coordinator.data.connected
