"""Config flow for the TiVo integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class TivoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TiVo."""

    VERSION = 1
