"""Opus through the system's libopus, for tests without PyAV."""

import ctypes
import ctypes.util
import os

_PATH = os.environ.get("LIBOPUS") or ctypes.util.find_library("opus") or "/opt/homebrew/lib/libopus.dylib"
_lib = ctypes.CDLL(_PATH)
_lib.opus_encoder_create.restype = ctypes.c_void_p
_lib.opus_decoder_create.restype = ctypes.c_void_p


class CtypesOpus:
    """Same interface as PyAvOpus."""

    def __init__(self, packet_ms=20, bitrate=24000):
        error = ctypes.c_int()
        self._enc = ctypes.c_void_p(_lib.opus_encoder_create(8000, 1, 2048, ctypes.byref(error)))
        self._dec = ctypes.c_void_p(_lib.opus_decoder_create(8000, 1, ctypes.byref(error)))

    def encode(self, pcm):
        out = ctypes.create_string_buffer(1500)
        size = _lib.opus_encode(self._enc, pcm, len(pcm) // 2, out, len(out))
        assert size > 0
        return [out.raw[:size]]

    def decode(self, packet):
        out = ctypes.create_string_buffer(8000)
        count = _lib.opus_decode(self._dec, packet, len(packet), out, 2000, 0)
        assert count > 0
        return out.raw[: count * 2]
