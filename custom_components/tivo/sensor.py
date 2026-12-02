"""Sensor entity platform for TiVo DVRs (channel plus optional Mind DVR sensors)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .coordinator import TivoCoordinator, TivoMindCoordinator
from .entity import TivoEntity, TivoMindEntity, device_identifier
from .favorites import Favorite, parse_favorites

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up TiVo sensors from a config entry."""
    favorites_by_channel = {
        fav.channel: fav for fav in parse_favorites(entry.options)
    }
    mind_coordinator = entry.runtime_data.mind_coordinator
    entities: list[SensorEntity] = [
        TivoChannelSensor(
            entry.runtime_data.coordinator,
            entry,
            favorites_by_channel,
            mind_coordinator,
        )
    ]
    if mind_coordinator is not None:
        entities.extend(
            [
                TivoDiskUsageSensor(mind_coordinator, entry),
                TivoActiveRecordingsSensor(mind_coordinator, entry),
                TivoScheduledRecordingsSensor(mind_coordinator, entry),
            ]
        )
    async_add_entities(entities)


class TivoChannelSensor(TivoEntity, SensorEntity):
    """Current tuned channel reported by CH_STATUS, enriched by Mind WS when configured."""

    _attr_translation_key = "channel"

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        favorites_by_channel: dict[str, Favorite],
        mind_coordinator: TivoMindCoordinator | None = None,
    ) -> None:
        super().__init__(coordinator, entry)
        self._mind_coordinator = mind_coordinator
        self._attr_unique_id = f"{device_identifier(entry)}_channel"
        self._favorites_by_channel = favorites_by_channel

    async def async_added_to_hass(self) -> None:
        """Subscribe to Mind coordinator updates when available."""
        await super().async_added_to_hass()
        if self._mind_coordinator is not None:
            self.async_on_remove(
                self._mind_coordinator.async_add_listener(
                    self._handle_coordinator_update
                )
            )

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
        """Expose CH_STATUS reason, favorite name, and Mind WS program details."""
        attrs: dict[str, Any] = {}
        if self.coordinator.data.reason is not None:
            attrs["reason"] = self.coordinator.data.reason
        if (fav := self._current_favorite()) is not None:
            attrs["channel_name"] = fav.name

        if self._mind_coordinator is not None and self._mind_coordinator.data.connected:
            mind = self._mind_coordinator.data
            if mind.playback_type is not None:
                attrs["playback_type"] = mind.playback_type
            if mind.playback is not None:
                attrs["playback_speed"] = mind.playback.speed
            prog = mind.current_program
            if prog is not None:
                attrs["program_title"] = prog.title
                if prog.subtitle:
                    attrs["program_subtitle"] = prog.subtitle
                if prog.call_sign:
                    attrs["call_sign"] = prog.call_sign
        return attrs


class TivoDiskUsageSensor(TivoMindEntity, SensorEntity):
    """TiVo DVR disk usage percentage reported by bodyConfigSearch."""

    _attr_translation_key = "disk_usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:harddisk"

    def __init__(
        self, coordinator: TivoMindCoordinator, entry: TivoConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_disk_usage"

    @property
    def native_value(self) -> float | None:
        """Return rounded percentage of user disk space in use."""
        return self.coordinator.data.disk_usage_percent

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose used and total storage in GB."""
        attrs: dict[str, Any] = {}
        used_kb = self.coordinator.data.disk_used_kb
        size_kb = self.coordinator.data.disk_size_kb
        if used_kb is not None:
            attrs["used_gb"] = round(used_kb / 1_000_000, 1)
        if size_kb is not None:
            attrs["total_gb"] = round(size_kb / 1_000_000, 1)
        return attrs


class TivoActiveRecordingsSensor(TivoMindEntity, SensorEntity):
    """Count and details of recordings currently in progress across all tuners."""

    _attr_translation_key = "active_recordings"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:record-circle-outline"
    _unrecorded_attributes = frozenset({"recordings"})

    def __init__(
        self, coordinator: TivoMindCoordinator, entry: TivoConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_active_recordings"

    @property
    def native_value(self) -> int:
        """Return number of currently active recordings."""
        return len(self.coordinator.data.in_progress)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose title, channel, and end time for each active recording."""
        return {
            "recordings": [
                {
                    "title": rec.title,
                    "channel": rec.channel,
                    "call_sign": rec.call_sign,
                    "end_time": rec.end_time,
                }
                for rec in self.coordinator.data.in_progress
            ]
        }


class TivoScheduledRecordingsSensor(TivoMindEntity, SensorEntity):
    """Count and upcoming schedule of To-Do recordings."""

    _attr_translation_key = "scheduled_recordings"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-clock"
    _unrecorded_attributes = frozenset({"upcoming"})

    def __init__(
        self, coordinator: TivoMindCoordinator, entry: TivoConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_scheduled_recordings"

    @property
    def native_value(self) -> int:
        """Return number of scheduled upcoming recordings."""
        return len(self.coordinator.data.scheduled)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the next scheduled recording and upcoming list."""
        scheduled = self.coordinator.data.scheduled
        attrs: dict[str, Any] = {}
        if scheduled:
            first = scheduled[0]
            attrs["next_title"] = first.title
            if first.channel:
                attrs["next_channel"] = first.channel
            if first.start_time:
                attrs["next_start_time"] = first.start_time
        attrs["upcoming"] = [
            {
                "title": rec.title,
                "channel": rec.channel,
                "start_time": rec.start_time,
            }
            for rec in scheduled[:10]
        ]
        return attrs
