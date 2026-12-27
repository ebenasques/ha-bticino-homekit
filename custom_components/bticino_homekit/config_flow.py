"""Set-up pages."""

from __future__ import annotations

import socket
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
import voluptuous as vol

from .const import (
    ANSWER_ON_OPEN,
    ANSWER_ON_TALK,
    BTICINO_DOMAIN,
    CONF_ANSWER,
    CONF_BTICINO_ENTRY,
    CONF_DOORS,
    CONF_RECORD,
    CONF_TALK_GAIN,
    DOMAIN,
    FIRST_PORT,
    RECORD_CONVERT,
    RECORD_COPY,
    RECORD_OFF,
)
from .station import find_camera, find_doors


def _options(hass: HomeAssistant, bticino_id: str, current: dict[str, Any]) -> dict[Any, Any]:
    """Fields that can be changed later; no door is chosen for the user."""
    doors = find_doors(hass, bticino_id)
    fields: dict[Any, Any] = {}
    if doors:
        chosen = [door for door in current.get(CONF_DOORS, []) if door in doors]
        fields[vol.Optional(CONF_DOORS, default=chosen)] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=door, label=name)
                    for door, name in doors.items()
                ],
                multiple=True,
            )
        )
    fields[
        vol.Required(CONF_ANSWER, default=current.get(CONF_ANSWER, ANSWER_ON_TALK))
    ] = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[ANSWER_ON_TALK, ANSWER_ON_OPEN], translation_key=CONF_ANSWER
        )
    )
    fields[
        vol.Required(CONF_TALK_GAIN, default=current.get(CONF_TALK_GAIN, 1.0))
    ] = selector.NumberSelector(
        selector.NumberSelectorConfig(min=0.2, max=4, step=0.1)
    )
    fields[
        vol.Required(CONF_RECORD, default=current.get(CONF_RECORD, RECORD_OFF))
    ] = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[RECORD_OFF, RECORD_COPY, RECORD_CONVERT], translation_key=CONF_RECORD
        )
    )
    return fields


def _free_port(taken: set[int]) -> int:
    """Return a port that nothing uses now. Runs in the executor."""
    for port in range(FIRST_PORT, FIRST_PORT + 100):
        if port in taken:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("", port))
            except OSError:
                continue
            return port
    raise OSError("no free port")


class BticinoHomeKitFlow(ConfigFlow, domain=DOMAIN):
    """First set-up."""

    VERSION = 1

    def __init__(self) -> None:
        """No station chosen yet."""
        self._bticino_id = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the door station."""
        used = {
            entry.data[CONF_BTICINO_ENTRY] for entry in self._async_current_entries()
        }
        stations = {
            entry.entry_id: entry.title
            for entry in self.hass.config_entries.async_entries(BTICINO_DOMAIN)
            if entry.entry_id not in used and find_camera(self.hass, entry.entry_id)
        }
        if not stations:
            return self.async_abort(reason="already_configured" if used else "no_station")
        if user_input is None and len(stations) == 1:
            user_input = {CONF_BTICINO_ENTRY: next(iter(stations))}
        if user_input is not None:
            self._bticino_id = user_input[CONF_BTICINO_ENTRY]
            await self.async_set_unique_id(self._bticino_id)
            self._abort_if_unique_id_configured()
            return await self.async_step_settings()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_BTICINO_ENTRY): vol.In(stations)}),
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose name, doors and how to answer."""
        if user_input is not None:
            taken = {
                entry.data[CONF_PORT] for entry in self._async_current_entries()
            }
            try:
                port = await self.hass.async_add_executor_job(_free_port, taken)
            except OSError:
                return self.async_abort(reason="no_port")
            name = user_input.pop(CONF_NAME).strip() or "Doorbell"
            return self.async_create_entry(
                title=name,
                data={
                    CONF_BTICINO_ENTRY: self._bticino_id,
                    CONF_NAME: name,
                    CONF_PORT: port,
                },
                options=user_input,
            )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME, default="Doorbell"): selector.TextSelector(),
                    **_options(self.hass, self._bticino_id, {}),
                }
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Settings that can be changed later."""
        return OptionsFlow()


class OptionsFlow(OptionsFlowWithReload):
    """Change doors and how to answer."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The only page."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        entry = self.config_entry
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                _options(self.hass, entry.data[CONF_BTICINO_ENTRY], dict(entry.options))
            ),
        )
