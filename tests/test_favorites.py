"""Unit tests for favorites helpers and TivoOptionsFlow."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.tivo.const import CONF_FAVORITES, DOMAIN
from custom_components.tivo.favorites import (
    Favorite,
    favorite_button_unique_id,
    parse_favorites,
    validate_logo,
)
from custom_components.tivo.logos import LogoMatch
from custom_components.tivo.mind_client import MindChannel, TivoMindConnectionError

from .conftest import MOCK_TSN

TWO_FAVORITES = [
    {"id": "fav1", "name": "ABC 7", "channel": "7.1"},
    {"id": "fav2", "name": "WGN", "channel": "9.1"},
]

# ── Favorites helpers ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("https://example.com/logos/wgn.png", "https://example.com/logos/wgn.png"),
        ("http://192.168.42.10/wls.png", "http://192.168.42.10/wls.png"),
        ("/local/tivo/abc7.png", "/local/tivo/abc7.png"),
        ("/tivo/logos/ktbcdt_fav1.png", "/tivo/logos/ktbcdt_fav1.png"),
    ],
)
def test_validate_logo_valid(raw: str, expected: str) -> None:
    """Valid http(s) URLs, /local/ and /tivo/logos/ paths, and blank values pass validation."""
    assert validate_logo(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://example.com/logo.png",
        "not-a-url.png",
        "https://",
        "/local/",
        "/local/../secrets.yaml",
        "/tivo/logos/",
        "/tivo/logos/../secrets.yaml",
        "/etc/passwd",
    ],
)
def test_validate_logo_invalid(raw: str) -> None:
    """Unsupported schemes, relative paths, and path traversal fail validation."""
    with pytest.raises(ValueError):
        validate_logo(raw)


def test_parse_favorites_skips_malformed_entries() -> None:
    """Malformed entries in options are ignored while valid ones normalize cleanly."""
    parsed = parse_favorites(
        {
            CONF_FAVORITES: [
                {"id": "a", "name": "ABC 7", "channel": "0007 0001", "logo": "/local/abc7.png"},
                {"id": "b", "name": "WGN", "channel": "9.1"},
                {"id": "", "name": "Missing ID", "channel": "2.1"},
                {"id": "badch", "name": "Bad", "channel": "abc"},
                {"id": "badlogo", "name": "BadLogo", "channel": "5.1", "logo": "ftp://x/a.png"},
                "not-a-dict",
            ]
        }
    )
    assert parsed == [
        Favorite(id="a", name="ABC 7", channel="7.1", logo="/local/abc7.png"),
        Favorite(id="b", name="WGN", channel="9.1", logo=""),
    ]
    assert parse_favorites({}) == []
    assert parse_favorites({CONF_FAVORITES: "invalid"}) == []


# ── Options flow (OptionsFlowWithReload) ───────────────────────────────────────


async def test_options_add_favorites_and_add_another(
    hass: HomeAssistant, setup_integration
) -> None:
    """When empty, options flow jumps straight to add and supports add_another batching."""
    entry, _client = setup_integration

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_favorite"

    # Validation errors on bad input.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_NAME: "   ", "channel": "bad", "logo": "ftp://bad/x.png", "add_another": False},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        CONF_NAME: "empty_name",
        "channel": "invalid_channel",
        "logo": "invalid_logo",
    }

    # Add first favorite with add_another=True -> blank follow-up form.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "ABC 7",
            "channel": "0007 0001",
            "logo": "https://example.com/abc7.png",
            "add_another": True,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_another_favorite"
    assert result["description_placeholders"] == {"count": "1"}

    # Add second favorite with add_another=False -> persists both and reloads.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_NAME: "WGN", "channel": "9.1", "add_another": False},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = entry.options[CONF_FAVORITES]
    assert len(saved) == 2
    assert saved[0]["name"] == "ABC 7"
    assert saved[0]["channel"] == "7.1"
    assert saved[0]["logo"] == "https://example.com/abc7.png"
    assert saved[1]["name"] == "WGN"
    assert saved[1]["channel"] == "9.1"
    assert "logo" not in saved[1]
    assert saved[0]["id"] != saved[1]["id"]



async def test_options_add_another_blank_submit_saves(
    hass: HomeAssistant, setup_integration
) -> None:
    """The follow-up form validates entries and saves the session's favorites when blank."""
    entry, _client = setup_integration
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "ABC 7", "channel": "7.1", "add_another": True}
    )
    assert result["step_id"] == "add_another_favorite"

    # A half-filled entry is still validated, keeping what was typed.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "WGN", "add_another": True}
    )
    assert result["step_id"] == "add_another_favorite"
    assert result["errors"] == {"channel": "invalid_channel"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "WGN", "channel": "9.1", "add_another": True}
    )
    assert result["step_id"] == "add_another_favorite"
    assert result["description_placeholders"] == {"count": "2"}

    # Blank submit (add_another still checked) saves both and finishes.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "  ", "channel": "", "add_another": True}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [f["name"] for f in entry.options[CONF_FAVORITES]] == ["ABC 7", "WGN"]


async def test_options_rejects_new_http_logos(
    hass: HomeAssistant, setup_integration
) -> None:
    """New http:// logos are refused; an existing one survives an edit unchanged."""
    entry, _client = setup_integration
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_FAVORITES: [
                {"id": "fav1", "name": "WLS", "channel": "7.1", "logo": "http://nas/wls.png"},
            ]
        },
    )
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_favorite"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "WGN", "channel": "9.1", "logo": "HTTP://nas/wgn.png"}
    )
    assert result["errors"] == {"logo": "insecure_logo"}
    hass.config_entries.options.async_abort(result["flow_id"])

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_favorite"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"favorite": "fav1"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "WLS", "channel": "7.1", "logo": "http://nas/other.png"}
    )
    assert result["errors"] == {"logo": "insecure_logo"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "WLS HD", "channel": "7.1", "logo": "http://nas/wls.png"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_FAVORITES][0]["name"] == "WLS HD"
    assert entry.options[CONF_FAVORITES][0]["logo"] == "http://nas/wls.png"

async def test_options_edit_favorite_preserves_id(
    hass: HomeAssistant, setup_integration
) -> None:
    """Editing a favorite updates its fields while keeping its stable ID intact."""
    entry, _client = setup_integration
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_FAVORITES: [
                {"id": "fav1", "name": "ABC 7", "channel": "7.1", "logo": "/local/abc7.png"},
                {"id": "fav2", "name": "WGN", "channel": "9.1"},
            ]
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == [
        "add_favorite",
        "fetch_logos",
        "edit_favorite",
        "remove_favorite",
    ]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_favorite"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "edit_favorite"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"favorite": "fav1"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "edit_favorite_details"

    # Invalid edit stays on form with errors.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_NAME: "WLS", "channel": "0", "logo": "/local/abc7.png"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"channel": "invalid_channel"}

    # Valid edit updates name/channel and clears logo, preserving id='fav1'.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_NAME: "WLS HD", "channel": "7.2", "logo": ""},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = entry.options[CONF_FAVORITES]
    assert saved == [
        {"id": "fav1", "name": "WLS HD", "channel": "7.2"},
        {"id": "fav2", "name": "WGN", "channel": "9.1"},
    ]


async def test_options_remove_favorites_cleans_entity_registry(
    hass: HomeAssistant, setup_integration
) -> None:
    """Removing favorites deletes their orphaned button entities from entity_registry."""
    entry, _client = setup_integration
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_FAVORITES: [
                {"id": "fav1", "name": "ABC 7", "channel": "7.1"},
                {"id": "fav2", "name": "WGN", "channel": "9.1"},
            ]
        },
    )

    ent_reg = er.async_get(hass)
    btn1 = ent_reg.async_get_or_create(
        Platform.BUTTON,
        DOMAIN,
        favorite_button_unique_id(MOCK_TSN, "fav1"),
        config_entry=entry,
    )
    btn2 = ent_reg.async_get_or_create(
        Platform.BUTTON,
        DOMAIN,
        favorite_button_unique_id(MOCK_TSN, "fav2"),
        config_entry=entry,
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_favorite"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "remove_favorite"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"favorites": ["fav1"]}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_FAVORITES] == [{"id": "fav2", "name": "WGN", "channel": "9.1"}]
    assert ent_reg.async_get(btn1.entity_id) is None
    assert ent_reg.async_get(btn2.entity_id) is not None


async def test_options_import_channels_from_mind_ws(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """When Mind WS is connected, Options offers importing received OTA channels."""
    entry, _client, mind_client = setup_integration_with_mak
    mind_client.async_get_channels = AsyncMock(
        return_value=[
            MindChannel("7.1", "7-1", "KTBCDT", affiliate="Fox Affiliate", is_favorite=True),
            MindChannel("36.1", "36-1", "KXANDT", affiliate="NBC Affiliate"),
            MindChannel("1", "1", "NOANLG", is_digital=False),
        ]
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert "import_channels" in result["menu_options"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "import_channels"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "import_channels"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"channels": ["7.1", "36.1"]}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = parse_favorites(entry.options)
    assert [(f.channel, f.name) for f in saved] == [
        ("7.1", "KTBCDT"),
        ("36.1", "KXANDT"),
    ]

    # Re-opening import when all digital channels are already configured aborts cleanly
    result2 = await hass.config_entries.options.async_init(entry.entry_id)
    result2 = await hass.config_entries.options.async_configure(
        result2["flow_id"], {"next_step_id": "import_channels"}
    )
    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "no_new_channels"

    # Mind WS error during channelSearch aborts cleanly
    mind_client.async_get_channels = AsyncMock(
        side_effect=TivoMindConnectionError("offline")
    )
    result3 = await hass.config_entries.options.async_init(entry.entry_id)
    result3 = await hass.config_entries.options.async_configure(
        result3["flow_id"], {"next_step_id": "import_channels"}
    )
    assert result3["type"] is FlowResultType.ABORT
    assert result3["reason"] == "mind_unavailable"


async def test_options_fetch_logos_downloads_selected_matches(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Options menu fetches missing logos, confirms matches, and saves /tivo/logos paths."""
    entry, client, mind_client = setup_integration_with_mak
    with (
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mind_client),
    ):
        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_FAVORITES: [
                    {"id": "fav1", "name": "KTBCDT", "channel": "7.1"},
                    {"id": "fav2", "name": "KXANDT", "channel": "36.1"},
                ]
            },
        )
        await hass.async_block_till_done()

    mind_client.async_get_channels = AsyncMock(
        return_value=[
            MindChannel("7.1", "7-1", "KTBCDT", affiliate="Fox Affiliate"),
            MindChannel("36.1", "36-1", "KXANDT", affiliate="NBC Affiliate"),
        ]
    )
    fake_matches = [
        LogoMatch(
            "fav1",
            "KTBCDT",
            "7.1",
            "Fox Broadcasting Company",
            "Fox logo 2019.svg",
            "https://thumb.wikimedia.org/fox.png",
        ),
        LogoMatch(
            "fav2",
            "KXANDT",
            "36.1",
            "KXAN-TV",
            "KXAN Generic Black.svg",
            "https://thumb.wikimedia.org/kxan.png",
        ),
    ]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert "fetch_logos" in result["menu_options"]

    with patch(
        "custom_components.tivo.config_flow.async_find_logos",
        new=AsyncMock(return_value=fake_matches),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "fetch_logos"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "fetch_logos"

    # User selects only fav1; fav2 stays without a logo.
    with (
        patch(
            "custom_components.tivo.config_flow.async_download_logo",
            new=AsyncMock(return_value="/tivo/logos/ktbcdt_fav1.png"),
        ),
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mind_client),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"logos": ["fav1"]}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = {f.id: f for f in parse_favorites(entry.options)}
    assert saved["fav1"].logo == "/tivo/logos/ktbcdt_fav1.png"
    assert saved["fav2"].logo == ""

    # No matches found aborts cleanly.
    result2 = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(
        "custom_components.tivo.config_flow.async_find_logos",
        new=AsyncMock(return_value=[]),
    ):
        result2 = await hass.config_entries.options.async_configure(
            result2["flow_id"], {"next_step_id": "fetch_logos"}
        )
    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "no_logos_found"


async def _menu(hass: HomeAssistant, entry, step: str | None = None) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    if step is not None:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
    return result


async def test_options_on_unloaded_entry_offers_no_import(
    hass: HomeAssistant, config_entry
) -> None:
    """With the entry not loaded there's no Mind client, so import isn't offered."""
    hass.config_entries.async_update_entry(config_entry, options={CONF_FAVORITES: TWO_FAVORITES})
    result = await _menu(hass, config_entry)
    assert "import_channels" not in result["menu_options"]
    assert "edit_favorite" in result["menu_options"]


async def test_options_steps_guard_against_missing_favorites(
    hass: HomeAssistant, setup_integration
) -> None:
    """Edit and remove fall back to the start when the favorite they need isn't there.

    The menu only offers them when favorites exist and the flow keeps its own
    working list, so this is reachable only by calling the steps directly.
    """
    entry, _client = setup_integration
    hass.config_entries.async_update_entry(entry, options={CONF_FAVORITES: TWO_FAVORITES})
    result = await _menu(hass, entry)
    flow = hass.config_entries.options._progress[result["flow_id"]]

    flow._editing_id = "gone"
    assert (await flow.async_step_edit_favorite_details())["step_id"] == "init"

    flow._favorites = []
    assert (await flow.async_step_edit_favorite())["step_id"] == "add_favorite"
    assert (await flow.async_step_remove_favorite())["step_id"] == "add_favorite"


async def test_options_remove_nothing_keeps_favorites(
    hass: HomeAssistant, setup_integration
) -> None:
    """Submitting the remove form with nothing selected saves the list unchanged."""
    entry, _client = setup_integration
    hass.config_entries.async_update_entry(entry, options={CONF_FAVORITES: TWO_FAVORITES})
    result = await _menu(hass, entry, "remove_favorite")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"favorites": []}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_FAVORITES] == TWO_FAVORITES


async def test_options_add_another_step_without_input_shows_form(
    hass: HomeAssistant, setup_integration
) -> None:
    """Entered with no input, the add-another step shows its form instead of saving."""
    entry, _client = setup_integration
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "add_favorite"
    flow = hass.config_entries.options._progress[result["flow_id"]]
    result = await flow.async_step_add_another_favorite()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_another_favorite"


async def test_options_import_skips_repeats_and_mind_dropping(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Import adds each selected channel once, and aborts if Mind drops after the menu."""
    entry, _client, mind_client = setup_integration_with_mak
    mind_client.async_get_channels = AsyncMock(
        return_value=[
            MindChannel("7.1", "7-1", "KTBCDT"),
            MindChannel("36.1", "36-1", "KXANDT"),
        ]
    )
    result = await _menu(hass, entry, "import_channels")
    assert result["step_id"] == "import_channels"
    flow = hass.config_entries.options._progress[result["flow_id"]]
    # Called directly: the form's selector wouldn't pass a repeat or an unknown channel.
    result = await flow.async_step_import_channels({"channels": ["36.1", "36.1", "99.1"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [f.channel for f in parse_favorites(result["data"])] == ["36.1"]
    hass.config_entries.options.async_abort(flow.flow_id)

    # Mind disconnects while the import form is open: the selection still saves,
    # since it only needs the channels fetched when the form was shown.
    mind_client.async_get_channels.return_value = [MindChannel("7.1", "7-1", "KTBCDT")]
    result = await _menu(hass, entry, "import_channels")
    mind_client.connected = False
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"channels": ["7.1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "7.1" in [f.channel for f in parse_favorites(result["data"])]
    mind_client.connected = True
    await hass.async_block_till_done()

    # Mind disconnects between the menu and the import step.
    result = await _menu(hass, entry)
    assert "import_channels" in result["menu_options"]
    mind_client.connected = False
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "import_channels"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "mind_unavailable"


async def test_options_fetch_logos_without_mind_channels(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """A failed Mind channel lookup still lets the logo search run on names alone."""
    entry, _client, mind_client = setup_integration_with_mak
    hass.config_entries.async_update_entry(entry, options={CONF_FAVORITES: TWO_FAVORITES})
    await hass.async_block_till_done()
    mind_client.async_get_channels = AsyncMock(side_effect=TivoMindConnectionError("offline"))
    with patch(
        "custom_components.tivo.config_flow.async_find_logos", new=AsyncMock(return_value=[])
    ) as find:
        result = await _menu(hass, entry, "fetch_logos")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_logos_found"
    assert find.await_args.args[2] == {}
