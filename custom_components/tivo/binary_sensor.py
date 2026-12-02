"""Binary sensor entity platform for TiVo DVRs (tuner recording state)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .coordinator import TivoCoordinator
from .entity import TivoEntity, device_identifier

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo recording binary sensor."""
    async_add_entities([TivoRecordingBinarySensor(entry.runtime_data.coordinator, entry)])


class TivoRecordingBinarySensor(TivoEntity, BinarySensorEntity):
    """True when CH_STATUS reports RECORDING on the active tuner."""

    _attr_translation_key = "recording"
    _attr_icon = "mdi:record-rec"

    def __init__(self, coordinator: TivoCoordinator, entry: TivoConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_recording"

    @property
    def is_on(self) -> bool | None:
        """Return recording state, or None until the first CH_STATUS arrives."""
        if self.coordinator.data.reason is None:
            return None
        return self.coordinator.data.recording
