"""Tests for the TiVo config flow (user, zeroconf, and reconfigure)."""

from __future__ import annotations

from ipaddress import ip_address
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, SOURCE_ZEROCONF
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo.client import TivoBusyError, TivoConnectionError
from custom_components.tivo.const import (
    CONF_MAK,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
)
from custom_components.tivo.mind_client import (
    TivoMindAuthError,
    TivoMindConnectionError,
    TivoMindUnsupportedError,
)

from .conftest import (
    MOCK_HOST,
    MOCK_MAK,
    MOCK_MODEL,
    MOCK_NAME,
    MOCK_PORT,
    MOCK_SW_VERSION,
    MOCK_TSN,
)

MOCK_DISCOVERY = ZeroconfServiceInfo(
    ip_address=ip_address(MOCK_HOST),
    ip_addresses=[ip_address(MOCK_HOST)],
    hostname="DVR-00A0.local.",
    name=f"{MOCK_NAME}._tivo-remote._tcp.local.",
    port=MOCK_PORT,
    type="_tivo-remote._tcp.local.",
    properties={
        "protocol": "tivo-remote",
        "path": "/",
        "swversion": MOCK_SW_VERSION,
        "platform": "tcd/Series4",
        "TSN": MOCK_TSN,
    },
)


# ── Manual user flow ───────────────────────────────────────────────────────────


async def test_user_flow_success(hass: HomeAssistant) -> None:
    """Manual setup validates port 31339 and creates a config entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ) as mock_validate,
        patch(
            "custom_components.tivo.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: f" {MOCK_HOST} ", CONF_PORT: DEFAULT_PORT, CONF_NAME: "Living Room TiVo"},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Living Room TiVo"
    assert result["data"] == {CONF_HOST: MOCK_HOST, CONF_PORT: DEFAULT_PORT}
    mock_validate.assert_awaited_once_with(MOCK_HOST, DEFAULT_PORT)


async def test_user_flow_errors_and_recovery(hass: HomeAssistant) -> None:
    """Connection errors show actionable form errors and allow retry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    for exc, expected_error in (
        (TivoBusyError("busy"), "device_busy"),
        (TivoConnectionError("refused"), "cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ):
        with patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(side_effect=exc),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_HOST: MOCK_HOST, CONF_PORT: DEFAULT_PORT, CONF_NAME: "TiVo"},
            )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": expected_error}

    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: MOCK_HOST, CONF_PORT: DEFAULT_PORT, CONF_NAME: "TiVo"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_duplicate_aborts(hass: HomeAssistant, config_entry) -> None:
    """Manual setup aborts if an entry already uses the same host and port."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST, CONF_PORT: MOCK_PORT, CONF_NAME: "Duplicate"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# ── Zeroconf discovery flow ────────────────────────────────────────────────────


async def test_zeroconf_discovery_and_confirm(hass: HomeAssistant) -> None:
    """Zeroconf extracts TSN, model, firmware, and box name, then validates on confirm."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=MOCK_DISCOVERY
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"]["model"] == MOCK_MODEL

    # First confirm fails busy -> shows form error.
    with patch(
        "custom_components.tivo.config_flow.validate_connection",
        new=AsyncMock(side_effect=TivoBusyError("busy")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_NAME: MOCK_NAME}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "device_busy"}

    # Retry succeeds -> creates entry with TSN unique_id and metadata.
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_NAME: MOCK_NAME}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == MOCK_NAME
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: MOCK_PORT,
        CONF_TSN: MOCK_TSN,
        CONF_MODEL: MOCK_MODEL,
        CONF_SW_VERSION: MOCK_SW_VERSION,
    }
    assert result["result"].unique_id == MOCK_TSN


async def test_zeroconf_minimal_advert_confirmed_with_mak(hass: HomeAssistant) -> None:
    """An advert with no platform or instance name falls back to defaults; a MAK is kept."""
    bare = ZeroconfServiceInfo(
        ip_address=ip_address(MOCK_HOST),
        ip_addresses=[ip_address(MOCK_HOST)],
        hostname="DVR-00A0.local.",
        name="._tivo-remote._tcp.local.",
        port=MOCK_PORT,
        type="_tivo-remote._tcp.local.",
        properties={"TSN": MOCK_TSN},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=bare
    )
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"]["model"] == "TiVo DVR"

    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_MAK: MOCK_MAK}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == DEFAULT_NAME
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: MOCK_PORT,
        CONF_TSN: MOCK_TSN,
        CONF_MAK: MOCK_MAK,
    }


async def test_zeroconf_updates_existing_ip_on_dhcp_change(
    hass: HomeAssistant, config_entry
) -> None:
    """Rediscovering a configured TSN at a new IP updates host and aborts."""
    moved = ZeroconfServiceInfo(
        ip_address=ip_address("192.168.42.99"),
        ip_addresses=[ip_address("192.168.42.99")],
        hostname="DVR-00A0.local.",
        name=f"{MOCK_NAME}._tivo-remote._tcp.local.",
        port=MOCK_PORT,
        type="_tivo-remote._tcp.local.",
        properties=dict(MOCK_DISCOVERY.properties),
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=moved
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert config_entry.data[CONF_HOST] == "192.168.42.99"


async def test_zeroconf_aborts_if_already_added_manually(hass: HomeAssistant) -> None:
    """Zeroconf does not prompt when a manual entry already exists for the same host."""
    manual = MockConfigEntry(
        domain=DOMAIN,
        title="TiVo",
        data={CONF_HOST: MOCK_HOST, CONF_PORT: MOCK_PORT},
        unique_id=f"{MOCK_HOST}:{MOCK_PORT}",
    )
    manual.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=MOCK_DISCOVERY
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# ── Reconfigure flow ───────────────────────────────────────────────────────────


async def test_reconfigure_new_ip(
    hass: HomeAssistant, setup_integration, caplog
) -> None:
    """Reconfiguring to a new IP validates the endpoint and reloads without deprecation warning."""
    entry, _client = setup_integration
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    # Bad new IP shows error.
    with patch(
        "custom_components.tivo.config_flow.validate_connection",
        new=AsyncMock(side_effect=TivoConnectionError("unreachable")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.42.200", CONF_PORT: MOCK_PORT, CONF_NAME: "Renamed TiVo"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Reachable new IP updates and reloads once via the entry's update listener.
    caplog.clear()
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ) as mock_validate,
        patch("custom_components.tivo.async_setup_entry", return_value=True) as mock_setup,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.42.200", CONF_PORT: MOCK_PORT, CONF_NAME: "Renamed TiVo"},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    mock_validate.assert_awaited_once_with("192.168.42.200", MOCK_PORT)
    mock_setup.assert_awaited_once()
    assert entry.data[CONF_HOST] == "192.168.42.200"
    assert entry.title == "Renamed TiVo"
    assert "has an update listener" not in caplog.text


async def test_manual_entry_reconfigure_allows_reusing_old_ip(
    hass: HomeAssistant, mock_tivo_client
) -> None:
    """Manual entries avoid mutable host:port unique_ids so old IPs can be reused after move."""
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
    ):
        created = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        created = await hass.config_entries.flow.async_configure(
            created["flow_id"],
            {CONF_HOST: MOCK_HOST, CONF_PORT: DEFAULT_PORT, CONF_NAME: "Manual TiVo"},
        )
        await hass.async_block_till_done()

    assert created["type"] is FlowResultType.CREATE_ENTRY
    entry = created["result"]
    assert entry.unique_id is None

    # Move the manual entry to a new IP via reconfigure.
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client) as mock_cls,
    ):
        reconf = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        reconf = await hass.config_entries.flow.async_configure(
            reconf["flow_id"],
            {CONF_HOST: "192.168.42.201", CONF_PORT: DEFAULT_PORT, CONF_NAME: "Manual TiVo"},
        )
        await hass.async_block_till_done()

    assert reconf["type"] is FlowResultType.ABORT
    assert reconf["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.42.201"
    mock_cls.assert_called_once_with("192.168.42.201", DEFAULT_PORT)

    # Adding another TiVo at the old IP is no longer blocked by a stale unique_id.
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
    ):
        second = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        second = await hass.config_entries.flow.async_configure(
            second["flow_id"],
            {CONF_HOST: MOCK_HOST, CONF_PORT: DEFAULT_PORT, CONF_NAME: "Second TiVo"},
        )
        await hass.async_block_till_done()

    assert second["type"] is FlowResultType.CREATE_ENTRY
    assert second["data"][CONF_HOST] == MOCK_HOST


async def test_reconfigure_same_endpoint_skips_self_probe(
    hass: HomeAssistant, setup_integration
) -> None:
    """Renaming with the same host/port skips probing our own active port-31339 slot."""
    entry, _client = setup_integration
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )

    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(side_effect=AssertionError("should not probe active slot")),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: MOCK_HOST, CONF_PORT: MOCK_PORT, CONF_NAME: "Premiere"},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.title == "Premiere"


async def test_reconfigure_collision_with_other_entry_aborts(
    hass: HomeAssistant, setup_integration
) -> None:
    """Reconfiguring to another entry's host/port aborts already_configured."""
    entry, _client = setup_integration
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Second TiVo",
        data={CONF_HOST: "192.168.42.90", CONF_PORT: MOCK_PORT},
        unique_id="other-tsn",
    )
    other.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.168.42.90", CONF_PORT: MOCK_PORT, CONF_NAME: MOCK_NAME},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"

async def test_user_flow_with_mak_validation_and_errors(hass: HomeAssistant) -> None:
    """Optional MAK validates against port 1502 and reports auth/connection errors."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    for exc, expected_field, expected_err in (
        (TivoMindAuthError("bad"), CONF_MAK, "invalid_mak"),
        (TivoMindConnectionError("timed out"), CONF_MAK, "mind_cannot_connect"),
        (TivoMindUnsupportedError("refused"), CONF_MAK, "mind_unsupported"),
        (RuntimeError("boom"), "base", "unknown"),
    ):
        with (
            patch(
                "custom_components.tivo.config_flow.validate_connection",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "custom_components.tivo.config_flow.validate_mind_connection",
                new=AsyncMock(side_effect=exc),
            ),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_HOST: MOCK_HOST,
                    CONF_PORT: DEFAULT_PORT,
                    CONF_NAME: "TiVo",
                    CONF_MAK: MOCK_MAK,
                },
            )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {expected_field: expected_err}

    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: MOCK_HOST,
                CONF_PORT: DEFAULT_PORT,
                CONF_NAME: "TiVo",
                CONF_MAK: f" {MOCK_MAK} ",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAK] == MOCK_MAK
    assert result["data"][CONF_TSN] == MOCK_TSN
    assert result["result"].unique_id == MOCK_TSN


async def test_manual_entry_with_mak_matches_zeroconf_by_tsn(hass: HomeAssistant) -> None:
    """A manual entry with a MAK gets the TSN as unique ID, so discovery follows IP changes."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: MOCK_HOST, CONF_PORT: MOCK_PORT, CONF_NAME: "TiVo", CONF_MAK: MOCK_MAK},
        )
        await hass.async_block_till_done()
    entry = result["result"]
    assert entry.unique_id == MOCK_TSN

    # The box moves to a new IP: Zeroconf updates the manual entry instead of offering it.
    moved = ZeroconfServiceInfo(
        ip_address=ip_address("192.168.42.99"),
        ip_addresses=[ip_address("192.168.42.99")],
        hostname="DVR-00A0.local.",
        name=f"{MOCK_NAME}._tivo-remote._tcp.local.",
        port=MOCK_PORT,
        type="_tivo-remote._tcp.local.",
        properties=dict(MOCK_DISCOVERY.properties),
    )
    with patch("custom_components.tivo.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=moved
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.168.42.99"

    # Adding the same box manually again, by any address, aborts on the TSN.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with (
        patch(
            "custom_components.tivo.config_flow.validate_connection",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "tivo.lan", CONF_PORT: MOCK_PORT, CONF_NAME: "TiVo", CONF_MAK: MOCK_MAK},
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_add_and_clear_mak(
    hass: HomeAssistant, setup_integration, mock_mind_client
) -> None:
    """Reconfigure can add a MAK and later clear it while preserving metadata."""
    entry, client = setup_integration
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )

    with (
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: MOCK_HOST,
                CONF_PORT: MOCK_PORT,
                CONF_NAME: MOCK_NAME,
                CONF_MAK: MOCK_MAK,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_MAK] == MOCK_MAK
    assert entry.data[CONF_TSN] == MOCK_TSN
    assert entry.runtime_data.mind_client is mock_mind_client

    # Clearing MAK removes CONF_MAK from entry.data and reloads without Mind client
    result2 = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    with patch("custom_components.tivo.TivoClient", return_value=client):
        result2 = await hass.config_entries.flow.async_configure(
            result2["flow_id"],
            {
                CONF_HOST: MOCK_HOST,
                CONF_PORT: MOCK_PORT,
                CONF_NAME: MOCK_NAME,
                CONF_MAK: "",
            },
        )
        await hass.async_block_till_done()

    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "reconfigure_successful"
    assert CONF_MAK not in entry.data
    assert entry.data[CONF_TSN] == MOCK_TSN
    assert entry.runtime_data.mind_client is None


async def test_reauth_flow_updates_or_clears_mak(
    hass: HomeAssistant, setup_integration_with_mak, caplog
) -> None:
    """Reauth flow validates a new MAK or clears it when submitted blank."""
    entry, client, mind_client = setup_integration_with_mak
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    flow_id = flows[0]["flow_id"]
    assert flows[0]["step_id"] == "reauth_confirm"

    # Bad MAK shows form error.
    with patch(
        "custom_components.tivo.config_flow.validate_mind_connection",
        new=AsyncMock(side_effect=TivoMindAuthError("rejected")),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_MAK: "0000000000"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MAK: "invalid_mak"}

    # Valid MAK updates entry and reloads cleanly without deprecation warning.
    caplog.clear()
    with (
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mind_client),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_MAK: "9876543210"}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_MAK] == "9876543210"
    assert "has an update listener" not in caplog.text

    # Reauth with blank MAK clears CONF_MAK and falls back to port 31339 only.
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flows2 = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows2) == 1

    with patch("custom_components.tivo.TivoClient", return_value=client):
        result2 = await hass.config_entries.flow.async_configure(
            flows2[0]["flow_id"], {CONF_MAK: ""}
        )
        await hass.async_block_till_done()

    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "reauth_successful"
    assert CONF_MAK not in entry.data
    assert entry.runtime_data.mind_client is None


async def test_reauth_with_unchanged_mak_still_reloads_once(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Re-entering the same MAK restarts the stopped Mind client (review finding 16)."""
    entry, client, mind_client = setup_integration_with_mak
    starts_before = mind_client.start.await_count

    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flow_id = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["flow_id"]

    with (
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mind_client),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_MAK: entry.data[CONF_MAK]}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # Exactly one reload: not zero (unchanged data skips listeners), not two.
    assert mind_client.start.await_count == starts_before + 1

    # A changed MAK reloads once too, via the update listener alone.
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flow_id = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["flow_id"]
    with (
        patch(
            "custom_components.tivo.config_flow.validate_mind_connection",
            new=AsyncMock(return_value=f"tsn:{MOCK_TSN}"),
        ),
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mind_client),
    ):
        await hass.config_entries.flow.async_configure(flow_id, {CONF_MAK: "9876543210"})
        await hass.async_block_till_done()

    assert entry.data[CONF_MAK] == "9876543210"
    assert mind_client.start.await_count == starts_before + 2
