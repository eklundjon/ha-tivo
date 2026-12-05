"""Tests for TiVo config-entry diagnostics and redaction."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, patch

from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant

from custom_components.tivo.const import CONF_MAK, CONF_MODEL, CONF_SW_VERSION, CONF_TSN
from custom_components.tivo.diagnostics import async_get_config_entry_diagnostics

from .conftest import (
    MOCK_HOST,
    MOCK_MAK,
    MOCK_MODEL,
    MOCK_PORT,
    MOCK_SW_VERSION,
    MOCK_TSN,
)


async def test_diagnostics_redacts_sensitive_fields(
    hass: HomeAssistant, setup_integration
) -> None:
    """Diagnostics redact host, TSN, and unique_id while keeping protocol state."""
    entry, _client = setup_integration

    probe = AsyncMock(return_value="refused")
    with patch("custom_components.tivo.diagnostics.probe_mind_port", probe):
        result = await async_get_config_entry_diagnostics(hass, entry)

    # Without a MAK, port 1502 is probed with a bare handshake.
    assert probe.await_args.args[1] == MOCK_HOST
    assert result["capabilities"] == {
        "model": MOCK_MODEL,
        "sw_version": MOCK_SW_VERSION,
        "remote_port_connected": True,
        "mak_configured": False,
        "mind_port": "refused",
    }

    assert result["entry"]["unique_id"] == REDACTED
    assert result["entry"]["data"][CONF_HOST] == REDACTED
    assert result["entry"]["data"][CONF_TSN] == REDACTED
    assert result["entry"]["data"][CONF_PORT] == MOCK_PORT
    assert result["entry"]["data"][CONF_MODEL] == MOCK_MODEL
    assert result["entry"]["data"][CONF_SW_VERSION] == MOCK_SW_VERSION

    assert result["state"]["connected"] is True
    assert result["state"]["channel"] == "7.1"
    assert result["state"]["reason"] == "LOCAL"
    assert result["recent_traffic"] == ["<<< CH_STATUS 0007 0001 LOCAL"]

    # Confirm raw sensitive strings do not leak anywhere in the payload.
    serialized = str(result)
    assert MOCK_HOST not in serialized
    assert MOCK_TSN not in serialized
    assert result["mind_state"] is None


async def test_diagnostics_redacts_mak_and_mind_body_id(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Diagnostics redact MAK and Mind body_id while keeping Mind enrichment state."""
    entry, _client, mind_client = setup_integration_with_mak
    mind_client.state = replace(
        mind_client.state, schema_version=17, max_mind_version=25
    )

    probe = AsyncMock()
    with patch("custom_components.tivo.diagnostics.probe_mind_port", probe):
        result = await async_get_config_entry_diagnostics(hass, entry)

    # With a MAK, the Mind client already knows; nothing extra is sent to the box.
    probe.assert_not_awaited()
    caps = result["capabilities"]
    assert caps["mak_configured"] is True
    assert caps["mind_port"] == "connected"
    assert caps["mind_sw_version"] == MOCK_SW_VERSION
    assert caps["mind_schema"] == 17
    assert caps["max_mind_version"] == 25

    assert result["entry"]["data"][CONF_MAK] == REDACTED
    assert result["mind_state"]["connected"] is True
    assert result["mind_state"]["body_id"] == REDACTED
    assert result["mind_state"]["playback_type"] == "liveCache"

    serialized = str(result)
    assert MOCK_MAK not in serialized
    assert MOCK_TSN not in serialized
    assert MOCK_HOST not in serialized


async def test_diagnostics_reports_mind_failure(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """A disconnected Mind client reports its last failure, or not_connected."""
    entry, _client, mind_client = setup_integration_with_mak

    mind_client.state = replace(mind_client.state, connected=False, last_error="timeout")
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["capabilities"]["mind_port"] == "timeout"

    mind_client.state = replace(mind_client.state, last_error=None)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["capabilities"]["mind_port"] == "not_connected"
