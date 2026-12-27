"""RTP for HomeKit: numbering, H.264 splitting, sender reports and SRTP."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import socket
import struct
import time

from pylibsrtp import Error as SrtpError, Policy, Session

_LOGGER = logging.getLogger(__name__)

NTP_EPOCH = 2208988800
REPORT_INTERVAL = 0.5
MASK32 = 0xFFFFFFFF
RTP_HEADER = 12
SRTP_TAG = 10
# pylibsrtp takes at most 1500 bytes less the longest trailer (144).
MAX_PLAIN = 1356


def rtp_payload(packet: bytes) -> tuple[int, int, int, bool, bytes] | None:
    """Return type, sequence, timestamp, marker and payload; None if malformed."""
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    offset = 12 + 4 * (packet[0] & 0x0F)
    if packet[0] & 0x10:
        if len(packet) < offset + 4:
            return None
        offset += 4 + 4 * int.from_bytes(packet[offset + 2 : offset + 4], "big")
    end = len(packet)
    if packet[0] & 0x20:
        end -= packet[-1]
    if offset > end:
        return None
    seq, timestamp = struct.unpack_from("!HI", packet, 2)
    return packet[1] & 0x7F, seq, timestamp, bool(packet[1] & 0x80), packet[offset:end]


def is_rtcp(packet: bytes) -> bool:
    """RTCP that shares the RTP port (RFC 5761)."""
    return len(packet) >= 8 and 192 <= packet[1] <= 223


def split_h264(payload: bytes, limit: int) -> list[bytes]:
    """Split one H.264 RTP payload (RFC 6184) so that no part exceeds limit."""
    if len(payload) <= limit or len(payload) < 3:
        return [payload]
    kind = payload[0] & 0x1F
    if kind == 28:  # FU-A: cut into smaller FU-A
        indicator, header, data = payload[0], payload[1], payload[2:]
    elif 1 <= kind <= 23:  # single NAL unit: becomes FU-A
        indicator, header = (payload[0] & 0xE0) | 28, 0xC0 | kind
        data = payload[1:]
    elif kind == 24:  # STAP-A: send its NAL units one by one
        parts: list[bytes] = []
        pos = 1
        while pos + 2 < len(payload):
            size = int.from_bytes(payload[pos : pos + 2], "big")
            parts += split_h264(payload[pos + 2 : pos + 2 + size], limit)
            pos += 2 + size
        return parts
    else:
        return [payload]
    room = limit - 2
    chunks = [data[i : i + room] for i in range(0, len(data), room)]
    last = len(chunks) - 1
    result = []
    for index, chunk in enumerate(chunks):
        flags = header & 0x1F
        if index == 0:
            flags |= header & 0x80
        if index == last:
            flags |= header & 0x40
        result.append(bytes((indicator, flags)) + chunk)
    return result


class SrtpSender:
    """Numbers, encrypts and sends one RTP stream with its sender reports."""

    def __init__(
        self,
        sock: socket.socket,
        target: tuple[str, int],
        key: bytes,
        ssrc: int,
        payload_type: int,
        clock_rate: int,
    ) -> None:
        """Start at a random sequence number and timestamp."""
        self._sock = sock
        self._target = target
        self._srtp = Session(Policy(key=key, ssrc_type=Policy.SSRC_ANY_OUTBOUND))
        self._ssrc = ssrc
        self._payload_type = payload_type
        self._clock_rate = clock_rate
        # Below 2^15: receivers and libsrtp agree on the rollover counter.
        self._seq = int.from_bytes(os.urandom(2), "big") >> 1
        self._packets = 0
        self._octets = 0
        self._next_report = 0.0

    def send(self, payload: bytes, timestamp: int, marker: bool) -> None:
        """Send one packet; a full socket buffer drops it, as a network would."""
        now = time.monotonic()
        if now >= self._next_report:
            self._next_report = now + REPORT_INTERVAL
            self._transmit(self._srtp.protect_rtcp(self._report(timestamp)))
        self._seq = (self._seq + 1) & 0xFFFF
        header = struct.pack(
            "!BBHII",
            0x80,
            (0x80 if marker else 0) | self._payload_type,
            self._seq,
            timestamp & MASK32,
            self._ssrc,
        )
        try:
            packet = self._srtp.protect(header + payload)
        except (SrtpError, TypeError, ValueError) as err:
            _LOGGER.debug("Packet dropped: %s", err)
            return
        self._packets += 1
        self._octets += len(payload)
        self._transmit(packet)

    def _report(self, timestamp: int) -> bytes:
        now = time.time() + NTP_EPOCH
        report = struct.pack(
            "!BBHIIIIII",
            0x80,
            200,
            6,
            self._ssrc,
            int(now) & MASK32,
            int((now % 1) * (1 << 32)) & MASK32,
            timestamp & MASK32,
            self._packets & MASK32,
            self._octets & MASK32,
        )
        name = b"bticino"
        chunk = struct.pack("!I", self._ssrc) + bytes((1, len(name))) + name
        chunk += b"\0" * (4 - len(chunk) % 4)
        return report + struct.pack("!BBH", 0x81, 202, len(chunk) // 4) + chunk

    def _transmit(self, packet: bytes) -> None:
        try:
            self._sock.sendto(packet, self._target)
        except BlockingIOError:
            pass
        except OSError as err:
            _LOGGER.debug("Could not send to the Home app: %s", err)


class TimestampMap:
    """Keeps timestamps continuous when the source is replaced mid-stream."""

    def __init__(self, clock_rate: int) -> None:
        """Start anywhere, as RTP asks."""
        self._rate = clock_rate
        self._last_out = int.from_bytes(os.urandom(4), "big")
        self._last_at = time.monotonic()
        self._offset: int | None = None

    @property
    def last(self) -> int:
        """The latest timestamp given out."""
        return self._last_out

    def new_source(self) -> None:
        """The next packet comes from another source."""
        self._offset = None

    def map(self, timestamp: int) -> int:
        """Translate a source timestamp."""
        now = time.monotonic()
        if self._offset is None:
            elapsed = max(1, int((now - self._last_at) * self._rate))
            self._offset = (self._last_out + elapsed - timestamp) & MASK32
        self._last_out = (timestamp + self._offset) & MASK32
        self._last_at = now
        return self._last_out


class VideoRelay:
    """Passes the station's H.264 on to HomeKit without transcoding."""

    def __init__(self, sender: SrtpSender, mtu: int) -> None:
        """The payload limit leaves room for the RTP header and SRTP tag."""
        self._sender = sender
        self._limit = min(max(mtu, 400) - SRTP_TAG, MAX_PLAIN) - RTP_HEADER
        self._clock = TimestampMap(90000)
        self.last_packet = time.monotonic()

    def new_source(self) -> None:
        """The station's stream restarts."""
        self._clock.new_source()

    def push(self, packet: bytes) -> None:
        """Relay one RTP packet of the station."""
        if is_rtcp(packet) or (parsed := rtp_payload(packet)) is None:
            return
        _, _, timestamp, marker, payload = parsed
        if not payload:
            return
        self.last_packet = time.monotonic()
        out = self._clock.map(timestamp)
        parts = split_h264(payload, self._limit)
        for index, part in enumerate(parts):
            self._sender.send(part, out, marker and index == len(parts) - 1)


class SrtpReceiver:
    """Decrypts the sound the iPhone sends and drops everything else."""

    def __init__(self, key: bytes, sender_ip: str) -> None:
        """Only accept packets of the device that opened the stream."""
        self._srtp = Session(Policy(key=key, ssrc_type=Policy.SSRC_ANY_INBOUND))
        self._sender_ip = sender_ip
        self.last_seen = time.monotonic()

    def open(
        self, packet: bytes, address: tuple[str, int]
    ) -> tuple[int, int, bytes] | None:
        """Return sequence, timestamp and payload of a valid audio packet."""
        if address[0].removeprefix("::ffff:") != self._sender_ip:
            return None
        try:
            if is_rtcp(packet):
                self._srtp.unprotect_rtcp(packet)
                self.last_seen = time.monotonic()
                return None
            plain = self._srtp.unprotect(packet)
        except (SrtpError, TypeError, ValueError):
            return None
        self.last_seen = time.monotonic()
        if (parsed := rtp_payload(plain)) is None or not parsed[4]:
            return None
        return parsed[1], parsed[2], parsed[4]


class TalkSender:
    """Wraps 20 ms G.711 frames in RTP for the station."""

    def __init__(self, send: Callable[[bytes], None]) -> None:
        """Send through the RTSP connection."""
        self._send = send
        self._ssrc = int.from_bytes(os.urandom(4), "big")
        self._seq = int.from_bytes(os.urandom(2), "big")
        self._timestamp = int.from_bytes(os.urandom(4), "big")

    def push(self, frame: bytes) -> None:
        """Send one frame of 160 samples."""
        self._seq = (self._seq + 1) & 0xFFFF
        self._timestamp = (self._timestamp + len(frame)) & MASK32
        self._send(
            struct.pack("!BBHII", 0x80, 0, self._seq, self._timestamp, self._ssrc)
            + frame
        )
