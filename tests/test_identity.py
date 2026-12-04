"""Tests for moving entries added by address (no unique ID) over to the box's TSN."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo.const import (
    CONF_FAVORITES,
    CONF_MAK,
    CONF_MODEL,
    CONF_TSN,
    DOMAIN,
)
from custom_components.tivo.identity import async_migrate_registries, tsn_from_body_id

from .conftest import MOCK_HOST, MOCK_MAK, MOCK_NAME, MOCK_PORT, MOCK_TSN
from .test_config_flow import MOCK_DISCOVERY

_RECONFIGURE_WITH_MAK = {
    CONF_HOST: MOCK_HOST,
    CONF_PORT: MOCK_PORT,
    CONF_NAME: MOCK_NAME,
    CONF_MAK: MOCK_MAK,
}


@pytest.fixture
def legacy_entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry as 0.5.0 created it when added by address without a MAK."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data={CONF_HOST: MOCK_HOST, CONF_PORT: MOCK_PORT},
        options={CONF_FAVORITES: [{"id": "fav1", "name": "KTBC", "channel": "7.1"}]},
        unique_id=None,
    )
    entry.add_to_hass(hass)
    return entry


@contextmanager
def _patched(mock_tivo_client, mock_mind_client):
    with (
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        yield


def _registry_snapshot(hass: HomeAssistant, entry) -> dict[str, str]:
    ent_reg = er.async_get(hass)
    return {
        e.entity_id: e.unique_id for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    }


def _assert_moved_to_tsn(hass: HomeAssistant, entry, before: dict[str, str]) -> None:
    after = _registry_snapshot(hass, entry)
    # Every entity keeps its entity ID, its unique ID rekeyed from the entry ID to
    # the TSN. (Adding a MAK also brings in the Mind sensors.)
    assert before.keys() <= after.keys()
    assert all(uid.startswith(f"{MOCK_TSN}_") for uid in after.values())
    for entity_id, old_unique_id in before.items():
        assert old_unique_id.startswith(f"{entry.entry_id}_")
        assert after[entity_id] == old_unique_id.replace(entry.entry_id, MOCK_TSN, 1)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].identifiers == {(DOMAIN, MOCK_TSN)}
    assert devices[0].serial_number == MOCK_TSN


def test_tsn_from_body_id() -> None:
    assert tsn_from_body_id(f"tsn:{MOCK_TSN}") == MOCK_TSN
    assert tsn_from_body_id("tsn:-") is None
    assert tsn_from_body_id("") is None
    assert tsn_from_body_id(None) is None


async def test_mind_body_id_moves_entry_to_tsn(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """With a MAK, the first Mind bodyId gives the entry its TSN and keeps every entity."""
    hass.config_entries.async_update_entry(
        legacy_entry, data={**legacy_entry.data, CONF_MAK: MOCK_MAK}
    )
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        before = _registry_snapshot(hass, legacy_entry)
        assert "button.hypnotoad_ktbc" in before
        assert "sensor.hypnotoad_disk_usage" in before
        er.async_get(hass).async_update_entity("remote.hypnotoad", name="Den TiVo")

        # Not connected yet: no bodyId, nothing changes.
        mock_mind_client._callback(replace(mock_mind_client.state, body_id=None))
        assert legacy_entry.unique_id is None

        mock_mind_client._callback(mock_mind_client.state)
        await hass.async_block_till_done()

    assert legacy_entry.state is ConfigEntryState.LOADED
    assert legacy_entry.unique_id == MOCK_TSN
    assert legacy_entry.data[CONF_TSN] == MOCK_TSN
    _assert_moved_to_tsn(hass, legacy_entry, before)
    assert er.async_get(hass).async_get("remote.hypnotoad").name == "Den TiVo"


async def test_mind_body_id_of_a_box_added_twice_changes_nothing(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client, caplog
) -> None:
    """If another entry already has the TSN, the legacy entry keeps its entry-ID keys."""
    MockConfigEntry(domain=DOMAIN, title="Other", data={}, unique_id=MOCK_TSN).add_to_hass(hass)
    hass.config_entries.async_update_entry(
        legacy_entry, data={**legacy_entry.data, CONF_MAK: MOCK_MAK}
    )
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        with caplog.at_level(logging.WARNING):
            mock_mind_client._callback(mock_mind_client.state)
            await hass.async_block_till_done()

    assert legacy_entry.unique_id is None
    assert "same TSN as Other" in caplog.text


async def test_discovery_moves_entry_without_mak_to_tsn(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """Zeroconf at the entry's address gives it the TSN and model, then reloads it."""
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        before = _registry_snapshot(hass, legacy_entry)

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=MOCK_DISCOVERY
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert legacy_entry.unique_id == MOCK_TSN
    assert legacy_entry.data[CONF_MODEL] == "Series 4 (Premiere)"
    assert legacy_entry.state is ConfigEntryState.LOADED
    _assert_moved_to_tsn(hass, legacy_entry, before)


async def _discovery_card(hass: HomeAssistant) -> str:
    """Discover the box; an entry added by hostname doesn't match, so a card stays open."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=MOCK_DISCOVERY
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    return result["flow_id"]


async def test_reconfigure_with_mak_moves_entry_to_tsn(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """Adding a MAK through Reconfigure gives the entry its TSN and closes the discovery card."""
    hass.config_entries.async_update_entry(
        legacy_entry, data={**legacy_entry.data, CONF_HOST: "dvr-6d42.local"}
    )
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        before = _registry_snapshot(hass, legacy_entry)
        await _discovery_card(hass)

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": legacy_entry.entry_id}
        )
        with patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {**_RECONFIGURE_WITH_MAK, CONF_HOST: "dvr-6d42.local"},
            )
            await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert legacy_entry.unique_id == MOCK_TSN
    assert legacy_entry.data[CONF_MAK] == MOCK_MAK
    _assert_moved_to_tsn(hass, legacy_entry, before)
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_mind_body_id_closes_discovery_card(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """Taking the TSN from Mind also closes a discovery card left open for the box."""
    hass.config_entries.async_update_entry(
        legacy_entry,
        data={**legacy_entry.data, CONF_HOST: "dvr-6d42.local", CONF_MAK: MOCK_MAK},
    )
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        await _discovery_card(hass)
        mock_mind_client._callback(mock_mind_client.state)
        await hass.async_block_till_done()

    assert legacy_entry.unique_id == MOCK_TSN
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_confirming_a_stale_discovery_card_aborts(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """A card confirmed after its box was configured aborts instead of probing the busy port."""
    hass.config_entries.async_update_entry(
        legacy_entry, data={**legacy_entry.data, CONF_HOST: "dvr-6d42.local"}
    )
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        flow_id = await _discovery_card(hass)
        # The entry gets the TSN some other way, leaving this card behind.
        hass.config_entries.async_update_entry(legacy_entry, unique_id=MOCK_TSN)
        await hass.async_block_till_done()

        with patch("custom_components.tivo.config_flow.validate_connection") as probe:
            result = await hass.config_entries.flow.async_configure(flow_id, {CONF_NAME: "Dup"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    probe.assert_not_called()


async def test_reconfigure_with_mak_of_another_entry_aborts(
    hass: HomeAssistant, legacy_entry, mock_tivo_client, mock_mind_client
) -> None:
    """A MAK that reveals a TSN another entry already has means the box is added twice."""
    MockConfigEntry(domain=DOMAIN, title="Other", data={}, unique_id=MOCK_TSN).add_to_hass(hass)
    with _patched(mock_tivo_client, mock_mind_client):
        assert await hass.config_entries.async_setup(legacy_entry.entry_id)
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": legacy_entry.entry_id}
        )
        with patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                _RECONFIGURE_WITH_MAK,
            )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert legacy_entry.unique_id is None
    assert CONF_MAK not in legacy_entry.data


async def test_migration_leaves_taken_ids_alone(
    hass: HomeAssistant, legacy_entry, caplog
) -> None:
    """A device or unique ID already keyed by the TSN is not overwritten."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    old_id = legacy_entry.entry_id
    dev_reg.async_get_or_create(config_entry_id=old_id, identifiers={(DOMAIN, old_id)})
    dev_reg.async_get_or_create(config_entry_id=old_id, identifiers={(DOMAIN, MOCK_TSN)})
    ent_reg.async_get_or_create(
        "remote", DOMAIN, f"{old_id}_remote", config_entry=legacy_entry, suggested_object_id="old"
    )
    ent_reg.async_get_or_create(
        "remote", DOMAIN, f"{MOCK_TSN}_remote", config_entry=legacy_entry, suggested_object_id="new"
    )
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, "unrelated", config_entry=legacy_entry, suggested_object_id="other"
    )
    hass.config_entries.async_update_entry(legacy_entry, unique_id=MOCK_TSN)

    with caplog.at_level(logging.WARNING):
        async_migrate_registries(hass, legacy_entry)

    assert any(
        (DOMAIN, old_id) in d.identifiers
        for d in dr.async_entries_for_config_entry(dev_reg, old_id)
    )
    assert ent_reg.async_get("remote.old").unique_id == f"{old_id}_remote"
    assert ent_reg.async_get("sensor.other").unique_id == "unrelated"
    assert "already has a device" in caplog.text
    assert "already taken" in caplog.text
