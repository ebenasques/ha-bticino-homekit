"""One live view of the Home app: picture, sound and talking back."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass
import logging
import socket
import time
from typing import Any, Protocol

from .audio import FRAME, CodecFactory, OpusCodec, pcm_to_ulaw, peak, ulaw_to_pcm
from .rtp import (
    MASK32,
    SrtpReceiver,
    SrtpSender,
    TalkSender,
    TimestampMap,
    VideoRelay,
    is_rtcp,
    rtp_payload,
)
from .rtsp import RtspClient, RtspError

_LOGGER = logging.getLogger(__name__)

VIDEO_SILENCE = 6.0  # seconds without picture before connecting again
MAX_FAILURES = 3
PHONE_GONE = 30.0  # seconds without a report of an iPhone that sent some
PHONE_NEVER = 120.0  # the same for one that never sent any
VOICE_PEAK = 200  # a muted microphone sends digital silence
VOICE_PACKETS = 3
OPUS_PACKET_MS = (20, 40, 60)


@dataclass
class Call:
    """The doorbell call the station is in."""

    call_id: str
    answered: bool = False


class Station(Protocol):
    """What a stream needs of the door station."""

    @property
    def call(self) -> Call | None:
        """The current doorbell call."""

    async def stream_source(self) -> str:
        """Switch the camera on when needed and return the RTSP URL."""

    async def answer(self, call_id: str) -> None:
        """Answer the call."""

    async def hang_up(self, call_id: str) -> None:
        """Hang up the call."""


@dataclass
class StreamOptions:
    """User settings."""

    answer_on_open: bool = False
    talk_gain: float = 1.0


def open_port(ipv6: bool) -> socket.socket:
    """Bind a non-blocking UDP socket to a free port."""
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.bind(("::" if ipv6 else "0.0.0.0", 0))  # noqa: S104 - SRTP is authenticated
    except OSError:
        sock.close()
        raise
    return sock


class ViewTap(Protocol):
    """Lets a recording share the connection of a live view."""

    async def make_way(self, view: object) -> None:
        """Called before the view connects."""

    def joined(self, view: object) -> None:
        """The view has a new connection."""

    def left(self, view: object) -> None:
        """The view ended."""

    def packet(self, view: object, video: bool, packet: bytes) -> None:
        """One RTP packet of the station."""


class LiveStream:
    """Connects one HomeKit streaming session to the station."""

    def __init__(
        self,
        station: Station,
        options: StreamOptions,
        config: dict[str, Any],
        video_sock: socket.socket,
        audio_sock: socket.socket,
        codec_factory: CodecFactory,
        on_end: Callable[[], None],
        tap: ViewTap | None = None,
    ) -> None:
        """Prepare both directions; config is what pyhap negotiated."""
        self._station = station
        self._options = options
        self._socks = (video_sock, audio_sock)
        self._codec_factory = codec_factory
        self._on_end = on_end
        self._tap = tap
        self._loop = asyncio.get_running_loop()
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

        address = config["address"]
        video_key = base64.b64decode(config["v_srtp_key"])
        audio_key = base64.b64decode(config["a_srtp_key"])
        self._video = VideoRelay(
            SrtpSender(
                video_sock,
                (address, config["v_port"]),
                video_key,
                config["v_ssrc"],
                _number(config.get("v_payload_type"), 99),
                90000,
            ),
            _number(config.get("v_max_mtu"), 1378),
        )
        self._rate_factor = max(1, config.get("a_sample_rate", 16) // 8)
        self._audio_sender = SrtpSender(
            audio_sock,
            (address, config["a_port"]),
            audio_key,
            config["a_ssrc"],
            _number(config.get("a_payload_type"), 110),
            8000 * self._rate_factor,
        )
        self._audio_receiver = SrtpReceiver(audio_key, address)
        self._video_receiver = SrtpReceiver(video_key, address)
        self._phone_reported = False
        packet_ms = config.get("a_packet_time", 20)
        self._packet_ms = packet_ms if packet_ms in OPUS_PACKET_MS else 20
        self._bitrate = max(8, min(64, config.get("a_max_bitrate", 24))) * 1000

        self._codec: OpusCodec | None = None
        self._worker = ThreadPoolExecutor(1, thread_name_prefix="bticino_homekit")
        self._audio_clock = TimestampMap(8000)
        self._audio_buffer = bytearray()
        self._audio_ts = 0
        self._last_talk_seq: int | None = None
        self._talk_buffer = bytearray()
        self._talk = TalkSender(self._send_talk)
        self._voice_packets = 0

        self._rtsp: RtspClient | None = None
        self._lost = asyncio.Event()
        self._reconnect = False
        self._connected_at = 0.0
        self._answer_wanted = False
        self._answer_tried: str | None = None
        self._call_id: str | None = None
        self._our_call: str | None = None

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Start in the background."""
        for sock, handler in zip(
            self._socks, (self._on_video_port, self._on_audio_port), strict=True
        ):
            self._loop.add_reader(sock, self._receive, sock, handler)
        self._task = self._loop.create_task(self._run())

    @property
    def our_call(self) -> str | None:
        """The call this stream answered."""
        return self._our_call

    async def stop(self, *, keep_call: bool = False) -> None:
        """Stop, and hang up the call this stream answered."""
        if self._stopped:
            return
        self._stopped = True
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for sock in self._socks:
            self._loop.remove_reader(sock)
            sock.close()
        rtsp, self._rtsp = self._rtsp, None
        if rtsp is not None:
            await rtsp.stop()
        if self._tap is not None:
            self._tap.left(self)
        self._worker.shutdown(wait=False, cancel_futures=True)
        call = self._station.call
        if (
            self._our_call is not None
            and not keep_call
            and call is not None
            and call.call_id == self._our_call
        ):
            try:
                await self._station.hang_up(self._our_call)
            except Exception as err:  # noqa: BLE001 - whatever the service raises
                _LOGGER.warning("Could not hang up the doorbell call: %s", err)

    async def _run(self) -> None:
        try:
            self._codec = await self._loop.run_in_executor(
                self._worker, self._codec_factory, self._packet_ms, self._bitrate
            )
        except Exception:
            _LOGGER.exception("No Opus codec: this live view has no sound")
        failures = 0
        while failures < MAX_FAILURES:
            self._connected_at = time.monotonic()
            try:
                await self._connect()
                reason = await self._watch()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - services raise many kinds
                reason = str(err) or type(err).__name__
            if reason is None:
                break
            if self._reconnect:
                self._reconnect = False
                continue
            if self._video.last_packet > self._connected_at:
                failures = 0  # there was a picture in between
            failures += 1
            _LOGGER.debug("Live view interrupted (%s), attempt %d", reason, failures)
            if self._call_id is not None and self._station.call is None:
                break  # the call ended, and so does its picture
            await asyncio.sleep(0.5 * failures)
        else:
            _LOGGER.warning("The station sent no picture; live view closed")
        self._on_end()

    async def _connect(self) -> None:
        call = self._station.call
        if (
            call is not None
            and not call.answered
            and call.call_id != self._answer_tried
            and (self._options.answer_on_open or self._answer_wanted)
        ):
            self._answer_wanted = False
            await self._answer(call)
            call = self._station.call
        self._call_id = call.call_id if call is not None else None
        old, self._rtsp = self._rtsp, None
        if old is not None:
            await old.stop()
        if self._tap is not None:
            await self._tap.make_way(self)
        url = await self._station.stream_source()
        self._lost.clear()
        self._video.new_source()
        self._audio_clock.new_source()
        client = RtspClient(
            url, self._on_station_video, self._on_station_audio, self._lost.set
        )
        self._rtsp = client
        if self._tap is not None:
            self._tap.joined(self)
        self._connected_at = self._video.last_packet = time.monotonic()
        await client.start()

    async def _answer(self, call: Call) -> None:
        """Answer once. A lost reply counts as answered, so it is hung up later."""
        self._our_call = self._answer_tried = call.call_id
        task = self._loop.create_task(self._station.answer(call.call_id))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The view closed meanwhile: let the command finish, stop() hangs up.
            with contextlib.suppress(Exception):
                await task
            raise
        except Exception as err:  # noqa: BLE001 - whatever the service raises
            _LOGGER.warning("Could not answer the doorbell call: %s", err)
            if not (current := self._station.call) or not current.answered:
                self._our_call = None

    async def _watch(self) -> str | None:
        """Wait for a problem; None means that the view is over."""
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await self._lost.wait()
            if self._reconnect:
                return "answered"
            call = self._station.call
            if (call.call_id if call is not None else None) != self._call_id:
                if call is None:
                    return None  # the call ended, and so does its picture
                self._reconnect = True  # someone rang while watching
                return "new call"
            now = time.monotonic()
            seen = max(self._audio_receiver.last_seen, self._video_receiver.last_seen)
            if now - seen > (PHONE_GONE if self._phone_reported else PHONE_NEVER):
                _LOGGER.debug("The Home app stopped watching")
                return None
            if self._lost.is_set():
                return "connection closed"
            if now - self._video.last_packet > VIDEO_SILENCE:
                return "no picture"

    # ------------------------------------------------------ station to iPhone
    def _on_station_video(self, packet: bytes) -> None:
        self._video.push(packet)
        if self._tap is not None:
            self._tap.packet(self, True, packet)

    def _on_station_audio(self, packet: bytes) -> None:
        if self._tap is not None:
            self._tap.packet(self, False, packet)
        if is_rtcp(packet) or (parsed := rtp_payload(packet)) is None:
            return
        kind, _, timestamp, _, payload = parsed
        if kind != 0 or not payload or self._codec is None:
            return
        out = self._audio_clock.map(timestamp)
        if (
            self._audio_buffer
            and out != (self._audio_ts + len(self._audio_buffer)) & MASK32
        ):
            self._audio_buffer.clear()  # a gap: start a new packet after it
        if not self._audio_buffer:
            self._audio_ts = out
        self._audio_buffer += payload
        size = 8 * self._packet_ms
        while len(self._audio_buffer) >= size:
            chunk = bytes(self._audio_buffer[:size])
            del self._audio_buffer[:size]
            stamp = self._audio_ts * self._rate_factor
            self._audio_ts = (self._audio_ts + size) & MASK32
            self._submit(self._encode, chunk, stamp)

    def _encode(self, chunk: bytes, stamp: int) -> None:
        assert self._codec is not None
        for packet in self._codec.encode(ulaw_to_pcm(chunk)):
            self._post(self._send_audio, packet, stamp)

    def _send_audio(self, packet: bytes, stamp: int) -> None:
        if not self._stopped:
            self._audio_sender.send(packet, stamp, False)

    # ------------------------------------------------------ iPhone to station
    def _receive(
        self, sock: socket.socket, handler: Callable[[bytes, Any], None]
    ) -> None:
        for _ in range(20):
            try:
                packet, address = sock.recvfrom(2048)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as err:
                _LOGGER.debug("Receive: %s", err)
                return
            handler(packet, address)

    def _on_video_port(self, packet: bytes, address: Any) -> None:
        before = self._video_receiver.last_seen
        self._video_receiver.open(packet, address)
        if self._video_receiver.last_seen != before:
            self._phone_reported = True

    def _on_audio_port(self, packet: bytes, address: Any) -> None:
        if (opened := self._audio_receiver.open(packet, address)) is None:
            return
        self._phone_reported = True
        seq, _, payload = opened
        last = self._last_talk_seq
        if last is not None and (seq - last) & 0xFFFF >= 0x8000:
            return  # late or repeated
        self._last_talk_seq = seq
        if self._codec is not None:
            self._submit(self._decode, payload)

    def _decode(self, payload: bytes) -> None:
        assert self._codec is not None
        pcm = self._codec.decode(payload)
        if pcm:
            ulaw = pcm_to_ulaw(pcm, self._options.talk_gain)
            self._post(self._on_talk, ulaw, peak(pcm))

    def _on_talk(self, ulaw: bytes, loudest: int) -> None:
        if self._stopped:
            return
        self._voice_packets = self._voice_packets + 1 if loudest > VOICE_PEAK else 0
        call = self._station.call
        if (
            self._voice_packets >= VOICE_PACKETS
            and call is not None
            and not call.answered
            and call.call_id == self._call_id
            and call.call_id != self._answer_tried
            and not self._reconnect
        ):
            self._answer_wanted = True
            self._reconnect = True
            self._lost.set()
        if self._rtsp is None or not self._rtsp.can_talk:
            self._talk_buffer.clear()
            return
        self._talk_buffer += ulaw
        while len(self._talk_buffer) >= FRAME:
            self._talk.push(bytes(self._talk_buffer[:FRAME]))
            del self._talk_buffer[:FRAME]

    def _send_talk(self, packet: bytes) -> None:
        if self._rtsp is not None:
            self._rtsp.send_talk(packet)

    # ---------------------------------------------------------------- helpers
    def _submit(self, work: Callable[..., None], *args: Any) -> None:
        def guarded() -> None:
            try:
                work(*args)
            except Exception as err:  # noqa: BLE001 - one bad packet is no reason to stop
                _LOGGER.debug("Sound packet dropped: %s", err)

        if not self._stopped:
            self._worker.submit(guarded)

    def _post(self, target: Callable[..., None], *args: Any) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closing
            self._loop.call_soon_threadsafe(target, *args)


def _number(value: Any, default: int) -> int:
    """Return an integer that pyhap may leave as little-endian bytes."""
    if isinstance(value, bytes):
        return int.from_bytes(value, "little") or default
    return int(value) if value else default


__all__ = ["Call", "LiveStream", "RtspError", "Station", "StreamOptions", "open_port"]
