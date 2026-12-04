"""Button entity platform for TiVo favorite channels."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .client import TivoCommandError, TivoConnectionError
from .const import DOMAIN
from .coordinator import TivoCoordinator
from .entity import TivoEntity, device_identifier
from .favorites import Favorite, favorite_button_unique_id, parse_favorites

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one button entity per configured favorite channel."""
    favorites = parse_favorites(entry.options)
    dev_id = device_identifier(entry)
    active_unique_ids = {favorite_button_unique_id(dev_id, fav.id) for fav in favorites}

    # Sweep any stale favorite button entities left over from removed favorites.
    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if (
            reg_entry.domain == Platform.BUTTON
            and reg_entry.platform == DOMAIN
            and reg_entry.unique_id not in active_unique_ids
        ):
            ent_reg.async_remove(reg_entry.entity_id)

    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        TivoFavoriteButton(coordinator, entry, fav) for fav in favorites
    )


class TivoFavoriteButton(TivoEntity, ButtonEntity):
    """Momentary button that tunes the TiVo to a configured favorite channel."""

    # Named after the favorite (_attr_name); the key is for icons.json.
    _attr_translation_key = "favorite"

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        favorite: Favorite,
    ) -> None:
        super().__init__(coordinator, entry)
        self._favorite = favorite
        self._attr_unique_id = favorite_button_unique_id(
            device_identifier(entry), favorite.id
        )
        self._attr_name = favorite.name
        self._attr_entity_picture = favorite.logo or None
        self._attr_extra_state_attributes = {"channel": favorite.channel}

    async def async_press(self) -> None:
        """Tune the TiVo to this favorite channel (auto-entering Live TV if needed)."""
        try:
            await self.coordinator.client.tune_channel(self._favorite.channel)
        except TivoCommandError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tune_failed",
                translation_placeholders={
                    "channel": self._favorite.channel,
                    "error": err.detail,
                },
            ) from err
        except TivoConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tune_failed",
                translation_placeholders={
                    "channel": self._favorite.channel,
                    "error": str(err),
                },
            ) from err
