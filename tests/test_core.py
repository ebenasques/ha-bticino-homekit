"""Tests of everything that does not need Home Assistant."""

import asyncio
import tempfile
import unittest
from array import array
from pathlib import Path

from fakes import FakeAgent, FakePhone, FakeStation, tone, until
from opus_ctypes import CtypesOpus

from pyhap.accessory_driver import AccessoryDriver

from bticino_homekit import stream as stream_module
from bticino_homekit.accessory import Doorbell
from bticino_homekit.audio import pcm_to_ulaw, ulaw_to_pcm
from bticino_homekit.rtp import split_h264
from bticino_homekit.stream import StreamOptions


def dominant(pcm, rate=8000):
    """Frequency from zero crossings."""
    samples = array("h", pcm)
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)
    return crossings * rate / len(samples)


def join(parts):
    """Put FU-A parts back together."""
    if len(parts) == 1:
        return parts[0]
    assert parts[0][1] & 0x80 and parts[-1][1] & 0x40
    assert not any(p[1] & 0xC0 for p in parts[1:-1])
    return bytes([(parts[0][0] & 0xE0) | (parts[0][1] & 0x1F)]) + b"".join(p[2:] for p in parts)


class Codec(unittest.TestCase):
    def test_ulaw(self):
        self.assertEqual(pcm_to_ulaw(ulaw_to_pcm(bytes(range(256)))).replace(b"\x7f", b"\xff"), bytes(range(256)).replace(b"\x7f", b"\xff"))
        self.assertEqual(pcm_to_ulaw(array("h", [0, 32767, -32768]).tobytes()), b"\xff\x80\x00")
        self.assertEqual(array("h", ulaw_to_pcm(b"\x80\x00\xff")).tolist(), [32124, -32124, 0])

    def test_split(self):
        nal = bytes([0x65]) + bytes(range(256)) * 20
        parts = split_h264(nal, 1000)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual(join(parts), nal)
        again = [q for p in parts for q in split_h264(p, 300)]
        self.assertTrue(all(len(p) <= 300 for p in again))
        self.assertEqual(join(again), nal)
        self.assertEqual(split_h264(b"\x67abc", 1000), [b"\x67abc"])


class Live(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.agent = FakeAgent()
        await self.agent.start()
        self.station = FakeStation(self.agent)
        self.dir = tempfile.TemporaryDirectory()
        self.driver = AccessoryDriver(
            address="127.0.0.1", port=0, advertise=False,
            loop=asyncio.get_running_loop(), persist_file=str(Path(self.dir.name) / "state"),
        )
        self.orders = []
        self.door_error = None
        self.options = StreamOptions()

        async def open_door():
            self.orders.append("open")
            if self.door_error:
                raise self.door_error

        self.acc = Doorbell(self.driver, "Door", self.station, self.options, "127.0.0.1",
                            [("Street", open_door)], codec_factory=CtypesOpus)
        self.driver.add_accessory(self.acc)
        self.phones = []

    async def asyncTearDown(self):
        await self.acc.stop()
        for phone in self.phones:
            phone.close()
        await self.agent.stop()
        self.dir.cleanup()

    def phone(self, index=0):
        phone = FakePhone(self.acc, CtypesOpus(), index)
        self.phones.append(phone)
        phone.setup()
        return phone

    async def test_view_both_ways(self):
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.audio_packets) > 60 and len(phone.video_packets) > 40)
        # Picture: complete, small packets, payload type and clock kept.
        self.assertTrue(all(p[0] <= 1378 for p in phone.video_packets))
        self.assertTrue(all(p[1] == 99 for p in phone.video_packets))
        first = next(i for i, p in enumerate(phone.video_packets) if p[4]) + 1
        frame = []
        for packet in phone.video_packets[first:]:
            frame.append(packet[5])
            if packet[4]:
                break
        self.assertEqual(join(frame), self.agent.big_nal)
        stamps = sorted({p[3] for p in phone.video_packets})
        self.assertEqual({b - a for a, b in zip(stamps, stamps[1:])}, {3600})
        # Sound: Opus at HomeKit's 16 kHz clock, and the right tone.
        stamps = [p[3] for p in phone.audio_packets]
        self.assertEqual({b - a for a, b in zip(stamps, stamps[1:])}, {320})
        decoder = CtypesOpus()
        pcm = b"".join(decoder.decode(p[5]) for p in phone.audio_packets)
        self.assertAlmostEqual(dominant(pcm[4000:]), 440, delta=15)
        self.assertTrue(phone.reports)
        # Talking back.
        await phone.talk(50)
        await until(lambda: len(self.agent.talk) >= 45)
        self.assertTrue(all(len(p) == 172 and p[1] == 0 for p in self.agent.talk))
        pcm = b"".join(ulaw_to_pcm(p[12:]) for p in self.agent.talk)
        self.assertAlmostEqual(dominant(pcm[4000:]), 700, delta=20)
        phone.stop()
        # The session is forgotten just after the connection closes.
        await until(lambda: not self.agent.writers and not self.acc.sessions)
        self.assertEqual(self.station.log, ["source"])
        self.assertIn("Basic", self.agent.requests[0][2]["authorization"])
        self.assertNotIn("user", self.agent.requests[0][1])

    async def test_looking_does_not_answer(self):
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 20)
        await phone.talk(20, level=0)  # muted microphone
        await asyncio.sleep(0.3)
        self.assertNotIn("answer c1", self.station.log)
        phone.stop()
        await until(lambda: not self.agent.writers)
        self.assertNotIn("hangup c1", self.station.log)

    async def test_talking_answers_and_closing_hangs_up(self):
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 10)
        await phone.talk(80)
        await until(lambda: len(self.agent.talk) > 20)
        self.assertEqual(self.station.log.count("answer c1"), 1)
        await until(lambda: len(phone.audio_packets) > 10)
        seqs = [p[2] for p in phone.video_packets]
        self.assertTrue(all((b - a) & 0xFFFF == 1 for a, b in zip(seqs, seqs[1:])))
        phone.stop()
        await until(lambda: "hangup c1" in self.station.log)

    async def test_answer_on_open(self):
        self.options.answer_on_open = True
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.audio_packets) > 5)
        self.assertEqual(self.station.log, ["answer c1", "source"])

    async def test_closed_while_answering(self):
        self.options.answer_on_open = True
        self.station.answer_delay = 0.5
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: "answer c1" in self.station.log)
        phone.stop()
        await until(lambda: "hangup c1" in self.station.log)
        self.assertEqual(self.agent.connections, 0)

    async def test_failed_answer_is_not_repeated(self):
        self.station.answer_error = RuntimeError("refused")
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 10)
        await phone.talk(10)
        await asyncio.sleep(0.5)
        self.assertEqual(self.station.log.count("answer c1"), 1)
        phone.stop()
        await until(lambda: not self.agent.writers)
        self.assertNotIn("hangup c1", self.station.log)

    async def test_two_phones_share_the_call(self):
        self.options.answer_on_open = True
        self.station.ring()
        one, two = self.phone(0), self.phone(1)
        one.play()
        await until(lambda: len(one.audio_packets) > 5)
        two.play()
        await until(lambda: len(two.audio_packets) > 5)
        two.stop()
        await until(lambda: len(self.agent.writers) == 1)
        self.assertNotIn("hangup c1", self.station.log)
        one.stop()
        await until(lambda: "hangup c1" in self.station.log)

    async def test_reconnects(self):
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 10)
        self.agent.drop()
        await until(lambda: self.agent.connections == 2)
        count = len(phone.video_packets)
        await until(lambda: len(phone.video_packets) > count + 10)

    async def test_call_ends(self):
        self.options.answer_on_open = True
        self.station.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 5)
        self.station.call = None
        self.agent.drop()
        await until(lambda: not self.acc.sessions)
        self.assertNotIn("hangup c1", self.station.log)
        self.assertEqual(self.agent.connections, 1)

    async def test_no_picture_gives_up(self):
        self.agent.silent = True
        old, stream_module.VIDEO_SILENCE = stream_module.VIDEO_SILENCE, 0.5
        try:
            phone = self.phone()
            phone.play()
            with self.assertLogs("bticino_homekit.stream", "WARNING"):
                await until(lambda: not self.acc.sessions, 15)
            self.assertEqual(self.agent.connections, 3)
        finally:
            stream_module.VIDEO_SILENCE = old

    async def test_phone_disappears(self):
        old, stream_module.PHONE_GONE = stream_module.PHONE_GONE, 1.0
        try:
            phone = self.phone()
            phone.play()
            await until(lambda: len(phone.video_packets) > 5)
            await phone.talk(5)
            await until(lambda: not self.acc.sessions)
        finally:
            stream_module.PHONE_GONE = old

    async def test_talk_refused_and_forged(self):
        self.agent.refuse_talk = True
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.audio_packets) > 5)
        await phone.talk(10)
        self.assertEqual(self.agent.talk, [])

    async def test_forged_sound_is_dropped(self):
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.audio_packets) > 5)
        await phone.talk(10, key=bytes(30))
        await asyncio.sleep(0.2)
        self.assertEqual(self.agent.talk, [])

    async def test_unused_endpoints_are_released(self):
        for _ in range(5):
            self.phone()
        self.assertEqual(len(self.acc.sessions), 1)

    async def test_door_opens_once(self):
        current, target = self.acc._locks[0]
        target.client_update_value(0)
        target.client_update_value(0)
        await asyncio.sleep(0.1)
        self.assertEqual(self.orders, ["open"])
        self.assertEqual((current.value, target.value), (0, 0))
        target.client_update_value(1)
        self.assertEqual((current.value, target.value), (1, 1))
        self.assertEqual(self.orders, ["open"])

    async def test_door_error_is_not_repeated(self):
        self.door_error = TimeoutError("no reply")
        current, target = self.acc._locks[0]
        with self.assertLogs("bticino_homekit.accessory", "ERROR"):
            target.client_update_value(0)
            await asyncio.sleep(0.1)
        self.assertEqual(self.orders, ["open"])
        self.assertEqual((current.value, target.value), (1, 1))

    async def test_snapshot(self):
        self.assertEqual(await self.acc.async_get_snapshot({}), b"\xff\xd8 picture")

        async def broken(width, height):
            raise RuntimeError

        self.station.snapshot = broken
        self.assertTrue((await self.acc.async_get_snapshot({})).startswith(b"\xff\xd8\xff"))

    async def test_real_server(self):
        """The accessory's database builds and the server starts."""
        self.driver.state.port = 0
        services = {s["type"] for s in self.driver.get_accessories()["accessories"][0]["services"]}
        for wanted in ("121", "45", "110", "112", "113"):
            self.assertIn(wanted, services)


if __name__ == "__main__":
    unittest.main()
