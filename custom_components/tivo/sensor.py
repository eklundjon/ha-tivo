"""Sensor entity platform for TiVo DVRs (current tuned channel)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .coordinator import TivoCoordinator
from .entity import TivoEntity, device_identifier
from .favorites import Favorite, parse_favorites

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo current-channel sensor."""
    favorites_by_channel = {
        fav.channel: fav for fav in parse_favorites(entry.options)
    }
    async_add_entities(
        [TivoChannelSensor(entry.runtime_data.coordinator, entry, favorites_by_channel)]
    )


class TivoChannelSensor(TivoEntity, SensorEntity):
    """Current tuned channel reported by CH_STATUS."""

    _attr_translation_key = "channel"

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        favorites_by_channel: dict[str, Favorite],
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_channel"
        self._favorites_by_channel = favorites_by_channel

    def _current_favorite(self) -> Favorite | None:
        channel = self.coordinator.data.channel
        if channel is None:
            return None
        return self._favorites_by_channel.get(channel)

    @property
    def native_value(self) -> str | None:
        """Return the canonical current channel (e.g. '7.1' or '613'), or None."""
        return self.coordinator.data.channel

    @property
    def entity_picture(self) -> str | None:
        """Return the matching favorite's logo when one is configured."""
        fav = self._current_favorite()
        return fav.logo or None if fav is not None else None

    @property
    def icon(self) -> str | None:
        """Use a television icon when no favorite logo is active."""
        return None if self.entity_picture else "mdi:television-box"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose CH_STATUS reason and matching favorite name when known."""
        attrs: dict[str, Any] = {}
        if self.coordinator.data.reason is not None:
            attrs["reason"] = self.coordinator.data.reason
        if (fav := self._current_favorite()) is not None:
            attrs["channel_name"] = fav.name
        return attrs
