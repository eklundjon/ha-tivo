"""Tests that entity icons come from icons.json."""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.tivo.const import CONF_FAVORITES

ICONS = json.loads(
    (Path(__file__).parent.parent / "custom_components/tivo/icons.json").read_text()
)["entity"]


async def test_every_entity_has_an_icon_entry(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Each entity with a translation key has an icons.json icon, and none are unused."""
    entry, _client, _mind = setup_integration_with_mak
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_FAVORITES: [{"id": "fav1", "name": "WGN", "channel": "9.1"}]},
    )
    await hass.async_block_till_done()

    used: set[tuple[str, str]] = set()
    for reg_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if reg_entry.translation_key is None:
            continue
        key = (reg_entry.domain, reg_entry.translation_key)
        assert reg_entry.translation_key in ICONS.get(reg_entry.domain, {}), key
        used.add(key)
        # No icon set in Python, so the frontend uses icons.json.
        state = hass.states.get(reg_entry.entity_id)
        assert state is not None
        assert "icon" not in state.attributes

    declared = {(domain, key) for domain, keys in ICONS.items() for key in keys}
    assert declared == used
