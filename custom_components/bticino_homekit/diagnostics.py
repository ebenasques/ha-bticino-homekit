"""What the home hub asked for, without keys or pairing codes."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import HomeKitEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HomeKitEntry
) -> dict[str, Any]:
    """Return the options and the state of the recordings."""
    return {
        "options": {k: v for k, v in entry.options.items() if k != "doors"},
        "recording": entry.runtime_data.accessory.recording_report(),
    }
