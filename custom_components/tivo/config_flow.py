"""Config flow for the TiVo integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .client import TivoBusyError, TivoConnectionError, validate_connection
from .const import (
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    PLATFORM_MODELS,
)

_LOGGER = logging.getLogger(__name__)

_PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


def _user_schema(
    *,
    host: str = "",
    port: int = DEFAULT_PORT,
    name: str = DEFAULT_NAME,
) -> vol.Schema:
    """Build the manual setup / reconfigure form schema."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Optional(CONF_PORT, default=port): _PORT_VALIDATOR,
            vol.Optional(CONF_NAME, default=name): str,
        }
    )


def _endpoint_unique_id(host: str, port: int) -> str:
    """Fallback unique_id for manually added entries without a TSN."""
    return f"{host.strip().lower()}:{port}"


def _friendly_model(raw_platform: str | None) -> str | None:
    """Map an mDNS platform string (e.g. 'tcd/Series4') to a readable model name."""
    if not raw_platform:
        return None
    return PLATFORM_MODELS.get(raw_platform, raw_platform)


class TivoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TiVo."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}

    async def _async_validate_endpoint(
        self, host: str, port: int
    ) -> dict[str, str]:
        """Probe port 31339 and return a form errors dict (empty on success)."""
        try:
            await validate_connection(host, port)
        except TivoBusyError:
            return {"base": "device_busy"}
        except TivoConnectionError:
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error connecting to TiVo at %s:%s", host, port)
            return {"base": "unknown"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup by host and port."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            name = user_input.get(CONF_NAME, "").strip() or DEFAULT_NAME

            self._async_abort_entries_match({CONF_HOST: host, CONF_PORT: port})
            errors = await self._async_validate_endpoint(host, port)
            if not errors:
                await self.async_set_unique_id(_endpoint_unique_id(host, port))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=name,
                    data={CONF_HOST: host, CONF_PORT: port},
                )

            return self.async_show_form(
                step_id="user",
                data_schema=_user_schema(host=host, port=port, name=name),
                errors=errors,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle Zeroconf discovery of _tivo-remote._tcp.local."""
        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT
        props = discovery_info.properties or {}

        tsn = str(props.get("TSN") or props.get("tsn") or "").strip() or None
        raw_platform = str(props.get("platform") or "").strip() or None
        model = _friendly_model(raw_platform)
        sw_version = str(props.get("swversion") or "").strip() or None

        suffix = f".{discovery_info.type}"
        raw_name = discovery_info.name
        name = raw_name.removesuffix(suffix).strip() if raw_name else ""
        if not name:
            name = DEFAULT_NAME

        data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
        if tsn:
            data[CONF_TSN] = tsn
        if model:
            data[CONF_MODEL] = model
        if sw_version:
            data[CONF_SW_VERSION] = sw_version

        unique_id = tsn or _endpoint_unique_id(host, port)
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured(updates=data)

        # Avoid prompting for a box that was already added manually without a TSN.
        self._async_abort_entries_match({CONF_HOST: host, CONF_PORT: port})

        self._discovered = {"name": name, "data": data}
        self.context["title_placeholders"] = {"name": name, "host": host}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a Zeroconf-discovered TiVo."""
        errors: dict[str, str] = {}
        data: dict[str, Any] = self._discovered["data"]
        default_name: str = self._discovered["name"]
        host: str = data[CONF_HOST]
        port: int = data[CONF_PORT]

        if user_input is not None:
            name = user_input.get(CONF_NAME, "").strip() or default_name
            errors = await self._async_validate_endpoint(host, port)
            if not errors:
                return self.async_create_entry(title=name, data=data)
            default_name = name

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_NAME, default=default_name): str}),
            description_placeholders={
                "name": default_name,
                "host": host,
                "port": str(port),
                "model": data.get(CONF_MODEL) or "TiVo DVR",
            },
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update host, port, or name without losing favorites or entity history."""
        entry = self._get_reconfigure_entry()
        current_host: str = entry.data[CONF_HOST]
        current_port: int = entry.data.get(CONF_PORT, DEFAULT_PORT)
        current_name: str = entry.title
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            name = user_input.get(CONF_NAME, "").strip() or current_name

            for other in self._async_current_entries():
                if (
                    other.entry_id != entry.entry_id
                    and other.data.get(CONF_HOST) == host
                    and other.data.get(CONF_PORT, DEFAULT_PORT) == port
                ):
                    return self.async_abort(reason="already_configured")

            # Do not probe our own active port-31339 slot (single-client box would
            # reject the second socket with immediate EOF).
            same_endpoint = host == current_host and port == current_port
            already_connected = (
                entry.state is ConfigEntryState.LOADED
                and entry.runtime_data.client.connected
            )
            if not (same_endpoint and already_connected):
                errors = await self._async_validate_endpoint(host, port)

            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    title=name,
                    data_updates={CONF_HOST: host, CONF_PORT: port},
                )

            return self.async_show_form(
                step_id="reconfigure",
                data_schema=_user_schema(host=host, port=port, name=name),
                errors=errors,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_user_schema(
                host=current_host, port=current_port, name=current_name
            ),
            errors=errors,
        )
