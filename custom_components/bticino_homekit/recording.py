"""What the home hub gets of a doorbell call: the recording and the first picture.

The station accepts three connections, and Home Assistant refuses to open the
view of an answered call while another one is connected. So both share
the connection of a live view when there is one. They only have their own, on the
address the station keeps for recorders, while nobody watches or answers. That
address never switches the camera on.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
import contextlib
import logging
import math
import struct
import time
from typing import Any, Protocol

from pyhap.hds_recording import RecordingPacket, fmp4_recording_packets
from pyhap.hksv_recording import SelectedRecordingConfiguration

from .const import RECORD_CONVERT
from .rtp import MASK32, TimestampMap, is_rtcp, rtp_payload
from .rtsp import RtspClient, RtspError
from .stream import Call

_LOGGER = logging.getLogger(__name__)

LONGEST = 180.0  # seconds of one recording
SILENCE = 8.0  # end it after this long without picture
FRAGMENT_WAIT = 20.0
PICTURE_SEARCH = 8.0  # give up on the first picture of a call after this long
DECODE_WAIT = 5.0
POLL = 0.2
MAX_BACKLOG = 4 * 1024 * 1024
MAX_FRAME = 2 * 1024 * 1024
AUDIO_LAG = 500  # ms the sound may be behind the picture before silence is added
AUDIO_JITTER = 320  # samples
LONGEST_GAP = 15  # seconds; a larger step is a clock that changed
SAMPLE_RATES = (8000, 16000, 24000, 32000, 44100, 48000)
PROFILES = ("baseline", "main", "high")
LEVELS = ("3.1", "3.2", "4.0")


class CallSource(Protocol):
    """What a recording needs of the door station."""

    @property
    def call(self) -> Call | None:
        """The current doorbell call."""

    def recorder_source(self) -> str:
        """Return the RTSP URL for recorders; starts nothing."""


class Flv:
    """Turns the station's RTP into an FLV stream for FFmpeg's input."""

    def __init__(self, write: Callable[[bytes], None], *, sound: bool) -> None:
        """Both clocks start now."""
        self._write = write
        self._sound = sound
        self._video_clock = TimestampMap(90000)
        self._audio_clock = TimestampMap(8000)
        self._video_zero = self._video_clock.last
        self._audio_zero = self._audio_clock.last
        self._sps = self._pps = b""
        self._sent_config = b""
        self._need_key = True
        self._fragment: bytearray | None = None
        self._frame: list[bytes] = []
        self._size = 0
        self._stamp: int | None = None
        self._samples = 0  # sound written so far
        self._shown = -1  # ms of the latest picture
        write(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")

    def new_source(self) -> None:
        """The packets that follow come from another connection."""
        self._video_clock.new_source()
        self._audio_clock.new_source()
        self._drop_frame()
        self.wait_for_key()

    def wait_for_key(self) -> None:
        """Leave out pictures until one that stands alone."""
        self._need_key = True

    def _drop_frame(self) -> None:
        self._frame = []
        self._size = 0
        self._fragment = None
        self._stamp = None

    # ---------------------------------------------------------------- picture
    def video(self, packet: bytes) -> None:
        """Take one RTP packet with H.264 (RFC 6184)."""
        if is_rtcp(packet) or (parsed := rtp_payload(packet)) is None:
            return
        _, _, stamp, marker, payload = parsed
        if not payload:
            return
        if self._stamp is not None and stamp != self._stamp:
            self._end_frame()
        self._stamp = stamp
        kind = payload[0] & 0x1F
        if kind == 28 and len(payload) > 2:
            if payload[1] & 0x80:
                self._fragment = bytearray(
                    ((payload[0] & 0xE0) | (payload[1] & 0x1F),)
                )
            if self._fragment is not None:
                self._fragment += payload[2:]
                if payload[1] & 0x40:
                    nal, self._fragment = bytes(self._fragment), None
                    self._add(nal)
        elif kind == 24:
            pos = 1
            while pos + 2 < len(payload):
                size = int.from_bytes(payload[pos : pos + 2], "big")
                self._add(payload[pos + 2 : pos + 2 + size])
                pos += 2 + size
        elif 1 <= kind <= 23:
            self._add(payload)
        if self._size + len(self._fragment or b"") > MAX_FRAME:
            self._drop_frame()
            self.wait_for_key()
        elif marker:
            self._end_frame()

    def _add(self, nal: bytes) -> None:
        kind = nal[0] & 0x1F if nal else 0
        if kind == 7:
            self._sps = nal
        elif kind == 8:
            self._pps = nal
        elif 1 <= kind <= 5:
            self._frame.append(nal)
            self._size += len(nal)

    def _end_frame(self) -> None:
        frame, stamp = self._frame, self._stamp
        self._drop_frame()
        if not frame or stamp is None:
            return
        mapped = self._video_clock.map(stamp)
        at = _signed(mapped - self._video_zero) // 90
        if abs(at - self._shown) > LONGEST_GAP * 1000:
            at = self._shown + 1
            self._video_zero = (mapped - at * 90) & MASK32
        key = any(nal[0] & 0x1F == 5 for nal in frame)
        if self._need_key:
            if not key or len(self._sps) < 4 or not self._pps:
                return
            self._need_key = False
        self._shown = at = max(at, self._shown + 1)
        if key and (config := self._config()) != self._sent_config:
            self._sent_config = config
            self._tag(9, at, b"\x17\x00\x00\x00\x00" + config)
        body = b"".join(struct.pack("!I", len(nal)) + nal for nal in frame)
        self._tag(9, at, (b"\x17" if key else b"\x27") + b"\x01\x00\x00\x00" + body)
        # Before the answer the station sends no sound; FFmpeg needs some.
        self._silence(max(0, at - AUDIO_LAG) * 8)

    def _config(self) -> bytes:
        return (
            b"\x01"
            + self._sps[1:4]
            + b"\xff\xe1"
            + struct.pack("!H", len(self._sps))
            + self._sps
            + b"\x01"
            + struct.pack("!H", len(self._pps))
            + self._pps
        )

    # ------------------------------------------------------------------ sound
    def audio(self, packet: bytes) -> None:
        """Take one RTP packet with mu-law sound."""
        if not self._sound or is_rtcp(packet) or (parsed := rtp_payload(packet)) is None:
            return
        kind, _, stamp, _, payload = parsed
        if kind != 0 or not payload:
            return
        mapped = self._audio_clock.map(stamp)
        at = _signed(mapped - self._audio_zero)
        if abs(at - self._samples) > LONGEST_GAP * 8000:
            at = self._samples
            self._audio_zero = (mapped - at) & MASK32
        if at < self._samples - AUDIO_JITTER:
            return  # its place was filled with silence
        if at > self._samples + AUDIO_JITTER:
            self._silence(at)
        self._sound_tag(payload)

    def _silence(self, until: int) -> None:
        while self._samples < until:
            self._sound_tag(b"\xff" * min(8000, until - self._samples))

    def _sound_tag(self, samples: bytes) -> None:
        self._tag(8, self._samples // 8, b"\x82" + samples)
        self._samples += len(samples)

    def _tag(self, kind: int, at: int, body: bytes) -> None:
        head = bytes((kind,)) + len(body).to_bytes(3, "big")
        head += (at & 0xFFFFFF).to_bytes(3, "big") + bytes(((at >> 24) & 0xFF, 0, 0, 0))
        self._write(head + body + struct.pack("!I", len(head) + len(body)))


def _signed(difference: int) -> int:
    """Return the distance between two RTP timestamps, which wrap around."""
    return ((difference + 0x80000000) & MASK32) - 0x80000000


class Tap:
    """Where live views offer their packets to recordings."""

    def __init__(self) -> None:
        """Nobody watches and nothing records."""
        self.views: list[object] = []  # live views that use the station
        self.recordings: list[Recording] = []

    async def make_way(self, view: object) -> None:
        """A view is about to connect: leave the station to it."""
        if view not in self.views:
            self.views.append(view)
        for recording in list(self.recordings):
            await recording.release()

    def joined(self, view: object) -> None:
        """The view has a new connection."""
        for recording in self.recordings:
            if recording.source in (None, view):
                recording.use(view)

    def left(self, view: object) -> None:
        """The view ended."""
        if view in self.views:
            self.views.remove(view)
        for recording in self.recordings:
            if recording.source is view:
                recording.source = None

    def packet(self, view: object, video: bool, packet: bytes) -> None:
        """Pass on one packet of a view."""
        for recording in self.recordings:
            if recording.source is None:
                recording.use(view)
            if recording.source is view:
                recording.push(video, packet)


class Recording:
    """Feeds one recording, or the search for a picture, while its call lasts."""

    def __init__(
        self, station: CallSource, tap: Tap, call: Call, flv: Flv
    ) -> None:
        """Nothing happens before run()."""
        self._station = station
        self._tap = tap
        self._call_id = call.call_id
        self._flv = flv
        self._own: asyncio.Task[None] | None = None
        self._last_video = time.monotonic()
        self.source: object | None = None

    def use(self, source: object) -> None:
        """Take the packets of this source from now on."""
        self.source = source
        self._flv.new_source()

    def push(self, video: bool, packet: bytes) -> None:
        """Take one packet."""
        if video:
            self._last_video = time.monotonic()
            self._flv.video(packet)
        else:
            self._flv.audio(packet)

    async def release(self) -> None:
        """Close our own connection, if any."""
        if (task := self._own) is None:
            return
        if not task.cancelling():  # a second cancel would cut the goodbye short
            task.cancel()
        await asyncio.wait({task})
        if self._own is task:
            self._own = None

    async def run(self) -> None:
        """Return when the call is over or there is no picture any more."""
        end = time.monotonic() + LONGEST
        try:
            while (now := time.monotonic()) < end:
                call = self._station.call
                if call is None or call.call_id != self._call_id:
                    return
                if now - self._last_video > SILENCE:
                    _LOGGER.debug("Recording ends: no picture")
                    return
                if call.answered:
                    await self.release()
                elif self._own is None and not self._tap.views:
                    self._own = asyncio.get_running_loop().create_task(self._connect())
                await asyncio.sleep(POLL)
        finally:
            await self.release()

    async def _connect(self) -> None:
        """Hold a connection of our own, and open it again when it is lost."""
        token = object()
        lost = asyncio.Event()

        def take(packet: bytes) -> None:
            if self.source is token:
                self.push(True, packet)

        try:
            while True:
                lost.clear()
                client = None
                try:
                    client = RtspClient(
                        self._station.recorder_source(),
                        take,
                        lambda _: None,
                        lost.set,
                        talk=False,
                    )
                    self.use(token)
                    await client.start()
                    await lost.wait()
                except RtspError as err:
                    _LOGGER.debug("Recorder connection: %s", err)
                finally:
                    if client is not None:
                        await client.stop()
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("The recorder connection failed")
        finally:
            if self.source is token:
                self.source = None


def ffmpeg_args(selected: SelectedRecordingConfiguration, mode: str) -> list[str]:
    """Return FFmpeg's arguments: FLV in, fragmented MP4 out."""
    video, audio = selected.video, selected.audio
    if mode == RECORD_CONVERT:
        size = video.attributes[0]
        seconds = video.iframe_interval_ms / 1000
        rate = f"{video.bitrate_kbps}k"
        fit = f"{size.width}:{size.height}"
        picture = [
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-profile:v", PROFILES[_first(video.profile)],
            "-level:v", LEVELS[_first(video.level)],
            "-pix_fmt", "yuv420p",
            "-vf", f"scale={fit}:force_original_aspect_ratio=decrease"
            f":force_divisible_by=2,pad={fit}:(ow-iw)/2:(oh-ih)/2,setsar=1",
            "-r", str(size.frame_rate), "-b:v", rate, "-maxrate", rate,
            "-bufsize", f"{video.bitrate_kbps * 2}k",
            "-g", str(math.ceil(size.frame_rate * seconds)),
            "-force_key_frames", f"expr:gte(t,n_forced*{seconds:g})",
            "-sc_threshold", "0",
        ]  # fmt: skip
    else:
        picture = ["-c:v", "copy"]
    return [
        "-hide_banner", "-nostats", "-loglevel", "error",
        "-f", "flv", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0",
        *picture,
        "-c:a", "aac", "-ac", str(audio.channels),
        "-ar", str(SAMPLE_RATES[audio.sample_rate]),
        "-b:a", f"{audio.max_audio_bitrate_kbps or 64}k",
        "-f", "mp4",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof+skip_trailer",
        "pipe:1",
    ]  # fmt: skip


def _first(value: int | list[int]) -> int:
    return int(value[0] if isinstance(value, list) else value)


async def record(
    station: CallSource,
    tap: Tap,
    binary: str,
    mode: str,
    selected: SelectedRecordingConfiguration,
    *,
    sound: bool,
) -> AsyncGenerator[RecordingPacket]:
    """Yield the recording of the current call; nothing when there is none."""
    call = station.call
    if call is None:
        _LOGGER.debug("The home hub asked for a recording, but no call is active")
        return
    process = await asyncio.create_subprocess_exec(
        binary,
        *ffmpeg_args(selected, mode),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    errors = bytearray()

    async def read_errors() -> None:
        while chunk := await stderr.read(1024):
            errors.extend(chunk)
            del errors[:-1000]

    def write(data: bytes) -> None:
        if stdin.is_closing():
            return
        if stdin.transport.get_write_buffer_size() > MAX_BACKLOG:
            flv.wait_for_key()  # this computer is too slow
            return
        stdin.write(data)

    flv = Flv(write, sound=sound)
    recording = Recording(station, tap, call, flv)
    tap.recordings.append(recording)

    async def feed() -> None:
        try:
            await recording.run()
        finally:
            stdin.close()  # FFmpeg finishes the last fragment

    loop = asyncio.get_running_loop()
    tasks: set[asyncio.Task[Any]] = {
        loop.create_task(feed()),
        loop.create_task(read_errors()),
    }
    packets = fmp4_recording_packets(stdout)
    sent = 0
    try:
        while True:
            try:
                async with asyncio.timeout(FRAGMENT_WAIT):
                    packet = await anext(packets, None)
            except TimeoutError:
                packet = None
            if packet is None or (packet.is_last and sent < 2):
                _LOGGER.warning(
                    "Recording without picture: %s", errors.decode("utf-8", "replace")
                )
                return
            sent += 1
            yield packet
            if packet.is_last:
                return
    finally:
        tap.recordings.remove(recording)
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def first_picture(station: CallSource, tap: Tap, binary: str) -> bytes | None:
    """Return the current call's first picture as JPEG, or None."""
    call = station.call
    if call is None:
        return None
    # Started first: it gets ready while the connection opens.
    process = await asyncio.create_subprocess_exec(
        binary,
        "-hide_banner", "-nostats", "-loglevel", "error",
        "-f", "flv", "-i", "pipe:0", "-map", "0:v:0", "-frames:v", "1",
        "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "4", "-f", "image2pipe", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    stdin = process.stdin
    assert stdin is not None
    found = asyncio.Event()

    def write(tag: bytes) -> None:
        if found.is_set() or stdin.is_closing():
            return
        stdin.write(tag)
        if tag[0] == 9 and tag[11:13] == b"\x17\x01":  # a whole keyframe
            found.set()

    recording = Recording(station, tap, call, Flv(write, sound=False))
    tap.recordings.append(recording)
    loop = asyncio.get_running_loop()
    tasks = {loop.create_task(recording.run()), loop.create_task(found.wait())}
    try:
        await asyncio.wait(
            tasks, timeout=PICTURE_SEARCH, return_when=asyncio.FIRST_COMPLETED
        )
        if not found.is_set():
            return None
        async with asyncio.timeout(DECODE_WAIT):
            image, _ = await process.communicate()
        return image if image.startswith(b"\xff\xd8") else None
    except TimeoutError:
        return None
    finally:
        tap.recordings.remove(recording)
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
