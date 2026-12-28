"""The door station, reached only through the BTicino integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import time
from typing import Any

from homeassistant.components.camera import async_get_image, async_get_stream_source
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import BTICINO_DOMAIN, BTICINO_EVENT, RECORDER_PATH, STATION_PORT
from .stream import Call

CAMERA_SUFFIX = "_doorbell_camera"
RING_SECONDS = 120  # forget an unanswered call whose end was never reported
FRESH_RING = 15


def find_camera(hass: HomeAssistant, entry_id: str) -> str | None:
    """Return the camera of the station itself, not one of a single outdoor unit."""
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id):
        if (
            entity.domain == "camera"
            and entity.unique_id.endswith(CAMERA_SUFFIX)
            and "_unit_" not in entity.unique_id
        ):
            return entity.entity_id
    return None


def find_doors(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """Return the door buttons: registry id and name."""
    return {
        entity.id: entity.name or entity.original_name or entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if entity.domain == "button"
        and entity.unique_id.endswith("_door")
        and "_unit_" in entity.unique_id
    }


class HaStation:
    """Follows the calls and passes orders on."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, camera: str, on_ring: Callable[[], None]
    ) -> None:
        """Remember what to follow; listen() starts it."""
        self._hass = hass
        self._entry_id = entry_id
        self._camera = camera
        self._on_ring = on_ring
        self._call: Call | None = None
        self._ring_at = 0.0
        self._recorder_path = RECORDER_PATH
        self._old_image: asyncio.Task[bytes | None] | None = None

    @callback
    def listen(self) -> Callable[[], None]:
        """Follow the events; returns the function that stops it."""
        return self._hass.bus.async_listen(BTICINO_EVENT, self._event)

    @callback
    def _event(self, event: Event[Any]) -> None:
        data = event.data
        if data.get("entry_id") != self._entry_id:
            return
        kind = data.get("event_type")
        call_id = data.get("call_id") or ""
        if kind == "doorbell_pressed":
            if self._call is None or self._call.call_id != call_id:
                self._call = Call(call_id)
            self._ring_at = time.monotonic()
            path = data.get("recorder_stream_path")
            if isinstance(path, str) and path.startswith("/"):
                self._recorder_path = path
            # The new picture is taken seconds later, so this is the last visitor's.
            self._old_image = self._hass.async_create_task(self._image())
            self._on_ring()
        elif kind == "call_answered":
            if self._call is not None and self._call.call_id == call_id:
                self._call.answered = True
        elif kind == "call_ended":
            if self._call is not None and call_id in ("", self._call.call_id):
                self._call = None
        elif kind == "agent_restarted":
            self._call = None

    @property
    def call(self) -> Call | None:
        """The current doorbell call."""
        call = self._call
        if (
            call is not None
            and not call.answered
            and time.monotonic() - self._ring_at > RING_SECONDS
        ):
            self._call = call = None
        return call

    async def stream_source(self) -> str:
        """Switch the camera on when needed and return the RTSP URL."""
        url = await async_get_stream_source(self._hass, self._camera)
        if not url:
            raise HomeAssistantError("the door station gave no video address")
        return url

    def recorder_source(self) -> str:
        """Return the RTSP URL for recorders; it only works during a call."""
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        settings = {**entry.data, **entry.options} if entry is not None else {}
        host = str(settings.get("agent_host") or "").strip()
        if not host:
            raise HomeAssistantError("the door station has no address")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"rtsp://{host}:{STATION_PORT}{self._recorder_path}"

    async def answer(self, call_id: str) -> None:
        """Answer the call."""
        await self._order("answer_call", call_id)
        if self._call is not None and self._call.call_id == call_id:
            self._call.answered = True

    async def hang_up(self, call_id: str) -> None:
        """Hang up the call."""
        await self._order("hangup_call", call_id)

    async def _order(self, service: str, call_id: str) -> None:
        data = {"entity_id": self._camera}
        if call_id:
            data["call_id"] = call_id
        await self._hass.services.async_call(BTICINO_DOMAIN, service, data, blocking=True)

    async def _image(self) -> bytes | None:
        try:
            image = await async_get_image(self._hass, self._camera, timeout=5)
        except HomeAssistantError:
            return None
        return image.content

    async def snapshot(self, width: int, height: int) -> bytes | None:
        """Return the latest picture; None while it is still the last visitor's."""
        if (
            self._old_image is not None
            and time.monotonic() - self._ring_at < FRESH_RING
            and await self._image() == await self._old_image
        ):
            return None
        return await self._image()

    async def open_door(self, registry_id: str) -> None:
        """Press a door button once."""
        entity = er.async_get(self._hass).async_get(registry_id)
        state = self._hass.states.get(entity.entity_id) if entity is not None else None
        # Home Assistant skips unavailable buttons without an error.
        if entity is None or state is None or state.state == STATE_UNAVAILABLE:
            raise HomeAssistantError("the door button is not available")
        await self._hass.services.async_call(
            "button", "press", {"entity_id": entity.entity_id}, blocking=True
        )
