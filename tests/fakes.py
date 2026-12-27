"""A door station and an iPhone, both simulated on 127.0.0.1."""

import asyncio
import base64
import math
import os
import socket
import struct
import sys
import types
import uuid
from array import array
from pathlib import Path

ROOT = Path(__file__).parent.parent / "custom_components" / "bticino_homekit"
# Import the modules without the package's __init__, which needs Home Assistant.
package = types.ModuleType("bticino_homekit")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("bticino_homekit", package)

from pyhap import tlv  # noqa: E402
from pylibsrtp import Policy, Session  # noqa: E402

from bticino_homekit.audio import pcm_to_ulaw  # noqa: E402
from bticino_homekit.rtp import is_rtcp, rtp_payload, split_h264  # noqa: E402
from bticino_homekit.stream import Call  # noqa: E402


def tone(samples, frequency=440, rate=8000, level=8000, start=0):
    return array("h", (int(level * math.sin(2 * math.pi * frequency * (i + start) / rate)) for i in range(samples))).tobytes()


class FakeAgent:
    """RTSP server like the station agent's: video, PCMU and a talk channel."""

    def __init__(self):
        self.talk = []  # RTP packets from the client
        self.requests = []
        self.connections = 0
        self.refuse_talk = False
        self.silent = False
        self.with_audio = True
        self.big_nal = bytes([0x65]) + bytes(range(256)) * 12
        self.writers = set()
        self.paths = {}  # open connections and what they play
        self.frames = None  # real H.264: one list of NAL units per picture
        self.ringing = True

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        self.drop()

    def drop(self):
        for writer in list(self.writers):
            writer.close()

    async def _client(self, reader, writer):
        self.connections += 1
        self.writers.add(writer)
        talk_channel = None
        channels = {}
        task = None
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    head = await reader.readexactly(3)
                    data = await reader.readexactly(int.from_bytes(head[1:], "big"))
                    assert head[0] == talk_channel
                    self.talk.append(data)
                    continue
                text = (first + await reader.readuntil(b"\r\n\r\n")).decode()
                lines = text.split("\r\n")
                method, url = lines[0].split()[:2]
                headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:]) if v}
                self.requests.append((method, url, headers))
                body, extra, status = b"", "", "200 OK"
                self.paths[writer] = url.split("6554")[-1].split("/")[3]
                audio = "doorbell-" not in url and self.with_audio
                if method == "DESCRIBE":
                    sdp = "v=0\r\ns=x\r\n"
                    if audio:
                        sdp += "m=audio 0 RTP/AVP 0\r\na=recvonly\r\na=control:streamid=0\r\n"
                    sdp += "m=video 0 RTP/AVP 96\r\na=control:streamid=1\r\n"
                    if audio:
                        sdp += "m=audio 0 RTP/AVP 0 8\r\na=sendonly\r\na=control:streamid=2\r\n"
                    body = sdp.encode()
                elif method == "SETUP":
                    channel = int(headers["transport"].split("interleaved=")[1].split("-")[0])
                    if url.endswith("streamid=2"):
                        if self.refuse_talk:
                            status = "461 Unsupported Transport"
                        talk_channel = channel
                    channels[url[-1]] = channel
                    extra = f"Transport: {headers['transport']}\r\nSession: abc;timeout=60\r\n"
                elif method == "PLAY" and "recorder" in url and not self.ringing:
                    status = "503 Service Unavailable"
                elif method == "PLAY":
                    task = asyncio.create_task(self._play(writer, channels))
                writer.write(f"RTSP/1.0 {status}\r\nCSeq: {headers['cseq']}\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode() + body)
                if method == "TEARDOWN":
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if task:
                task.cancel()
            self.writers.discard(writer)
            self.paths.pop(writer, None)
            writer.close()

    async def _play(self, writer, channels):
        seq, stamp, count = 100, 5000, 0
        while True:
            if not self.silent:
                if "0" in channels:
                    frame = pcm_to_ulaw(tone(160, start=count * 160))
                    self._send(writer, channels["0"], 0, seq, 7000 + count * 160, False, frame)
                if count % 2 == 0:
                    stamp += 3600
                    if self.frames is None:
                        self._send(writer, channels["1"], 96, seq, stamp, True, self.big_nal)
                    else:
                        parts = [p for nal in self.frames[count // 2 % len(self.frames)] for p in split_h264(nal, 1400)]
                        for part in parts:
                            self._send(writer, channels["1"], 96, seq, stamp, part is parts[-1], part)
                seq += 1
                count += 1
            await asyncio.sleep(0.02)

    @staticmethod
    def _send(writer, channel, kind, seq, stamp, marker, payload):
        packet = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | kind, seq & 0xFFFF, stamp, 77) + payload
        writer.write(bytes((0x24, channel)) + len(packet).to_bytes(2, "big") + packet)


class FakeStation:
    """What the integration does through Home Assistant."""

    def __init__(self, agent):
        self.agent = agent
        self.call = None
        self.log = []
        self.answer_delay = 0
        self.answer_error = None

    def ring(self, call_id="c1"):
        self.call = Call(call_id)

    async def stream_source(self):
        self.log.append("source")
        # Home Assistant's BTicino integration refuses the view of an answered
        # call while a connection without sound is open.
        if self.call and self.call.answered and any("doorbell-" in p for p in self.agent.paths.values()):
            raise RuntimeError("rtsp_consumer_active")
        path = "doorbell-video" if self.call and not self.call.answered else "doorbell"
        return f"rtsp://user:p%40ss@127.0.0.1:{self.agent.port}/{path}"

    def recorder_source(self):
        self.log.append("recorder")
        return f"rtsp://127.0.0.1:{self.agent.port}/doorbell-recorder"

    async def answer(self, call_id):
        self.log.append(f"answer {call_id}")
        await asyncio.sleep(self.answer_delay)
        if self.answer_error:
            raise self.answer_error
        self.call = Call(call_id, True)

    async def hang_up(self, call_id):
        self.log.append(f"hangup {call_id}")
        self.call = None

    async def snapshot(self, width, height):
        return b"\xff\xd8 picture"


class FakePhone:
    """Speaks HomeKit's camera protocol to the accessory object."""

    def __init__(self, accessory, codec, index=0):
        self.accessory = accessory
        self.codec = codec
        self.index = index
        self.id = uuid.uuid4()
        self.key = os.urandom(30)
        self.video, self.audio = self._sock(), self._sock()
        self.rx = Session(Policy(key=self.key, ssrc_type=Policy.SSRC_ANY_INBOUND))
        self.tx = Session(Policy(key=self.key, ssrc_type=Policy.SSRC_ANY_OUTBOUND))
        self.seq = 10
        self.video_packets, self.audio_packets, self.reports = [], [], []
        loop = asyncio.get_running_loop()
        loop.add_reader(self.video, self._read, self.video, self.video_packets)
        loop.add_reader(self.audio, self._read, self.audio, self.audio_packets)

    @staticmethod
    def _sock():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        return sock

    def close(self):
        for sock in (self.video, self.audio):
            asyncio.get_running_loop().remove_reader(sock)
            sock.close()

    def _read(self, sock, sink):
        data = sock.recv(4096)
        if is_rtcp(data):
            self.reports.append(self.rx.unprotect_rtcp(data))
        else:
            sink.append((len(data), *rtp_payload(self.rx.unprotect(data))))

    def _char(self, name):
        return self.accessory._management[self.index].get_characteristic(name)

    def setup(self):
        srtp = tlv.encode(b"\x01", b"\x00", b"\x02", self.key[:16], b"\x03", self.key[16:])
        address = tlv.encode(
            b"\x01", b"\x00", b"\x02", b"127.0.0.1",
            b"\x03", struct.pack("<H", self.video.getsockname()[1]),
            b"\x04", struct.pack("<H", self.audio.getsockname()[1]),
        )
        char = self._char("SetupEndpoints")
        char.client_update_value(tlv.encode(b"\x01", self.id.bytes, b"\x03", address, b"\x04", srtp, b"\x05", srtp, to_base64=True))
        reply = tlv.decode(char.value, from_base64=True)
        ports = tlv.decode(reply[b"\x03"])
        assert reply[b"\x02"] == b"\x00"
        self.video_port = struct.unpack("<H", ports[b"\x03"])[0]
        self.audio_port = struct.unpack("<H", ports[b"\x04"])[0]
        self.video_ssrc = struct.unpack("<I", reply[b"\x06"])[0]
        self.audio_ssrc = struct.unpack("<I", reply[b"\x07"])[0]

    def _select(self, command):
        session = tlv.encode(b"\x01", self.id.bytes, b"\x02", bytes([command]))
        video = tlv.encode(
            b"\x01", b"\x00",
            b"\x02", tlv.encode(b"\x01", b"\x01", b"\x02", b"\x02", b"\x03", b"\x00"),
            b"\x03", tlv.encode(b"\x01", struct.pack("<H", 1280), b"\x02", struct.pack("<H", 720), b"\x03", b"\x1e"),
            b"\x04", tlv.encode(b"\x01", b"\x63", b"\x02", struct.pack("<I", self.video_ssrc), b"\x03", struct.pack("<H", 299),
                                b"\x04", struct.pack("<f", 0.5), b"\x05", struct.pack("<H", 1378)),
        )
        audio = tlv.encode(
            b"\x01", b"\x03",
            b"\x02", tlv.encode(b"\x01", b"\x01", b"\x02", b"\x00", b"\x03", b"\x01", b"\x04", b"\x14"),
            b"\x03", tlv.encode(b"\x01", b"\x6e", b"\x02", struct.pack("<I", self.audio_ssrc), b"\x03", struct.pack("<H", 24),
                                b"\x04", struct.pack("<f", 0.5), b"\x06", b"\x0d"),
            b"\x04", b"\x00",
        )
        parts = [b"\x01", session]
        if command:
            parts += [b"\x02", video, b"\x03", audio]
        self._char("SelectedRTPStreamConfiguration").client_update_value(tlv.encode(*parts, to_base64=True))

    def play(self):
        self._select(1)

    def stop(self):
        self._select(0)

    async def talk(self, packets=20, level=8000, key=None):
        tx = self.tx if key is None else Session(Policy(key=key, ssrc_type=Policy.SSRC_ANY_OUTBOUND))
        for index in range(packets):
            pcm = tone(160, 700, start=index * 160, level=level)
            self.seq += 1
            header = struct.pack("!BBHII", 0x80, 0x6E, self.seq & 0xFFFF, self.seq * 320, 99)
            self.audio.sendto(tx.protect(header + self.codec.encode(pcm)[0]), ("127.0.0.1", self.audio_port))
            await asyncio.sleep(0.02)


async def until(check, seconds=5):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.02)


__all__ = ["FakeAgent", "FakePhone", "FakeStation", "base64", "tone", "until"]
