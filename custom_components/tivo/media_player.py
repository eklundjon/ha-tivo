"""Media player entity platform for TiVo DVRs."""

from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .client import TivoCommandError, TivoConnectionError
from .const import DOMAIN
from .coordinator import TivoCoordinator
from .entity import TivoEntity, device_identifier
from .favorites import Favorite, parse_favorites

PARALLEL_UPDATES = 1

_TELEPORT_SOURCES: dict[str, str] = {
    "Live TV": "LIVETV",
    "TiVo": "TIVO",
    "Guide": "GUIDE",
    "My Shows": "NOWPLAYING",
}

_VALIDATION_ERROR_CODES = frozenset(
    {
        "INVALID_COMMAND",
        "INVALID_KEY",
        "INVALID_TELEPORT",
        "MISSING_TELEPORT_NAME",
        "MISSING_CHANNEL",
        "MALFORMED_CHANNEL",
        "INVALID_CHANNEL",
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo media player entity from a config entry."""
    favorites = parse_favorites(entry.options)
    async_add_entities([TivoMediaPlayerEntity(entry.runtime_data.coordinator, entry, favorites)])


class TivoMediaPlayerEntity(TivoEntity, MediaPlayerEntity):
    """TiVo DVR media player with transport, TELEPORT sources, and favorite logos.

    Intentionally exposes no volume or power features: TiVo DVRs pass volume to
    the TV/AVR over IR and have no discrete network power state.
    """

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_entity_registry_enabled_default = False
    _attr_media_image_remotely_accessible = True
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.PLAY_MEDIA
    )

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        favorites: list[Favorite],
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_media_player"
        self._attr_source_list = list(_TELEPORT_SOURCES)
        self._favorites_by_channel = {fav.channel: fav for fav in favorites}
        self._favorites_by_name = {fav.name.casefold(): fav for fav in favorites}

    def _current_favorite(self) -> Favorite | None:
        channel = self.coordinator.data.channel
        if channel is None:
            return None
        return self._favorites_by_channel.get(channel)

    @property
    def state(self) -> MediaPlayerState:
        """Return PLAYING when CH_STATUS reports a channel, else IDLE."""
        if self.coordinator.data.channel is not None:
            return MediaPlayerState.PLAYING
        return MediaPlayerState.IDLE

    @property
    def media_content_type(self) -> MediaType | None:
        """Return CHANNEL when tuned to a known channel."""
        return MediaType.CHANNEL if self.coordinator.data.channel is not None else None

    @property
    def media_channel(self) -> str | None:
        """Return the canonical tuned channel number (e.g. '7.1')."""
        return self.coordinator.data.channel

    @property
    def media_title(self) -> str | None:
        """Return the favorite name (with channel) or 'Channel <number>'."""
        channel = self.coordinator.data.channel
        if channel is None:
            return None
        fav = self._current_favorite()
        if fav is not None:
            return f"{fav.name} ({channel})"
        return f"Channel {channel}"

    @property
    def media_image_url(self) -> str | None:
        """Return the matching favorite's logo URL or /local/ path, if configured."""
        fav = self._current_favorite()
        return fav.logo or None if fav is not None else None

    @property
    def source(self) -> str | None:
        """Return 'Live TV' when a channel status is active, else None."""
        return "Live TV" if self.coordinator.data.channel is not None else None

    async def _run_ircode(self, code: str) -> None:
        try:
            await self.coordinator.client.send_ircode(code)
        except (TivoCommandError, TivoConnectionError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"command": f"IRCODE {code}", "error": str(err)},
            ) from err

    async def async_media_play(self) -> None:
        """Send IRCODE PLAY."""
        await self._run_ircode("PLAY")

    async def async_media_pause(self) -> None:
        """Send IRCODE PAUSE."""
        await self._run_ircode("PAUSE")

    async def async_media_next_track(self) -> None:
        """Channel up via IRCODE CHANNELUP."""
        await self._run_ircode("CHANNELUP")

    async def async_media_previous_track(self) -> None:
        """Channel down via IRCODE CHANNELDOWN."""
        await self._run_ircode("CHANNELDOWN")

    async def async_select_source(self, source: str) -> None:
        """Teleport to a TiVo UI screen."""
        screen = _TELEPORT_SOURCES.get(source)
        if screen is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_source",
                translation_placeholders={"source": source},
            )
        try:
            await self.coordinator.client.teleport(screen)
        except (TivoCommandError, TivoConnectionError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": f"TELEPORT {screen}",
                    "error": str(err),
                },
            ) from err

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Tune a channel (by number like '7.1' or configured favorite name)."""
        if str(media_type).casefold() != MediaType.CHANNEL:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_media_type",
                translation_placeholders={"media_type": str(media_type)},
            )

        fav = self._favorites_by_name.get(media_id.strip().casefold())
        target = fav.channel if fav is not None else media_id
        try:
            await self.coordinator.client.tune_channel(target)
        except TivoCommandError as err:
            if err.code in _VALIDATION_ERROR_CODES:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_command",
                    translation_placeholders={
                        "command": f"SETCH {target}",
                        "detail": err.detail,
                    },
                ) from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tune_failed",
                translation_placeholders={"channel": target, "error": err.detail},
            ) from err
        except TivoConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tune_failed",
                translation_placeholders={"channel": target, "error": str(err)},
            ) from err
