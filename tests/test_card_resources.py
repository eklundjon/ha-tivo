"""Tests for bundled Lovelace card registration and cleanup (card_resources.py)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

import custom_components.tivo as integration
from custom_components.tivo.card_resources import (
    async_register_card_resources,
    async_remove_card_resources,
)
from custom_components.tivo.const import DOMAIN

from .ha_compat import LOVELACE_YAML_RESOURCES, MockConfigEntry

CARD_PATH = "/tivo/tivo-remote-card.js"
OTHER = {"res_type": "module", "url": "/hacsfiles/other-card/other-card.js"}


def _urls(version: str) -> list[str]:
    return [f"{CARD_PATH}?v={version}"]


@pytest.fixture
async def resources(hass: HomeAssistant):
    """Return a real storage-mode Lovelace resource collection."""
    assert await async_setup_component(hass, "lovelace", {})
    return hass.data[LOVELACE_DATA].resources


def _ours(resources) -> list[tuple[str, str]]:
    return sorted(
        (item["type"], item["url"])
        for item in resources.async_items()
        if item["url"].startswith("/tivo/")
    )


async def test_new_install_adds_module_resource(hass: HomeAssistant, resources) -> None:
    """Registering creates one module resource and leaves other resources alone."""
    await resources.async_create_item(OTHER)

    await async_register_card_resources(hass, _urls("0.1.0"))

    assert _ours(resources) == [("module", f"{CARD_PATH}?v=0.1.0")]
    assert OTHER["url"] in [item["url"] for item in resources.async_items()]


async def test_upgrade_updates_existing_entry_in_place(
    hass: HomeAssistant, resources
) -> None:
    """Version bump updates the ?v= URL in place rather than recreating."""
    await async_register_card_resources(hass, _urls("0.1.0rc1"))
    ids = [item["id"] for item in resources.async_items()]

    await async_register_card_resources(hass, _urls("0.1.0"))

    assert _ours(resources) == [("module", f"{CARD_PATH}?v=0.1.0")]
    assert [item["id"] for item in resources.async_items()] == ids


async def test_same_version_writes_nothing(hass: HomeAssistant, resources) -> None:
    """Re-running registration at the same version performs no storage writes."""
    await async_register_card_resources(hass, _urls("0.1.0"))

    with (
        patch.object(resources, "async_create_item") as create,
        patch.object(resources, "async_update_item") as update,
        patch.object(resources, "async_delete_item") as delete,
    ):
        await async_register_card_resources(hass, _urls("0.1.0"))

    create.assert_not_called()
    update.assert_not_called()
    delete.assert_not_called()


async def test_duplicates_and_wrong_type_are_repaired(
    hass: HomeAssistant, resources
) -> None:
    """Manual js-typed entries and stale duplicates collapse into one module entry."""
    await resources.async_create_item({"res_type": "js", "url": f"{CARD_PATH}?v=0.0.1"})
    await resources.async_create_item({"res_type": "module", "url": CARD_PATH})

    await async_register_card_resources(hass, _urls("0.1.0"))

    assert _ours(resources) == [("module", f"{CARD_PATH}?v=0.1.0")]


async def test_yaml_mode_and_missing_lovelace_are_noops(hass: HomeAssistant) -> None:
    """No-op cleanly when lovelace is absent or in read-only YAML mode."""
    await async_register_card_resources(hass, _urls("0.1.0"))
    await async_remove_card_resources(hass, _urls("0.1.0"))

    assert await async_setup_component(
        hass, "lovelace", {"lovelace": {**LOVELACE_YAML_RESOURCES, "resources": []}}
    )
    await async_register_card_resources(hass, _urls("0.1.0"))
    assert hass.data[LOVELACE_DATA].resources.async_items() == []


async def test_storage_failure_is_logged_not_raised(
    hass: HomeAssistant, resources, caplog
) -> None:
    """Storage errors log warnings rather than failing integration setup or removal."""
    with patch.object(
        resources, "async_create_item", side_effect=RuntimeError("disk full")
    ):
        await async_register_card_resources(hass, _urls("0.1.0"))
    assert "Couldn't add the TiVo card" in caplog.text

    await async_register_card_resources(hass, _urls("0.1.0"))
    with patch.object(
        resources, "async_delete_item", side_effect=RuntimeError("disk full")
    ):
        await async_remove_card_resources(hass, [CARD_PATH])
    assert "Couldn't remove the TiVo card" in caplog.text


async def test_async_setup_registers_matching_static_and_extra_js(
    hass: HomeAssistant, resources, monkeypatch, tmp_path: Path
) -> None:
    """async_setup mounts static card and logo cache paths and aligns resource URLs."""
    http_mock = MagicMock(async_register_static_paths=AsyncMock())
    monkeypatch.setattr(hass, "http", http_mock)

    with (
        patch.object(
            hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
        ),
        patch("custom_components.tivo.add_extra_js_url") as add_js,
    ):
        assert await integration.async_setup(hass, {})

    http_mock.async_register_static_paths.assert_awaited_once()
    registered = http_mock.async_register_static_paths.call_args.args[0]
    assert {cfg.url_path for cfg in registered} == {CARD_PATH, "/tivo/logos"}
    assert (tmp_path / ".tivo_logos").is_dir()
    extra_urls = [call.args[1] for call in add_js.call_args_list]
    assert extra_urls == [item["url"] for item in resources.async_items()]
    assert extra_urls[0].startswith(f"{CARD_PATH}?v=")


@pytest.mark.parametrize("another_box", [False, True])
async def test_removing_last_entry_removes_card_resources(
    hass: HomeAssistant, resources, another_box: bool, tmp_path: Path
) -> None:
    """Deleting the last TiVo config entry cleans up resources and cached logos."""
    await async_register_card_resources(hass, _urls("0.1.0"))
    logo_file = tmp_path / ".tivo_logos" / "fox.png"
    logo_file.parent.mkdir(parents=True)
    logo_file.write_bytes(b"png")
    # A user's own config/tivo folder must survive removal (review finding 14).
    user_file = tmp_path / "tivo" / "notes.txt"
    user_file.parent.mkdir(parents=True)
    user_file.write_text("mine")
    if another_box:
        MockConfigEntry(domain=DOMAIN, data={"host": "192.168.42.90"}).add_to_hass(hass)
    removed = MockConfigEntry(domain=DOMAIN, data={"host": "192.168.42.83"})

    with patch.object(
        hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
    ):
        await integration.async_remove_entry(hass, removed)

    assert bool(_ours(resources)) is another_box
    assert logo_file.exists() is another_box
    assert user_file.read_text() == "mine"


@pytest.mark.parametrize("user_file_present", [False, True])
async def test_async_setup_migrates_legacy_logo_cache(
    hass: HomeAssistant, resources, monkeypatch, tmp_path: Path, user_file_present: bool
) -> None:
    """Logos cached by 0.5.0 in config/tivo/logos move to the new cache folder."""
    monkeypatch.setattr(
        hass, "http", MagicMock(async_register_static_paths=AsyncMock())
    )
    legacy = tmp_path / "tivo" / "logos"
    legacy.mkdir(parents=True)
    (legacy / "fox_fav1.png").write_bytes(b"png")
    user_file = tmp_path / "tivo" / "notes.txt"
    if user_file_present:
        user_file.write_text("mine")

    with (
        patch.object(
            hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
        ),
        patch("custom_components.tivo.add_extra_js_url"),
    ):
        assert await integration.async_setup(hass, {})

    assert (tmp_path / ".tivo_logos" / "fox_fav1.png").read_bytes() == b"png"
    assert not legacy.exists()
    # config/tivo is removed only when nothing of the user's is left in it.
    assert (tmp_path / "tivo").exists() is user_file_present
    if user_file_present:
        assert user_file.read_text() == "mine"
