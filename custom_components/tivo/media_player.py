"""Media player entity platform for TiVo DVRs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .client import TivoCommandError, TivoConnectionError
from .const import DOMAIN
from .coordinator import TivoCoordinator, TivoMindCoordinator
from .entity import TivoEntity, device_identifier
from .favorites import Favorite, parse_favorites
from .mind_client import (
    MindChannel,
    MindProgram,
    MindState,
    TivoMindCommandError,
    TivoMindError,
)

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

_BASE_FEATURES = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY_MEDIA
)

_MIND_FEATURES = (
    _BASE_FEATURES
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.BROWSE_MEDIA
)


def _channel_sort_key(channel: str) -> tuple[int, int, str]:
    parts = channel.split(".", 1)
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return (999999, 0, channel)
    return (major, minor, channel)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo media player entity from a config entry."""
    mind_coordinator = entry.runtime_data.mind_coordinator
    if mind_coordinator is not None:
        # Auto-enable an entity that was disabled by default before a MAK was added.
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            Platform.MEDIA_PLAYER, DOMAIN, f"{device_identifier(entry)}_media_player"
        )
        if entity_id is not None:
            reg_entry = registry.async_get(entity_id)
            if (
                reg_entry is not None
                and reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            ):
                registry.async_update_entity(entity_id, disabled_by=None)

    favorites = parse_favorites(entry.options)
    async_add_entities(
        [
            TivoMediaPlayerEntity(
                entry.runtime_data.coordinator,
                entry,
                favorites,
                mind_coordinator,
            )
        ]
    )


class TivoMediaPlayerEntity(TivoEntity, MediaPlayerEntity):
    """TiVo DVR media player with transport, TELEPORT sources, and Mind WS enrichment.

    Disabled by default when only port 31339 is configured; enabled by default when
    a Media Access Key enables port-1502 Mind WebSocket enrichment (live EPG, real
    play/pause state, seeking, and My Shows / Live TV browsing). Intentionally
    exposes no volume or power features.
    """

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset({"program_description"})
    _wake_settle_timeout: float = 3.0

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        favorites: list[Favorite],
        mind_coordinator: TivoMindCoordinator | None = None,
    ) -> None:
        super().__init__(coordinator, entry)
        self._mind_coordinator = mind_coordinator
        self._attr_unique_id = f"{device_identifier(entry)}_media_player"
        self._attr_source_list = list(_TELEPORT_SOURCES)
        self._attr_supported_features = (
            _MIND_FEATURES if mind_coordinator is not None else _BASE_FEATURES
        )
        if mind_coordinator is not None:
            self._attr_entity_registry_enabled_default = True
        self._favorites_by_channel = {fav.channel: fav for fav in favorites}
        self._favorites_by_name = {fav.name.casefold(): fav for fav in favorites}

    async def async_added_to_hass(self) -> None:
        """Subscribe to Mind coordinator pushes in addition to port-31339 updates."""
        await super().async_added_to_hass()
        if self._mind_coordinator is not None:
            self.async_on_remove(
                self._mind_coordinator.async_add_listener(
                    self._handle_coordinator_update
                )
            )

    def _active_mind_state(self) -> MindState | None:
        if self._mind_coordinator is None:
            return None
        state = self._mind_coordinator.data
        return state if state.connected else None

    def _active_channel(self) -> str | None:
        mind = self._active_mind_state()
        if mind is not None:
            if mind.playback_type == "recording":
                return (
                    mind.playing_recording.channel
                    if mind.playing_recording is not None
                    else mind.playing_channel
                )
            if mind.playback_type == "liveCache":
                return mind.playing_channel or self.coordinator.data.channel
            if mind.playback_type in ("idle", "loopset"):
                return None
        return self.coordinator.data.channel

    def _current_favorite(self) -> Favorite | None:
        channel = self._active_channel()
        if channel is None:
            return None
        return self._favorites_by_channel.get(channel)

    @property
    def state(self) -> MediaPlayerState:
        """Return PLAYING, PAUSED, or IDLE using Mind WS when connected."""
        mind = self._active_mind_state()
        if mind is not None and mind.playback_type is not None:
            if mind.playback_type in ("liveCache", "recording"):
                if mind.playback is not None and mind.playback.speed == 0:
                    return MediaPlayerState.PAUSED
                return MediaPlayerState.PLAYING
            return MediaPlayerState.IDLE
        if self.coordinator.data.channel is not None:
            return MediaPlayerState.PLAYING
        return MediaPlayerState.IDLE

    @property
    def media_content_type(self) -> MediaType | None:
        """Return VIDEO during recording playback, CHANNEL on Live TV, else None."""
        mind = self._active_mind_state()
        if mind is not None and mind.playback_type is not None:
            if mind.playback_type == "recording":
                return MediaType.VIDEO
            if mind.playback_type == "liveCache":
                return MediaType.CHANNEL
            return None
        return MediaType.CHANNEL if self.coordinator.data.channel is not None else None

    @property
    def media_channel(self) -> str | None:
        """Return the canonical tuned channel number (e.g. '7.1')."""
        return self._active_channel()

    @property
    def media_title(self) -> str | None:
        """Return the current program title (Mind WS) or favorite/channel label."""
        mind = self._active_mind_state()
        if mind is not None and mind.playback_type is not None:
            if mind.playback_type not in ("liveCache", "recording"):
                return None
            prog = mind.current_program
            if prog is not None:
                if prog.subtitle:
                    return f"{prog.title} - {prog.subtitle}"
                return prog.title

        channel = self._active_channel()
        if channel is None:
            return None
        fav = self._current_favorite()
        if fav is not None:
            return f"{fav.name} ({channel})"
        return f"Channel {channel}"

    @property
    def media_series_title(self) -> str | None:
        """Return the series title when playing an episodic program with subtitle."""
        mind = self._active_mind_state()
        if mind is None:
            return None
        prog = mind.current_program
        if prog is not None and prog.subtitle:
            return prog.title
        return None

    @property
    def media_image_url(self) -> str | None:
        """Return program artwork (if available) or the matching favorite's logo."""
        mind = self._active_mind_state()
        if mind is not None:
            prog = mind.current_program
            if prog is not None and prog.image_url:
                return prog.image_url
        fav = self._current_favorite()
        return fav.logo or None if fav is not None else None

    @property
    def media_image_remotely_accessible(self) -> bool:
        """Serve /local/... logos directly while proxying external artwork through HA.

        TiVo Mind artwork URLs are often plain http:// (e.g. http://i.tivo.com/...),
        which HTTPS dashboards block as mixed content unless proxied by HA. Relative
        /local/... favorite logos are already same-origin and avoid loopback fetches.
        """
        url = self.media_image_url
        return bool(url and url.startswith("/"))

    @property
    def media_duration(self) -> int | None:
        """Return media duration in seconds when Mind WS playback cursor is active."""
        mind = self._active_mind_state()
        if (
            mind is None
            or mind.playback_type not in ("liveCache", "recording")
            or mind.playback is None
            or mind.playback.end_ms <= 0
        ):
            return None
        return mind.playback.end_ms // 1000

    @property
    def media_position(self) -> int | None:
        """Return media playback position in seconds."""
        mind = self._active_mind_state()
        if (
            mind is None
            or mind.playback_type not in ("liveCache", "recording")
            or mind.playback is None
            or mind.playback.end_ms <= 0
        ):
            return None
        return mind.playback.position_ms // 1000

    @property
    def media_position_updated_at(self) -> datetime | None:
        """Return UTC timestamp of the last playback position sample."""
        mind = self._active_mind_state()
        if (
            mind is None
            or mind.playback_type not in ("liveCache", "recording")
            or mind.playback is None
            or mind.playback.end_ms <= 0
        ):
            return None
        return mind.playback.updated_at

    @property
    def source(self) -> str | None:
        """Return the active screen source ('Live TV', 'My Shows', or None)."""
        mind = self._active_mind_state()
        if mind is not None and mind.playback_type is not None:
            if mind.playback_type == "liveCache":
                return "Live TV"
            if mind.playback_type == "recording":
                return "My Shows"
            return None
        return "Live TV" if self.coordinator.data.channel is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose Mind WS playback and program details for cards and automations."""
        mind = self._active_mind_state()
        if mind is None:
            return None
        attrs: dict[str, Any] = {}
        if mind.playback_type is not None:
            attrs["playback_type"] = mind.playback_type
        if mind.playback is not None:
            attrs["playback_speed"] = mind.playback.speed
        prog = mind.current_program
        if prog is not None:
            attrs["program_title"] = prog.title
            if prog.subtitle:
                attrs["program_subtitle"] = prog.subtitle
            if prog.description:
                attrs["program_description"] = prog.description
            if prog.call_sign:
                attrs["call_sign"] = prog.call_sign
        return attrs or None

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

    async def async_media_seek(self, position: float) -> None:
        """Seek playback position (seconds) via Mind WebSocket."""
        if self._mind_coordinator is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="mind_unavailable",
            )
        try:
            await self._mind_coordinator.client.async_seek(int(position * 1000))
        except TivoMindError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "videoPlaybackPositionSet",
                    "error": str(err),
                },
            ) from err

    async def async_select_source(self, source: str) -> None:
        """Switch to a TiVo UI screen (no-op when Mind WS confirms Live TV)."""
        screen = _TELEPORT_SOURCES.get(source)
        if screen is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_source",
                translation_placeholders={"source": source},
            )
        if source == "Live TV":
            # IRCODE LIVETV wakes standby, unlike TELEPORT LIVETV, but swaps tuners
            # when already on Live TV. Only port 1502 can tell us that: port 31339's
            # last channel stays latched through standby and menus, so without a MAK
            # always send the key.
            mind = self._active_mind_state()
            if mind is not None and mind.playback_type == "liveCache":
                return
            await self._run_ircode("LIVETV")
            return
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
        """Tune a channel (by number or favorite name) or play a TiVo recording."""
        norm_type = str(media_type).casefold()
        if norm_type in (MediaType.VIDEO, "recording"):
            if self._mind_coordinator is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unsupported_media_type",
                    translation_placeholders={"media_type": str(media_type)},
                )
            mind = self._active_mind_state()
            if mind is not None and mind.playback_type in (None, "loopset"):
                # uiNavigate playback starts underneath standby without waking HDMI/LEDs;
                # wake to TiVo Central first whenever standby is possible.
                await self._run_ircode("TIVO")
                await self._mind_coordinator.async_wait_for_playback_type(
                    "idle", max_wait=self._wake_settle_timeout
                )
            try:
                await self._mind_coordinator.client.async_play_recording(media_id)
            except TivoMindError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={
                        "command": f"uiNavigate {media_id}",
                        "error": str(err),
                    },
                ) from err
            return

        if norm_type != MediaType.CHANNEL:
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

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse Live TV (On Now) and My Shows folders via Mind WebSocket."""
        if self._mind_coordinator is None or not self._mind_coordinator.client.connected:
            raise BrowseError(
                translation_domain=DOMAIN, translation_key="mind_unavailable"
            )

        if not media_content_id or media_content_id == "root":
            return BrowseMedia(
                media_class=MediaClass.DIRECTORY,
                media_content_id="root",
                media_content_type="root",
                title=self._entry.title,
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMedia(
                        media_class=MediaClass.CHANNEL,
                        media_content_id="live",
                        media_content_type="live",
                        title="Live TV (On Now)",
                        can_play=False,
                        can_expand=True,
                    ),
                    BrowseMedia(
                        media_class=MediaClass.DIRECTORY,
                        media_content_id="my_shows",
                        media_content_type="my_shows",
                        title="My Shows",
                        can_play=False,
                        can_expand=True,
                    ),
                ],
            )

        client = self._mind_coordinator.client

        if media_content_id == "live":
            return await self._browse_live_tv(client)

        if media_content_id == "my_shows":
            return await self._browse_my_shows(client, parent_folder_id=None, title="My Shows")

        if media_content_type == "folder":
            return await self._browse_my_shows(
                client, parent_folder_id=media_content_id, title="Folder"
            )

        raise BrowseError(
            translation_domain=DOMAIN,
            translation_key="unknown_browse_target",
            translation_placeholders={"media_content_id": str(media_content_id)},
        )

    async def _browse_live_tv(self, client: Any) -> BrowseMedia:
        rows: list[tuple[MindChannel, MindProgram | None]]
        try:
            try:
                rows = await client.async_get_grid_now(row_count=100)
            except TivoMindCommandError:
                # The box refused the guide query; the plain channel list still
                # works. After a connection error it would only time out too.
                channels = await client.async_get_channels()
                rows = [(ch, None) for ch in channels]
        except TivoMindError as err:
            raise BrowseError(
                translation_domain=DOMAIN,
                translation_key="browse_live_tv_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        # Put configured favorites first, then remaining digital channels numerically.
        ordered = sorted(
            (r for r in rows if r[0].is_digital),
            key=lambda r: (
                0 if r[0].channel in self._favorites_by_channel else 1,
                _channel_sort_key(r[0].channel),
            ),
        )
        children: list[BrowseMedia] = []
        for ch, prog in ordered:
            fav = self._favorites_by_channel.get(ch.channel)
            label = fav.name if fav is not None else ch.call_sign
            title = f"{ch.channel} {label}"
            if prog is not None:
                title = f"{title} - {prog.title}"
            thumbnail = (fav.logo or None) if fav is not None else None
            if thumbnail is None and prog is not None and prog.collection_id:
                thumbnail = self.get_browse_image_url(
                    MediaType.CHANNEL,
                    ch.channel,
                    media_image_id=prog.collection_id,
                )
            children.append(
                BrowseMedia(
                    media_class=MediaClass.CHANNEL,
                    media_content_id=ch.channel,
                    media_content_type=MediaType.CHANNEL,
                    title=title,
                    can_play=True,
                    can_expand=False,
                    thumbnail=thumbnail,
                )
            )

        return BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id="live",
            media_content_type="live",
            title="Live TV (On Now)",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_my_shows(
        self, client: Any, *, parent_folder_id: str | None, title: str
    ) -> BrowseMedia:
        try:
            items = await client.async_get_folder_items(
                parent_folder_id=parent_folder_id
            )
        except TivoMindError as err:
            raise BrowseError(
                translation_domain=DOMAIN,
                translation_key="browse_my_shows_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        # Keep user folders/recordings ahead of TiVo Suggestions at root.
        if parent_folder_id is None:
            items = sorted(items, key=lambda item: (1 if item.is_suggestion else 0))

        children: list[BrowseMedia] = []
        for item in items:
            if item.is_folder:
                thumbnail = (
                    self.get_browse_image_url(
                        "folder",
                        item.folder_item_id,
                        media_image_id=item.collection_id,
                    )
                    if item.collection_id
                    else None
                )
                children.append(
                    BrowseMedia(
                        media_class=MediaClass.DIRECTORY,
                        media_content_id=item.folder_item_id,
                        media_content_type="folder",
                        title=f"{item.title} ({item.item_count})",
                        can_play=False,
                        can_expand=True,
                        thumbnail=thumbnail,
                    )
                )
            elif item.child_recording_id:
                thumbnail = (
                    self.get_browse_image_url(
                        MediaType.VIDEO,
                        item.child_recording_id,
                        media_image_id=item.collection_id,
                    )
                    if item.collection_id
                    else None
                )
                children.append(
                    BrowseMedia(
                        media_class=MediaClass.VIDEO,
                        media_content_id=item.child_recording_id,
                        media_content_type=MediaType.VIDEO,
                        title=item.title,
                        can_play=True,
                        can_expand=False,
                        thumbnail=thumbnail,
                    )
                )

        return BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id=parent_folder_id or "my_shows",
            media_content_type="folder" if parent_folder_id else "my_shows",
            title=title,
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def async_get_browse_image(
        self,
        media_content_type: MediaType | str,
        media_content_id: str,
        media_image_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Lazily resolve and proxy TiVo collection artwork for Media Browser items."""
        if not media_image_id or self._mind_coordinator is None:
            return (None, None)
        url = await self._mind_coordinator.client.async_get_collection_image(
            media_image_id
        )
        if not url:
            return (None, None)
        return await self._async_fetch_image(url)
