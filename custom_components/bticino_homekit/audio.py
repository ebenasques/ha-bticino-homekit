"""Sound conversion between the station (G.711 mu-law) and HomeKit (Opus)."""

from __future__ import annotations

from array import array
from collections.abc import Callable
from typing import Any, Protocol

STATION_RATE = 8000
FRAME = 160  # 20 ms at 8 kHz


def _decode_sample(value: int) -> int:
    value = ~value & 0xFF
    magnitude = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
    return 0x84 - magnitude if value & 0x80 else magnitude - 0x84


def _encode_sample(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    magnitude = min(abs(sample), 32635) + 0x84
    exponent = magnitude.bit_length() - 8
    return ~(sign | (exponent << 4) | ((magnitude >> (exponent + 3)) & 0x0F)) & 0xFF


_DECODE = [_decode_sample(value) for value in range(256)]
# One entry per 14-bit value: mu-law has no use for the last two bits.
_ENCODE = bytes(_encode_sample(value << 2) for value in range(-8192, 8192))


def ulaw_to_pcm(data: bytes) -> bytes:
    """Decode mu-law to native-endian 16-bit samples."""
    return array("h", map(_DECODE.__getitem__, data)).tobytes()


def pcm_to_ulaw(data: bytes, gain: float = 1.0) -> bytes:
    """Encode native-endian 16-bit samples as mu-law."""
    samples = array("h", data)
    if gain != 1.0:
        samples = array(
            "h", (max(-32768, min(32767, int(sample * gain))) for sample in samples)
        )
    return bytes(_ENCODE[(sample >> 2) + 8192] for sample in samples)


def peak(data: bytes) -> int:
    """Return the loudest sample."""
    samples = array("h", data)
    return max(max(samples), -min(samples)) if samples else 0


class OpusCodec(Protocol):
    """What the stream needs of an Opus implementation (8 kHz mono, 16 bit)."""

    def encode(self, pcm: bytes) -> list[bytes]:
        """Encode samples; returns zero or more Opus packets."""

    def decode(self, packet: bytes) -> bytes:
        """Decode one Opus packet to samples."""


class PyAvOpus:
    """Opus through PyAV, which Home Assistant already ships."""

    def __init__(self, packet_ms: int, bitrate: int) -> None:
        """Open the encoder and the decoder."""
        import av  # noqa: PLC0415 - loads FFmpeg, only wanted while streaming

        self._av = av
        self._encoder: Any = av.CodecContext.create("libopus", "w")
        self._encoder.sample_rate = STATION_RATE
        self._encoder.layout = "mono"
        self._encoder.format = "s16"
        self._encoder.bit_rate = bitrate
        self._encoder.options = {
            "application": "voip",
            "frame_duration": str(packet_ms),
            "vbr": "on",
        }
        self._encoder.open()
        self._decoder: Any = av.CodecContext.create("opus", "r")
        self._resampler = av.AudioResampler("s16", "mono", STATION_RATE)
        self._pts = 0

    def encode(self, pcm: bytes) -> list[bytes]:
        """Encode samples; the caller passes whole packets."""
        frame = self._av.AudioFrame(
            format="s16", layout="mono", samples=len(pcm) // 2
        )
        frame.sample_rate = STATION_RATE
        frame.pts = self._pts
        self._pts += frame.samples
        frame.planes[0].update(pcm)
        return [bytes(packet) for packet in self._encoder.encode(frame)]

    def decode(self, packet: bytes) -> bytes:
        """Decode one packet and bring it down to 8 kHz."""
        result = b""
        for frame in self._decoder.decode(self._av.Packet(packet)):
            for out in self._resampler.resample(frame):
                result += bytes(out.planes[0])[: out.samples * 2]
        return result


CodecFactory = Callable[[int, int], OpusCodec]

