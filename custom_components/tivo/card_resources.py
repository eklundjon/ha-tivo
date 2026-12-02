"""Lovelace resource registration for the bundled TiVo card.

add_extra_js_url only reaches pages rendered after async_setup has run, whereas
Home Assistant serves the frontend early in startup before custom integrations
load. Registering the same ?v= module URL in Lovelace's storage resource
collection covers pages loaded during startup too, while running only one copy
of the module when both are present.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from urllib.parse import urlsplit

from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

RESOURCE_TYPE = "module"


async def async_storage_resources(
    hass: HomeAssistant,
) -> ResourceStorageCollection | None:
    """Return the loaded storage resource collection, or None in YAML mode."""
    lovelace = hass.data.get(LOVELACE_DATA)
    resources = lovelace.resources if lovelace is not None else None
    if not isinstance(resources, ResourceStorageCollection):
        return None
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    return resources


async def async_register_card_resources(
    hass: HomeAssistant, urls: Iterable[str]
) -> None:
    """Keep one module resource per card at the current ?v= URL (best-effort)."""
    try:
        resources = await async_storage_resources(hass)
        if resources is None:
            return
        for url in urls:
            mine = _items_for(resources, urlsplit(url).path)
            if not mine:
                await resources.async_create_item(
                    {"res_type": RESOURCE_TYPE, "url": url}
                )
                continue
            first, *extra = mine
            if first.get("url") != url or first.get("type") != RESOURCE_TYPE:
                await resources.async_update_item(
                    first["id"], {"res_type": RESOURCE_TYPE, "url": url}
                )
            for item in extra:
                await resources.async_delete_item(item["id"])
    except Exception:
        _LOGGER.warning(
            "Couldn't add the TiVo card to the dashboard resources",
            exc_info=True,
        )


async def async_remove_card_resources(
    hass: HomeAssistant, urls: Iterable[str]
) -> None:
    """Delete the card resources when the last TiVo config entry is removed."""
    try:
        resources = await async_storage_resources(hass)
        if resources is None:
            return
        for url in urls:
            for item in _items_for(resources, urlsplit(url).path):
                await resources.async_delete_item(item["id"])
    except Exception:
        _LOGGER.warning(
            "Couldn't remove the TiVo card from the dashboard resources",
            exc_info=True,
        )


def _items_for(resources: ResourceStorageCollection, path: str) -> list[dict]:
    """Return resources matching a card URL path (ignoring the ?v= query)."""
    return [
        item
        for item in resources.async_items()
        if urlsplit(item.get("url", "")).path == path
    ]
