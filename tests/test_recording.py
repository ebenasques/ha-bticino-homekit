"""Recording for HomeKit Secure Video, with real H.264, FFmpeg and HDS."""

import asyncio
import json
import os
import struct
import subprocess
import tempfile
import unittest
from fractions import Fraction
from functools import partial
from pathlib import Path

from fakes import FakeAgent, FakePhone, FakeStation, base64, until
from opus_ctypes import CtypesOpus

from pyhap import hds, tlv
from pyhap.accessory_driver import AccessoryDriver
from pyhap.hap_crypto import hap_hkdf
from pyhap.hds_protocol import EVENT, REQUEST, RESPONSE, Message
from pyhap.hksv_recording import (
    AudioCodecConfiguration, SelectedRecordingConfiguration, SupportedRecordingConfiguration,
    VideoAttributes, VideoCodecConfiguration, VideoCodecType,
)

from bticino_homekit import recording as recording_module
from bticino_homekit.accessory import Doorbell
from bticino_homekit.stream import Call, StreamOptions


def pictures():
    """Four seconds of 960x576 at 25 fps with a keyframe every 1.6 s, like the station's."""
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=960x576:rate=25", "-t", "3.2",
         "-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
         "-g", "40", "-sc_threshold", "0", "-x264-params", "aud=1:slices=1", "-f", "h264", "-"],
        check=True, capture_output=True).stdout
    frames = []
    for nal in raw.replace(b"\0\0\0\1", b"\0\0\1").split(b"\0\0\1")[1:]:
        if nal[0] & 31 == 9:
            frames.append([])
        else:
            frames[-1].append(nal)
    return frames


class Hub:
    """A home hub: sets HDS up, opens the recording and collects it."""

    def __init__(self, accessory, driver):
        self.acc, self.driver = accessory, driver
        self.fragments, self.closed, self.ended = [], None, False
        self.parts = b""
        self.times = []

    def char(self, service, name):
        return self.acc.get_service(service).get_characteristic(name)

    def enable(self, sound=False):
        selected = SelectedRecordingConfiguration(
            SupportedRecordingConfiguration(prebuffer_length_ms=0),
            VideoCodecConfiguration(VideoCodecType.H264, 1, 0, 2000, 4000, [VideoAttributes(1280, 720, 24)]),
            AudioCodecConfiguration())
        self.char("CameraRecordingManagement", "SelectedCameraRecordingConfiguration").client_update_value(
            base64.b64encode(selected.encode()).decode())
        self.char("CameraRecordingManagement", "RecordingAudioActive").client_update_value(int(sound))
        self.char("CameraRecordingManagement", "Active").client_update_value(1)

    async def open(self):
        secret, salt = os.urandom(32), os.urandom(32)
        self.driver.derive_session_key = lambda client, s, info: hap_hkdf(secret, s, info)
        request = tlv.encode(b"\1", b"\0", b"\2", b"\0", b"\3", salt, to_base64=True)
        reply = tlv.decode(self.acc.set_data_stream_transport(request, ("127.0.0.1", 1)), from_base64=True)
        port = struct.unpack("<H", tlv.decode(reply[b"\2"])[b"\1"])[0]
        encrypt, decrypt = hds.derive_session_keys(partial(hap_hkdf, secret), salt, reply[b"\3"])
        self.crypto = hds.HDSCrypto(decrypt, encrypt)
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)
        self.task = asyncio.create_task(self.read())
        self.replies = {}
        self.send(Message("control", REQUEST, "hello", {}, id=1))
        self.send(Message("dataSend", REQUEST, "open", {"target": "controller", "type": "ipcamera.recording", "streamId": 1}, id=2))
        await until(lambda: 2 in self.replies)
        return self.replies[2]

    def send(self, message):
        self.writer.write(self.crypto.encrypt_frame(message.encode()))

    async def read(self):
        buffer = bytearray()
        while data := await self.reader.read(65536):
            buffer += data
            while (frame := self.crypto.decrypt_frame(buffer)) is not None:
                message = Message.decode(frame)
                if message.kind == RESPONSE:
                    self.replies[message.id] = message
                elif message.kind == EVENT and message.topic == "close":
                    self.closed = message.message["reason"]
                elif message.kind == EVENT:
                    packet = message.message["packets"][0]
                    self.parts += packet["data"]
                    if packet["metadata"]["isLastDataChunk"]:
                        self.fragments.append(self.parts)
                        self.times.append(asyncio.get_running_loop().time())
                        self.parts = b""
                    self.ended = self.ended or message.message.get("endOfStream", False)

    async def close(self):
        if hasattr(self, "writer"):
            self.writer.close()
            self.task.cancel()


def probe(data):
    """What a player finds in the recording."""
    with tempfile.NamedTemporaryFile(suffix=".mp4") as file:
        file.write(data)
        file.flush()
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", file.name],
            check=True, capture_output=True).stdout)
        errors = subprocess.run(["ffmpeg", "-v", "error", "-i", file.name, "-fps_mode", "passthrough", "-enc_time_base", "demux", "-f", "null", "-"], capture_output=True).stderr
        times = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=dts", "-of", "csv=p=0", file.name],
                               capture_output=True).stdout.decode().replace(",", "").split()
        level = subprocess.run(["ffmpeg", "-i", file.name, "-af", "volumedetect", "-vn", "-f", "null", "-"], capture_output=True).stderr.decode()
    streams = {s["codec_type"]: s for s in info["streams"]}
    stamps = [int(t) for t in times]
    assert all(a < b for a, b in zip(stamps, stamps[1:])), "pictures out of order"
    # The first picture stays until the second: that time is the connection's, not the rate.
    base = Fraction(streams["video"]["time_base"])
    streams["video"]["packets"] = len(stamps)
    streams["video"]["rate"] = (len(stamps) - 2) / float((stamps[-1] - stamps[1]) * base)
    loud = float(level.split("max_volume: ")[1].split(" dB")[0])
    return streams["video"], streams["audio"], errors, loud


class Record(unittest.IsolatedAsyncioTestCase):
    mode = "copy"

    async def asyncSetUp(self):
        self.agent = FakeAgent()
        self.agent.frames = await asyncio.to_thread(pictures)
        await self.agent.start()
        self.station = FakeStation(self.agent)
        self.dir = tempfile.TemporaryDirectory()
        self.orders, self.phones = [], []
        self.options = StreamOptions()
        self.driver, self.acc = self.build(self.mode)
        await self.acc.run()
        self.hub = Hub(self.acc, self.driver)

    def build(self, mode, name="state"):
        driver = AccessoryDriver(address="127.0.0.1", port=0, advertise=False, loop=asyncio.get_running_loop(),
                                 persist_file=str(Path(self.dir.name) / name))

        async def open_door():
            self.orders.append("open")

        acc = Doorbell(driver, "Door", self.station, self.options, "127.0.0.1", [("Street", open_door)],
                       codec_factory=CtypesOpus, record_mode=mode)
        driver.add_accessory(acc)
        return driver, acc

    async def asyncTearDown(self):
        await self.hub.close()
        await self.acc.stop()
        for phone in self.phones:
            phone.close()
        await self.agent.stop()
        self.dir.cleanup()
        self.assertEqual(self.orders, [])

    def ring(self):
        self.station.ring()
        self.acc.ring()

    def hang_up(self):
        self.station.call = None
        self.agent.ringing = False

    def phone(self):
        phone = FakePhone(self.acc, CtypesOpus())
        self.phones.append(phone)
        phone.setup()
        return phone

    async def test_ring_is_recorded(self):
        self.hub.enable()
        motion = self.hub.char("MotionSensor", "MotionDetected")
        self.ring()
        await until(lambda: motion.value is True)
        started = asyncio.get_running_loop().time()
        self.assertEqual((await self.hub.open()).message["status"], 0)
        await until(lambda: len(self.hub.fragments) >= 4, 12)
        self.assertLess(self.hub.times[1] - started, 4)
        self.assertEqual(self.station.log, ["recorder"] * 2)  # never the address that starts the camera
        self.hang_up()
        await until(lambda: self.hub.ended, 6)
        await until(lambda: motion.value is False)
        report = json.loads(json.dumps(self.acc.recording_report()))
        self.assertTrue(report["active"] and report["listening"] and report["format"])
        self.assertTrue(any("hub asks for recording 1" in e for e in report["events"]), report)
        await until(lambda: any("recording 1 complete" in e for e in self.acc.recording_report()["events"]))
        self.assertIsNone(self.hub.closed)
        self.assertIn(b"moov", self.hub.fragments[0])
        self.assertTrue(all(f[4:8] == b"moof" for f in self.hub.fragments[1:-1]))
        video, audio, errors, loud = await asyncio.to_thread(probe, b"".join(self.hub.fragments))
        self.assertEqual(errors, b"")
        self.assertEqual((video["codec_name"], video["width"], video["height"]), ("h264", 960, 576))
        self.assertEqual((audio["codec_name"], audio["sample_rate"], audio["channels"]), ("aac", "32000", 1))
        self.assertLess(loud, -80)
        self.assertEqual(int(video["nb_read_frames"]), video["packets"])
        self.assertAlmostEqual(video["rate"], 25, delta=1)
        self.assertAlmostEqual(float(audio["duration"]), float(video["duration"]), delta=0.8)
        await until(lambda: not self.agent.writers)

    async def answered(self, sound):
        """Ring, watch, talk: the recording must not be in the way."""
        self.hub.enable(sound)
        self.ring()
        await self.hub.open()
        await until(lambda: len(self.hub.fragments) >= 2, 8)
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 20)
        self.assertEqual(self.agent.paths and list(self.agent.paths.values()), ["doorbell-video"])
        await phone.talk(60)
        await until(lambda: len(self.agent.talk) > 10 and len(phone.audio_packets) > 10)
        self.assertEqual(self.station.log.count("answer c1"), 1)
        self.assertEqual(list(self.agent.paths.values()), ["doorbell"])
        count = len(self.hub.fragments)
        await until(lambda: len(self.hub.fragments) >= count + 2, 8)
        phone.stop()
        await until(lambda: self.hub.ended, 6)
        return await asyncio.to_thread(probe, b"".join(self.hub.fragments))

    async def test_answering_works_and_sound_is_recorded(self):
        video, audio, errors, loud = await self.answered(True)
        self.assertEqual(errors, b"")
        self.assertGreater(loud, -25)
        self.assertAlmostEqual(float(audio["duration"]), float(video["duration"]), delta=0.8)

    async def test_no_sound_unless_wanted(self):
        *_, errors, loud = await self.answered(False)
        self.assertEqual(errors, b"")
        self.assertLess(loud, -80)

    async def test_answered_elsewhere_frees_the_station(self):
        self.hub.enable()
        self.ring()
        await self.hub.open()
        await until(lambda: self.agent.paths)
        self.station.call.answered = True
        await until(lambda: not self.agent.writers, 2)
        await self.station.stream_source()

    async def test_no_call_never_starts_the_camera(self):
        self.hub.enable()
        await self.hub.open()
        await until(lambda: self.hub.closed is not None)
        self.assertEqual((self.station.log, self.agent.connections), ([], 0))

    async def test_off_until_the_hub_enables_it(self):
        self.ring()
        self.assertEqual((await self.hub.open()).message["status"], 1)
        self.assertTrue(any("refused" in e for e in self.acc.recording_report()["events"]))
        await until(lambda: self.acc._picture.done())
        self.assertEqual(self.station.log, ["recorder"])  # only the first picture
        await until(lambda: not self.agent.writers)

    async def test_station_not_ready_at_once(self):
        self.agent.ringing = False
        self.hub.enable()
        self.ring()
        await self.hub.open()
        await asyncio.sleep(1)
        self.agent.ringing = True
        await until(lambda: len(self.hub.fragments) >= 2, 8)

    async def test_no_picture_ends_it(self):
        self.agent.silent = True
        old, recording_module.SILENCE = recording_module.SILENCE, 1
        try:
            self.hub.enable()
            self.ring()
            with self.assertLogs("bticino_homekit.recording", "WARNING"):
                await self.hub.open()
                await until(lambda: self.hub.closed is not None)
        finally:
            recording_module.SILENCE = old
        await until(lambda: not self.agent.writers)

    async def test_hub_leaves(self):
        self.hub.enable()
        self.ring()
        await self.hub.open()
        await until(lambda: self.hub.fragments, 8)
        await self.hub.close()
        await until(lambda: not self.agent.writers)
        self.assertEqual(self.acc._tap.recordings, [])

    async def test_camera_off(self):
        self.hub.enable()
        self.ring()
        phone = self.phone()
        phone.play()
        await until(lambda: len(phone.video_packets) > 5)
        self.hub.char("CameraOperatingMode", "HomeKitCameraActive").client_update_value(0)
        await until(lambda: not self.agent.writers)
        self.assertNotEqual(await self.acc.async_get_snapshot({}), b"\xff\xd8 picture")
        self.assertEqual((await self.hub.open()).message["status"], 1)
        phone = self.phone()
        phone.play()
        await asyncio.sleep(0.3)
        self.assertFalse(self.agent.writers)

    def only_old_pictures(self):
        async def snapshot(width, height):
            return None

        self.station.snapshot = snapshot

    async def test_first_picture_comes_from_the_call(self):
        self.only_old_pictures()
        loop = asyncio.get_running_loop()
        self.ring()
        started = loop.time()
        image = await self.acc.async_get_snapshot({})
        self.assertLess(loop.time() - started, 2.4)
        with tempfile.NamedTemporaryFile(suffix=".jpg") as file:
            file.write(image)
            file.flush()
            size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", file.name],
                                  capture_output=True, check=True).stdout.decode().strip()
        self.assertEqual(size, "mjpeg,960,576")
        self.assertTrue(any("from the call" in e for e in self.acc.recording_report()["events"]))
        await until(lambda: not self.agent.writers)
        self.assertEqual(self.acc._tap.recordings, [])

    async def test_no_first_picture_holds_nothing_up(self):
        self.only_old_pictures()
        self.agent.silent = True
        loop = asyncio.get_running_loop()
        self.ring()
        started = loop.time()
        images = await asyncio.gather(*(self.acc.async_get_snapshot({}) for _ in range(2)))
        self.assertLess(loop.time() - started, 3)
        self.assertEqual(images[0], await self.acc._no_picture())
        started = loop.time()
        await self.acc.async_get_snapshot({})
        self.assertLess(loop.time() - started, 0.5)
        self.hang_up()
        await until(lambda: self.acc._picture.done() and not self.agent.writers)

    async def test_first_picture_gives_way_to_a_view(self):
        self.agent.silent = True
        self.ring()
        await until(lambda: self.agent.paths)
        phone = self.phone()
        phone.play()
        await until(lambda: list(self.agent.paths.values()) == ["doorbell-video"])
        self.agent.silent = False
        await until(lambda: self.acc._picture.done())
        self.assertTrue(self.acc._picture.result().startswith(b"\xff\xd8"))

    async def test_numbers_of_the_other_services_stay(self):
        def numbers(driver):
            return {(s["type"], s["iid"]): [(c["type"], c["iid"]) for c in s["characteristics"]]
                    for s in driver.get_accessories()["accessories"][0]["services"]}

        without, _ = self.build("off", "other")
        old, new = numbers(without), numbers(self.driver)
        self.assertEqual({k: new.get(k) for k in old}, old)
        self.assertGreater(len(new), len(old))
        self.assertNotIn("204", {k[0] for k in old})

    async def test_choice_survives_a_restart(self):
        self.hub.enable()
        await asyncio.sleep(0.2)
        await self.acc.stop()
        self.driver.persist()
        driver = AccessoryDriver(address="127.0.0.1", port=0, advertise=False, loop=asyncio.get_running_loop(),
                                 persist_file=self.driver.persist_file)
        driver.load()
        again = Doorbell(driver, "Door", self.station, self.options, "127.0.0.1", [], codec_factory=CtypesOpus, record_mode="copy")
        driver.add_accessory(again)
        self.assertTrue(again.recording_active)
        self.assertIsNotNone(again.selected_recording_configuration)


class Pieces(unittest.IsolatedAsyncioTestCase):
    async def test_everybody_waits_for_the_goodbye(self):
        done = []

        async def connection():
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.3)  # TEARDOWN
                done.append(True)

        recording = recording_module.Recording(None, recording_module.Tap(), Call("c", False), None)
        recording._own = asyncio.create_task(connection())
        await asyncio.sleep(0)
        first = asyncio.create_task(recording.release())
        await asyncio.sleep(0.1)
        await recording.release()
        self.assertEqual(done, [True])
        await first
        self.assertIsNone(recording._own)

    def test_clock_steps(self):
        """A clock that jumps must not fill the recording with silence."""
        for step in (-100000, 2**31 - 5, 10**8):
            tags = []
            flv = recording_module.Flv(tags.append, sound=True)

            def rtp(kind, stamp, payload):
                return struct.pack("!BBHII", 0x80, 0x80 | kind, 0, stamp & 0xFFFFFFFF, 1) + payload

            for nal in (b"\x67\x42\x80\x1f\0", b"\x68\1\2"):
                flv.video(rtp(96, 200000, nal)[:1] + b"\x60" + rtp(96, 200000, nal)[2:])
            for index in range(6):
                jump = step if index > 2 else 0
                flv.audio(rtp(0, 200000 + index * 160 + jump, b"\0" * 160))
                flv.video(rtp(96, 200000 + index * 3600 + jump * 20, b"\x65" + b"\1" * 20))
            self.assertLess(sum(map(len, tags)), 20000)
            times = [int.from_bytes(t[4:7], "big") | t[7] << 24 for t in tags[1:] if t[0] == 9]
            self.assertEqual(times, sorted(times))
            self.assertLess(times[-1], 2000)
            self.assertEqual(len(times), 7)  # the configuration and six pictures


class Convert(Record):
    """The same recording, converted to exactly what the hub chose."""

    mode = "convert"

    async def test_ring_is_recorded(self):
        self.hub.enable()
        self.ring()
        await self.hub.open()
        await until(lambda: len(self.hub.fragments) >= 3, 15)
        self.hang_up()
        await until(lambda: self.hub.ended, 6)
        video, _, errors, _ = await asyncio.to_thread(probe, b"".join(self.hub.fragments))
        self.assertEqual(errors, b"")
        self.assertEqual((video["width"], video["height"], video["profile"]), (1280, 720, "Main"))


for inherited in [n for n in dir(Record) if n.startswith("test_") and n != "test_ring_is_recorded"]:
    setattr(Convert, inherited, None)

if __name__ == "__main__":
    unittest.main()
