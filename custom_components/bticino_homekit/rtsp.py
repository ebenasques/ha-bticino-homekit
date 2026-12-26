"""Small RTSP client: RTP over one TCP connection, with a talk channel.

The talk channel ("backchannel") must share the connection that carries the
picture, which is why a stock player cannot be used here.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
import logging
import re
from urllib.parse import unquote, urlsplit

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 8.0
MAX_BODY = 64 * 1024
MAX_WRITE_BACKLOG = 32 * 1024
PCMU = 0


class RtspError(Exception):
    """The station refused a request or the connection failed."""

    def __init__(self, message: str, status: int = 0) -> None:
        """Keep the RTSP status, 0 when there was no answer."""
        super().__init__(message)
        self.status = status


@dataclass
class Media:
    """One media section of an SDP."""

    kind: str
    formats: list[int]
    control: str = ""
    direction: str = "sendrecv"


@dataclass
class _Reply:
    status: int
    headers: dict[str, str]
    body: bytes = field(repr=False, default=b"")


def parse_sdp(text: str) -> list[Media]:
    """Return the media sections of an SDP."""
    media: list[Media] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("m="):
            parts = line[2:].split()
            formats = [int(p) for p in parts[3:] if p.isdigit()]
            media.append(Media(parts[0], formats))
        elif media and line.startswith("a=control:"):
            media[-1].control = line[len("a=control:") :]
        elif media and line in ("a=sendonly", "a=recvonly", "a=inactive"):
            media[-1].direction = line[2:]
    return media


class RtspClient:
    """Plays one RTSP URL. Callbacks run in the event loop."""

    def __init__(
        self,
        url: str,
        on_video: Callable[[bytes], None],
        on_audio: Callable[[bytes], None],
        on_close: Callable[[], None],
        *,
        talk: bool = True,
    ) -> None:
        """Take the credentials, if any, out of the URL."""
        parts = urlsplit(url)
        self._host = parts.hostname or ""
        self._port = parts.port or 554
        host = f"[{self._host}]" if ":" in self._host else self._host
        self._url = f"rtsp://{host}:{self._port}{parts.path}"
        self._auth: str | None = None
        if parts.username is not None:
            pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
            self._auth = "Basic " + base64.b64encode(pair.encode()).decode()
        self._on_video = on_video
        self._on_audio = on_audio
        self._on_close = on_close
        self._want_talk = talk
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._cseq = 0
        self._pending: dict[int, asyncio.Future[_Reply]] = {}
        self._channels: dict[int, Callable[[bytes], None]] = {}
        self._talk_channel: int | None = None
        self._session: str | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False

    @property
    def can_talk(self) -> bool:
        """Whether the station gave this connection the talk channel."""
        return self._talk_channel is not None and not self._closed

    async def start(self) -> None:
        """Connect and play. On any error the connection is closed again."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                self._reader, self._writer = await asyncio.open_connection(
                    self._host, self._port
                )
            self._tasks.append(asyncio.create_task(self._read_loop()))
            await self._play()
        except (OSError, TimeoutError) as err:
            self._finish()
            raise RtspError(f"connection failed: {err or 'timeout'}") from err
        except BaseException:
            self._finish()
            raise

    async def _play(self) -> None:
        reply = await self._request(
            "DESCRIBE", self._url, {"Accept": "application/sdp"}
        )
        base = reply.headers.get("content-base", self._url).rstrip("/")
        timeout = 60
        channel = 0
        has_video = False
        for media in parse_sdp(reply.body.decode("utf-8", "replace")):
            is_talk = media.kind == "audio" and media.direction == "sendonly"
            if media.kind not in ("audio", "video"):
                continue
            if is_talk and (not self._want_talk or PCMU not in media.formats):
                continue
            control = media.control
            url = control if control.startswith("rtsp://") else f"{base}/{control}"
            headers = {
                "Transport": f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"
            }
            try:
                reply = await self._request("SETUP", url, headers)
            except RtspError as err:
                # Another client started this view: we may only listen.
                if is_talk and err.status == 461:
                    continue
                raise
            if self._session is None and (value := reply.headers.get("session")):
                self._session = value.split(";")[0].strip()
                if match := re.search(r"timeout=(\d+)", value):
                    timeout = int(match[1])
            granted = channel
            if match := re.search(
                r"interleaved=(\d+)", reply.headers.get("transport", "")
            ):
                granted = int(match[1])
            if is_talk:
                self._talk_channel = granted
            elif media.kind == "video":
                has_video = True
                self._channels[granted] = self._on_video
            else:
                self._channels[granted] = self._on_audio
            channel += 2
        if not has_video:
            raise RtspError("the station offered no video")
        await self._request("PLAY", base, {"Range": "npt=0.000-"})
        self._tasks.append(
            asyncio.create_task(self._keepalive(max(5, min(30, timeout / 3))))
        )

    def send_talk(self, packet: bytes) -> None:
        """Send one RTP packet to the outdoor unit; drop it on a slow link."""
        writer = self._writer
        if self._closed or self._talk_channel is None or writer is None:
            return
        if writer.transport.get_write_buffer_size() > MAX_WRITE_BACKLOG:
            return
        writer.write(
            bytes((0x24, self._talk_channel)) + len(packet).to_bytes(2, "big") + packet
        )

    async def stop(self) -> None:
        """End the session politely and close."""
        if not self._closed and self._session:
            with contextlib.suppress(RtspError):
                await self._request("TEARDOWN", self._url, limit=2.0)
        self._finish()

    async def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        limit: float = REQUEST_TIMEOUT,
    ) -> _Reply:
        writer = self._writer
        if self._closed or writer is None:
            raise RtspError("connection closed")
        self._cseq += 1
        cseq = self._cseq
        lines = [
            f"{method} {url} RTSP/1.0",
            f"CSeq: {cseq}",
            "User-Agent: bticino-homekit",
        ]
        if self._auth:
            lines.append(f"Authorization: {self._auth}")
        if self._session:
            lines.append(f"Session: {self._session}")
        lines += [f"{key}: {value}" for key, value in (headers or {}).items()]
        future: asyncio.Future[_Reply] = asyncio.get_running_loop().create_future()
        self._pending[cseq] = future
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        try:
            async with asyncio.timeout(limit):
                reply = await future
        except TimeoutError as err:
            raise RtspError(f"{method} timed out") from err
        finally:
            self._pending.pop(cseq, None)
        if not 200 <= reply.status < 300:
            why = reply.headers.get("x-c300x-refusal", "")
            raise RtspError(
                f"{method} refused: {reply.status} {why}".strip(), reply.status
            )
        return reply

    async def _keepalive(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self._request("GET_PARAMETER", self._url)
            except RtspError as err:
                _LOGGER.debug("Keepalive: %s", err)
                if not err.status:
                    self._finish()
                    return

    async def _read_loop(self) -> None:
        reader = self._reader
        assert reader is not None
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    head = await reader.readexactly(3)
                    packet = await reader.readexactly(int.from_bytes(head[1:], "big"))
                    if (sink := self._channels.get(head[0])) and not self._closed:
                        sink(packet)
                    continue
                if first in (b"\r", b"\n"):
                    continue
                raw = first + await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("utf-8", "replace").split("\r\n")
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    key, sep, value = line.partition(":")
                    if sep:
                        headers[key.strip().lower()] = value.strip()
                size = int(headers.get("content-length", "0"))
                if not 0 <= size <= MAX_BODY:
                    raise ValueError("unreasonable body size")
                body = await reader.readexactly(size)
                match = re.match(r"RTSP/1\.\d (\d{3})", lines[0])
                future = self._pending.get(int(headers.get("cseq", "0")))
                if match and future and not future.done():
                    future.set_result(_Reply(int(match[1]), headers, body))
        except (
            OSError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as err:
            _LOGGER.debug("RTSP connection ended: %s", err)
        finally:
            self._finish()

    def _finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RtspError("connection closed"))
        if self._writer is not None:
            self._writer.close()
        self._on_close()
