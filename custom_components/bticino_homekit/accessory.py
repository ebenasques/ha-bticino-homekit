"""The HomeKit accessory: doorbell, camera with two-way sound and door locks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from pathlib import Path
import struct
from typing import Any, Protocol
from uuid import UUID

from pyhap import tlv
from pyhap.camera import (
    SETUP_ADDR_INFO,
    SETUP_TYPES,
    VIDEO_CODEC_PARAM_LEVEL_TYPES,
    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES,
    Camera,
)
from pyhap.const import CATEGORY_VIDEO_DOOR_BELL

from .audio import CodecFactory, PyAvOpus
from .stream import LiveStream, Station, StreamOptions, open_port

_LOGGER = logging.getLogger(__name__)

SECURED = 1
UNSECURED = 0
RELOCK_SECONDS = 5
SETUP_TIMEOUT = 30
STREAM_COUNT = 2
RESOLUTIONS = [
    [1280, 720, 30],
    [1024, 768, 30],
    [960, 540, 30],
    [640, 480, 30],
    [640, 360, 30],
    [480, 360, 30],
    [480, 270, 30],
    [320, 240, 30],
    [320, 240, 15],
    [320, 180, 30],
]
PLACEHOLDER = Path(__file__).parent / "placeholder.jpg"


class DoorStation(Station, Protocol):
    """The station as the accessory sees it."""

    async def snapshot(self, width: int, height: int) -> bytes | None:
        """Return the latest JPEG picture."""


class Doorbell(Camera):  # type: ignore[misc]
    """A video doorbell that is an accessory of its own."""

    category = CATEGORY_VIDEO_DOOR_BELL

    def __init__(
        self,
        driver: Any,
        name: str,
        station: DoorStation,
        options: StreamOptions,
        address: str,
        doors: list[tuple[str, Callable[[], Awaitable[None]]]],
        codec_factory: CodecFactory = PyAvOpus,
    ) -> None:
        """Add the services; their order must stay the same between versions."""
        super().__init__(
            {
                "video": {
                    "codec": {
                        "profiles": list(VIDEO_CODEC_PARAM_PROFILE_ID_TYPES.values()),
                        "levels": list(VIDEO_CODEC_PARAM_LEVEL_TYPES.values()),
                    },
                    "resolutions": RESOLUTIONS,
                },
                "audio": {"codecs": [{"type": "OPUS", "samplerate": 16}]},
                "address": address,
                "srtp": True,
                "stream_count": STREAM_COUNT,
            },
            driver,
            name,
        )
        self._station = station
        self._options = options
        self._codec_factory = codec_factory
        self._placeholder: bytes | None = None
        self._last_door_order: dict[int, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task[None]] = set()

        # Tells the Home app to offer the microphone button.
        self.add_preload_service("Speaker").configure_char("Mute", value=False)
        bell = self.add_preload_service("Doorbell")
        self._ring_char = bell.configure_char("ProgrammableSwitchEvent", value=0)
        self.set_primary_service(bell)

        self._locks: list[tuple[Any, Any]] = []
        for index, (door_name, open_door) in enumerate(doors):
            lock = self.add_preload_service(
                "LockMechanism", chars=["Name"], unique_id=f"door{index}"
            )
            lock.configure_char("Name", value=door_name)
            current = lock.configure_char("LockCurrentState", value=SECURED)
            target = lock.configure_char("LockTargetState", value=SECURED)
            target.setter_callback = self._lock_setter(index, open_door)
            self._locks.append((current, target))

    def setup_message(self) -> None:
        """The pairing code is shown by Home Assistant, not on the console."""

    # ------------------------------------------------------------------- bell
    def ring(self) -> None:
        """Someone pressed the bell."""
        self._ring_char.set_value(0)

    # ------------------------------------------------------------------- door
    def _lock_setter(
        self, index: int, open_door: Callable[[], Awaitable[None]]
    ) -> Callable[[int], None]:
        def set_target(value: int) -> None:
            if value != UNSECURED:
                self._show_locked(index)
            elif index not in self._last_door_order:
                # Block a second order until the door shows as locked again.
                self._last_door_order[index] = self._later(index)
                self._spawn(self._open(index, open_door))

        return set_target

    def _later(self, index: int) -> asyncio.TimerHandle:
        return asyncio.get_running_loop().call_later(
            RELOCK_SECONDS, self._show_locked, index
        )

    async def _open(self, index: int, open_door: Callable[[], Awaitable[None]]) -> None:
        """Send the order exactly once: a door may have opened despite an error."""
        try:
            await open_door()
        except Exception as err:  # noqa: BLE001 - whatever the service raises
            _LOGGER.error("The door order failed, it is not repeated: %s", err)
            self._show_locked(index)
            return
        if index in self._last_door_order:
            self._last_door_order[index].cancel()
        self._last_door_order[index] = self._later(index)
        self._locks[index][0].set_value(UNSECURED)

    def _show_locked(self, index: int) -> None:
        if handle := self._last_door_order.pop(index, None):
            handle.cancel()
        current, target = self._locks[index]
        target.set_value(SECURED)
        current.set_value(SECURED)

    # ---------------------------------------------------------------- picture
    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        """Return a still picture; never switches the camera on."""
        width = int(image_size.get("image-width", 640))
        height = int(image_size.get("image-height", 360))
        try:
            image = await self._station.snapshot(width, height)
        except Exception as err:  # noqa: BLE001 - whatever the camera raises
            _LOGGER.debug("No picture: %s", err)
            image = None
        if image and image.startswith(b"\xff\xd8"):
            return image
        if self._placeholder is None:
            self._placeholder = await asyncio.get_running_loop().run_in_executor(
                None, PLACEHOLDER.read_bytes
            )
        return self._placeholder

    # -------------------------------------------------------------- live view
    def set_endpoints(self, value: str, stream_idx: int | None = None) -> None:
        """Answer with ports of our own, where the iPhone sends its sound."""
        super().set_endpoints(value, stream_idx)
        request = tlv.decode(value, from_base64=True)
        session_id = UUID(bytes=request[SETUP_TYPES["SESSION_ID"]])
        session = self.sessions[session_id]
        self._forget_unused(session["stream_idx"], session_id)

        ipv6 = ":" in session["address"]
        video = open_port(ipv6)
        try:
            audio = open_port(ipv6)
        except OSError:
            video.close()
            raise
        session["sockets"] = (video, audio)
        session["setup_timer"] = asyncio.get_running_loop().call_later(
            SETUP_TIMEOUT, self._discard, session_id
        )

        char = self._management[session["stream_idx"]].get_characteristic(
            "SetupEndpoints"
        )
        reply = tlv.decode(char.value, from_base64=True)
        address = tlv.decode(reply[SETUP_TYPES["ADDRESS"]])
        for key, sock in (("VIDEO_RTP_PORT", video), ("AUDIO_RTP_PORT", audio)):
            address[SETUP_ADDR_INFO[key]] = struct.pack("<H", sock.getsockname()[1])
        reply[SETUP_TYPES["ADDRESS"]] = _encode(address)
        char.set_value(tlv.encode(*_flat(reply), to_base64=True))

    def _forget_unused(self, stream_idx: int, keep: UUID) -> None:
        for session_id, session in list(self.sessions.items()):
            if (
                session_id != keep
                and session["stream_idx"] == stream_idx
                and "live" not in session
            ):
                self._discard(session_id)

    def _discard(self, session_id: UUID) -> None:
        """Forget endpoints that no stream used."""
        session = self.sessions.get(session_id)
        if session is None or "live" in session:
            return
        del self.sessions[session_id]
        _release(session)

    async def start_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Start one live view."""
        sockets = session_info.pop("sockets", None)
        if sockets is None:
            return False
        session_info.pop("setup_timer").cancel()
        session_id = session_info["id"]
        try:
            live = LiveStream(
                self._station,
                self._options,
                stream_config,
                *sockets,
                codec_factory=self._codec_factory,
                on_end=lambda: self._spawn(self._ended(session_id)),
            )
        except Exception:
            _LOGGER.exception("Could not start the live view")
            for sock in sockets:
                sock.close()
            return False
        session_info["live"] = live
        live.start()
        return True

    async def reconfigure_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Keep the picture as it is: the station has one quality."""
        return True

    async def stop_stream(self, session_info: dict[str, Any]) -> None:
        """Stop one live view."""
        live: LiveStream | None = session_info.pop("live", None)
        if live is None:
            _release(session_info)
            return
        shared = any(
            other.our_call == live.our_call
            for session in self.sessions.values()
            if (other := session.get("live")) is not None
        )
        await live.stop(keep_call=shared and live.our_call is not None)

    async def _ended(self, session_id: UUID) -> None:
        """The station ended the view."""
        session = self.sessions.pop(session_id, None)
        if session is None:
            return
        await self.stop_stream(session)
        self.set_streaming_available(session["stream_idx"])

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """Close every live view."""
        for index in list(self._last_door_order):
            self._show_locked(index)
        for session_id in list(self.sessions):
            session = self.sessions.pop(session_id)
            await self.stop_stream(session)
        await super().stop()


def _release(session: dict[str, Any]) -> None:
    if timer := session.pop("setup_timer", None):
        timer.cancel()
    for sock in session.pop("sockets", ()):
        sock.close()


def _flat(values: dict[bytes, bytes]) -> list[bytes]:
    return [item for pair in values.items() for item in pair]


def _encode(values: dict[bytes, bytes]) -> bytes:
    return bytes(tlv.encode(*_flat(values)))


__all__ = ["Doorbell"]
