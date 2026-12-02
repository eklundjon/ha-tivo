"""Binary sensor entity platform for TiVo DVRs (tuner recording state)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .coordinator import TivoCoordinator, TivoMindCoordinator
from .entity import TivoEntity, device_identifier

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo recording binary sensor."""
    async_add_entities(
        [
            TivoRecordingBinarySensor(
                entry.runtime_data.coordinator,
                entry,
                entry.runtime_data.mind_coordinator,
            )
        ]
    )


class TivoRecordingBinarySensor(TivoEntity, BinarySensorEntity):
    """True when either CH_STATUS or Mind WS reports an active recording."""

    _attr_translation_key = "recording"
    _attr_icon = "mdi:record-rec"

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        mind_coordinator: TivoMindCoordinator | None = None,
    ) -> None:
        super().__init__(coordinator, entry)
        self._mind_coordinator = mind_coordinator
        self._attr_unique_id = f"{device_identifier(entry)}_recording"

    async def async_added_to_hass(self) -> None:
        """Subscribe to Mind coordinator pushes when configured."""
        await super().async_added_to_hass()
        if self._mind_coordinator is not None:
            self.async_on_remove(
                self._mind_coordinator.async_add_listener(
                    self._handle_coordinator_update
                )
            )

    @property
    def is_on(self) -> bool | None:
        """Return True if any tuner is recording, else False/None."""
        if self._mind_coordinator is not None and self._mind_coordinator.data.connected:
            if self._mind_coordinator.data.in_progress:
                return True
            return bool(self.coordinator.data.recording)
        if self.coordinator.data.reason is None:
            return None
        return self.coordinator.data.recording

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose active recording titles when Mind WS is connected."""
        if self._mind_coordinator is None or not self._mind_coordinator.data.connected:
            return None
        titles = [rec.title for rec in self._mind_coordinator.data.in_progress]
        return {"active_recordings": titles}
