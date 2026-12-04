"""The TiVo integration."""

from __future__ import annotations

import logging
import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration

from .card_resources import async_register_card_resources, async_remove_card_resources
from .client import TivoBusyError, TivoClient, TivoConnectionError
from .const import (
    CONF_MAK,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_PORT,
    DOMAIN,
    LOGO_CACHE_DIR_NAME,
    LOGO_CACHE_URL_BASE,
    PLATFORMS,
)
from .coordinator import TivoCoordinator, TivoMindCoordinator
from .entity import device_identifier
from .identity import async_adopt_tsn, async_migrate_registries, tsn_from_body_id
from .issues import async_clear_issue, async_track_connect_result
from .mind_client import MindState, TivoMindClient

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_CARDS = [
    ("/tivo/tivo-remote-card.js", "www/tivo-remote-card.js"),
]


@dataclass
class TivoRuntimeData:
    """Runtime data attached to a TiVo config entry."""

    client: TivoClient
    coordinator: TivoCoordinator
    mind_client: TivoMindClient | None = None
    mind_coordinator: TivoMindCoordinator | None = None


type TivoConfigEntry = ConfigEntry[TivoRuntimeData]

_LOGGER = logging.getLogger(__name__)

# 0.5.0 cached logos in config/tivo/logos; see const.LOGO_CACHE_DIR_NAME.
_LEGACY_LOGO_DIR_PARTS = ("tivo", "logos")


def _prepare_logo_dir(logo_dir: Path, legacy_dir: Path) -> None:
    """Create the logo cache, moving in any logos cached by 0.5.0.

    Favorites keep working because the /tivo/logos URL didn't change. The old
    folders are removed only if empty, since config/tivo may hold the user's
    own files.
    """
    logo_dir.mkdir(parents=True, exist_ok=True)
    if not legacy_dir.is_dir():
        return
    for item in legacy_dir.iterdir():
        target = logo_dir / item.name
        if item.is_file() and not target.exists():
            try:
                shutil.move(item, target)
            except OSError as err:
                _LOGGER.warning("Couldn't move cached logo %s to %s: %s", item, target, err)
    with suppress(OSError):
        legacy_dir.rmdir()
    with suppress(OSError):
        legacy_dir.parent.rmdir()


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register static card and logo cache paths and Lovelace resources at load."""
    base = Path(__file__).parent
    logo_dir = Path(hass.config.path(LOGO_CACHE_DIR_NAME))
    legacy_dir = Path(hass.config.path(*_LEGACY_LOGO_DIR_PARTS))
    await hass.async_add_executor_job(_prepare_logo_dir, logo_dir, legacy_dir)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(url, str(base / rel_path)) for url, rel_path in _CARDS]
        + [StaticPathConfig(LOGO_CACHE_URL_BASE, str(logo_dir), False)]
    )
    integration = await async_get_integration(hass, DOMAIN)
    version = integration.version or "dev"
    card_urls = [f"{url}?v={version}" for url, _ in _CARDS]
    await async_register_card_resources(hass, card_urls)
    for url in card_urls:
        add_extra_js_url(hass, url)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Set up TiVo from a config entry."""
    host: str = entry.data[CONF_HOST]
    port: int = entry.data.get(CONF_PORT, DEFAULT_PORT)

    # Entries added by address that have since learned their TSN: move the registries.
    async_migrate_registries(hass, entry)

    client = TivoClient(host, port)
    try:
        await client.start()
    except TivoBusyError as err:
        async_track_connect_result(hass, entry, err)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="device_busy",
            translation_placeholders={"host": host, "port": str(port)},
        ) from err
    except TivoConnectionError as err:
        async_track_connect_result(hass, entry, err)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="remote_control_refused" if err.refused else "cannot_connect",
            translation_placeholders={"host": host, "port": str(port)},
        ) from err
    async_track_connect_result(hass, entry, None)

    coordinator = TivoCoordinator(hass, entry, client)
    client.set_state_callback(coordinator.handle_state_update)
    client.set_connect_result_callback(
        lambda err: async_track_connect_result(hass, entry, err)
    )

    mind_client: TivoMindClient | None = None
    mind_coordinator: TivoMindCoordinator | None = None
    mak = str(entry.data.get(CONF_MAK, "")).strip()
    if mak:
        mind_client = TivoMindClient(
            async_get_clientsession(hass),
            host,
            mak,
            on_auth_error=lambda: entry.async_start_reauth(hass),
        )
        mind_coordinator = TivoMindCoordinator(hass, entry, mind_client)
        if entry.unique_id is None:
            # Added by address (e.g. in 0.5.0): take the TSN once Mind reports the bodyId.
            def _on_mind_state(state: MindState) -> None:
                mind_coordinator.handle_state_update(state)
                if entry.unique_id is None and (tsn := tsn_from_body_id(state.body_id)):
                    async_adopt_tsn(hass, entry, tsn)

            mind_client.set_state_callback(_on_mind_state)
        else:
            mind_client.set_state_callback(mind_coordinator.handle_state_update)
        await mind_client.start()

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, device_identifier(entry))},
        manufacturer="TiVo",
        name=entry.title,
        model=entry.data.get(CONF_MODEL),
        sw_version=entry.data.get(CONF_SW_VERSION),
        serial_number=entry.data.get(CONF_TSN),
    )

    async def _async_stop(_event: Event) -> None:
        if mind_client is not None:
            await mind_client.stop()
        await client.stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    entry.runtime_data = TivoRuntimeData(
        client=client,
        coordinator=coordinator,
        mind_client=mind_client,
        mind_coordinator=mind_coordinator,
    )

    if PLATFORMS:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_reload_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> None:
    """Reload the config entry when options (favorites) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Unload a TiVo config entry."""
    unload_ok = (
        await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if PLATFORMS
        else True
    )
    if unload_ok:
        async_clear_issue(hass, entry)
        if entry.runtime_data.mind_client is not None:
            await entry.runtime_data.mind_client.stop()
        await entry.runtime_data.client.stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> None:
    """Remove the entry's repair issue, and shared files once the last entry is deleted."""
    # An entry deleted while retrying setup is never unloaded, so clear it here too.
    async_clear_issue(hass, entry)
    if not hass.config_entries.async_entries(DOMAIN):
        cache_dir = Path(hass.config.path(LOGO_CACHE_DIR_NAME))
        await hass.async_add_executor_job(shutil.rmtree, cache_dir, True)
        await async_remove_card_resources(hass, [url for url, _ in _CARDS])
