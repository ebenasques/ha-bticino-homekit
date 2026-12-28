"""The HomeKit accessory: doorbell, camera with two-way sound and door locks."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
import logging
import math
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
from pyhap.hds_recording import RecordingPacket
from pyhap.hksv_recording import EventTrigger, VideoAttributes

from .audio import CodecFactory, PyAvOpus
from .const import RECORD_CONVERT, RECORD_OFF
from .recording import LONGEST, CallSource, Tap, first_picture, record
from .stream import LiveStream, Station, StreamOptions, open_port

_LOGGER = logging.getLogger(__name__)

SECURED = 1
UNSECURED = 0
RELOCK_SECONDS = 5
SETUP_TIMEOUT = 30
PICTURE_WAIT = 2.5  # seconds after the ring; the notification may be waiting
RING_NOTES = 30  # seconds after a ring in which picture requests are noted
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
# The sizes home hubs are known to choose. Unconverted video keeps its own size.
RECORD_SIZES = [
    (1920, 1080, 30),
    (1280, 720, 30),
    (1600, 1200, 30),
    (1440, 1080, 30),
    (1280, 960, 30),
    (1024, 768, 30),
]
RECORD_SIZES_CONVERT = [(1280, 720, 24), (1024, 768, 24)]
PLACEHOLDER = Path(__file__).parent / "placeholder.jpg"


class DoorStation(Station, CallSource, Protocol):
    """The station as the accessory sees it."""

    async def snapshot(self, width: int, height: int) -> bytes | None:
        """Return the latest JPEG picture; None if it is from before the ring."""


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
        record_mode: str = RECORD_OFF,
        ffmpeg: str = "ffmpeg",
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

        self._tap = Tap()
        self._record_mode = record_mode
        self._ffmpeg = ffmpeg
        self._motion: asyncio.Task[None] | None = None
        self._picture: asyncio.Task[bytes | None] | None = None
        self._ring_at = -math.inf
        self._events: deque[str] = deque(maxlen=40)
        if record_mode != RECORD_OFF:
            # Last, so that every other service keeps its number and the Home
            # app keeps its settings when recording is switched on or off.
            self._setup_recording_management({"recording_audio": False})

    def setup_message(self) -> None:
        """The pairing code is shown by Home Assistant, not on the console."""

    # ------------------------------------------------------------------- bell
    def ring(self) -> None:
        """Someone pressed the bell."""
        self._ring_char.set_value(0)
        self._ring_at = asyncio.get_running_loop().time()
        if self.homekit_camera_active and (
            self._picture is None or self._picture.done()
        ):
            self._picture = asyncio.get_running_loop().create_task(
                self._first_picture()
            )
        if (
            self._record_mode != RECORD_OFF
            and self.homekit_camera_active
            and (self._motion is None or self._motion.done())
        ):
            self._motion = self._spawn(self._show_motion())

    # -------------------------------------------------------------- recording
    def _default_recording_configs(self, options: dict[str, Any]) -> tuple[Any, Any, Any]:
        """Offer what a home hub can choose from."""
        general, video, audio = super()._default_recording_configs({})
        general.prebuffer_length_ms = 0  # the camera is off until someone rings
        general.event_triggers = EventTrigger.MOTION | EventTrigger.DOORBELL
        converts = self._record_mode == RECORD_CONVERT
        video[0].attributes = [
            VideoAttributes(*size)
            for size in (RECORD_SIZES_CONVERT if converts else RECORD_SIZES)
        ]
        return general, video, audio

    async def _show_motion(self) -> None:
        """The hub records while there is motion: here, during the call."""
        self._note("ring: motion on")
        self.set_motion_detected(True)
        try:
            end = asyncio.get_running_loop().time() + LONGEST
            while self._station.call and asyncio.get_running_loop().time() < end:
                await asyncio.sleep(0.5)
        finally:
            self.set_motion_detected(False)
            self._note("call over: motion off")

    async def handle_recording_stream(
        self, stream_id: int
    ) -> AsyncGenerator[RecordingPacket]:
        """Send the call to the home hub."""
        selected = self.selected_recording_configuration
        if selected is None:
            return
        self._note(f"hub asks for recording {stream_id}, call: {self._station.call}")
        sent = size = 0
        end = "stopped by the hub"
        packets = record(
            self._station,
            self._tap,
            self._ffmpeg,
            self._record_mode,
            selected,
            sound=self.recording_audio_active,
        )
        try:
            async for packet in packets:
                sent += 1
                size += len(packet.data)
                if packet.is_last:  # the library does not ask for more
                    end = "complete"
                yield packet
        finally:
            self._note(f"recording {stream_id} {end}: {sent} parts, {size} bytes")
            await packets.aclose()

    def _recording_open_gate(self, manager: Any) -> Any:
        """Note why a recording is refused."""
        reason = super()._recording_open_gate(manager)
        if reason is not None:
            self._note(f"recording refused: {reason!r}")
        return reason

    def recording_configuration_selected(self, configuration: Any) -> None:
        """Note that the hub chose a format."""
        self._note("hub chose a format")

    def recording_state_changed(self) -> None:
        """Note that the Home app changed a setting."""
        self._note(f"settings changed, recording: {self.recording_active}")

    def _note(self, text: str) -> None:
        self._events.append(f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S} {text}")
        _LOGGER.debug("Recording: %s", text)

    def recording_report(self) -> dict[str, Any]:
        """Return what happened with recordings; holds no keys."""
        selected = self.selected_recording_configuration
        return {
            "mode": self._record_mode,
            "active": self.recording_active,
            "sound": self.recording_audio_active,
            "camera_on": self.homekit_camera_active,
            "format": asdict(selected) if selected else None,
            "listening": self.recording_transport_port is not None,
            "connections": self.recording_connection_count,
            "events": list(self._events),
        }

    def homekit_camera_active_changed(self, active: bool) -> None:
        """Close the live views when the camera is turned off in the Home app."""
        if not active:
            for session_id in list(self.sessions):
                self._spawn(self._ended(session_id))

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
    async def _first_picture(self) -> bytes | None:
        """Take a picture from the video of the call that starts now."""
        try:
            image = await first_picture(self._station, self._tap, self._ffmpeg)
        except Exception as err:  # noqa: BLE001 - a missing picture is no error
            _LOGGER.debug("No first picture: %s", err)
            image = None
        self._note(
            f"first picture: {len(image or b'')} bytes, {self._since_ring():.1f} s"
        )
        return image

    def _since_ring(self) -> float:
        return asyncio.get_running_loop().time() - self._ring_at

    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        """Return a still picture; never switches the camera on."""
        asked = self._since_ring()
        image, kind = await self._still(image_size)
        if asked < RING_NOTES:
            self._note(
                f"picture asked {asked:.1f} s after the ring,"
                f" sent at {self._since_ring():.1f} s: {kind}"
            )
        return image

    async def _still(self, image_size: dict[str, Any]) -> tuple[bytes, str]:
        if not self.homekit_camera_active:
            return await self._no_picture(), "camera off"
        width = int(image_size.get("image-width", 640))
        height = int(image_size.get("image-height", 360))
        try:
            image = await self._station.snapshot(width, height)
        except Exception as err:  # noqa: BLE001 - whatever the camera raises
            _LOGGER.debug("No picture: %s", err)
            image = None
        if image and image.startswith(b"\xff\xd8"):
            return image, "saved"
        if self._picture is not None and self._since_ring() < RING_NOTES:
            left = max(0.0, PICTURE_WAIT - self._since_ring())
            await asyncio.wait({self._picture}, timeout=left)
            if (
                self._picture.done()
                and not self._picture.cancelled()
                and (image := self._picture.result())
            ):
                return image, "from the call"
        # Better none than the face of the last visitor.
        return await self._no_picture(), "none"

    async def _no_picture(self) -> bytes:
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
        if not self.homekit_camera_active:
            _release(session_info)
            return False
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
                tap=self._tap,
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

    def _spawn(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        """Close every live view."""
        for index in list(self._last_door_order):
            self._show_locked(index)
        for task in (self._motion, self._picture):
            if task is not None:
                task.cancel()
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
