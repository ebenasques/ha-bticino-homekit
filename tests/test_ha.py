"""Tests of the Home Assistant side with stand-ins for Home Assistant.

They check this integration's own logic, not that Home Assistant accepts it.
"""

import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from fakes import ROOT


def module(name, **content):
    mod = types.ModuleType(name)
    mod.__dict__.update(content)
    sys.modules[name] = mod
    return mod


class HAError(Exception):
    pass


CAMERA = {}
REGISTRY = {}
module("homeassistant").__path__ = []
module("homeassistant.components").__path__ = []
module("homeassistant.helpers").__path__ = []


async def _image(hass, entity, timeout):
    return NS(content=CAMERA["images"].pop(0) if len(CAMERA["images"]) > 1 else CAMERA["images"][0])


async def _source(hass, entity):
    return CAMERA.get("url")


module("homeassistant.components.camera", async_get_image=_image, async_get_stream_source=_source)
module("homeassistant.const", STATE_UNAVAILABLE="unavailable")
module("homeassistant.core", Event=dict, HomeAssistant=object, callback=lambda f: f)
module("homeassistant.exceptions", HomeAssistantError=HAError)
registry = module(
    "homeassistant.helpers.entity_registry",
    async_get=lambda hass: NS(async_get=REGISTRY.get),
    async_entries_for_config_entry=lambda reg, entry: list(REGISTRY.values()),
)
sys.modules["homeassistant.helpers"].entity_registry = registry

from bticino_homekit import station as station_module  # noqa: E402
from bticino_homekit.server import Driver  # noqa: E402


def entity(key, entity_id, unique, name=None):
    REGISTRY[key] = NS(id=key, entity_id=entity_id, domain=entity_id.split(".")[0], unique_id=unique,
                       name=name, original_name="Door unlock")


class Station(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        REGISTRY.clear()
        entity("a", "camera.unit", "st_unit_20_doorbell_camera")
        entity("b", "camera.main", "st_doorbell_camera")
        entity("c", "button.street", "st_unit_20_door", "Street")
        entity("d", "button.reboot", "st_reboot")
        CAMERA.update(images=[b"old"], url="rtsp://x")
        self.calls, self.rings, self.states = [], [], {"button.street": NS(state="unknown")}

        async def call(domain, service, data, blocking):
            self.calls.append((domain, service, data, blocking))

        entry = NS(data={"agent_host": "192.0.2.9"}, options={})
        self.hass = NS(async_create_task=lambda coro: asyncio.get_running_loop().create_task(coro), services=NS(async_call=call), states=self.states,
                       config_entries=NS(async_get_entry=lambda key: entry if key == "E" else None))
        self.st = station_module.HaStation(self.hass, "E", "camera.main", lambda: self.rings.append(1))

    def event(self, kind, call="c1", entry="E"):
        self.st._event(NS(data={"entry_id": entry, "event_type": kind, "call_id": call}))

    def test_finds(self):
        self.assertEqual(station_module.find_camera(self.hass, "E"), "camera.main")
        self.assertEqual(station_module.find_doors(self.hass, "E"), {"c": "Street"})

    async def test_call(self):
        self.event("doorbell_pressed", entry="other")
        self.assertIsNone(self.st.call)
        self.event("doorbell_pressed")
        self.event("doorbell_pressed")
        self.assertEqual(len(self.rings), 2)
        self.event("call_answered", "c0")
        self.assertFalse(self.st.call.answered)
        self.event("call_answered")
        self.assertTrue(self.st.call.answered)
        self.event("call_ended", "c0")
        self.assertIsNotNone(self.st.call)
        self.event("call_ended")
        self.assertIsNone(self.st.call)

    async def test_forgotten_ring(self):
        self.event("doorbell_pressed")
        self.st._ring_at -= 500
        self.assertIsNone(self.st.call)

    async def test_orders(self):
        self.event("doorbell_pressed")
        await self.st.answer("c1")
        self.assertTrue(self.st.call.answered)
        await self.st.hang_up("c1")
        await self.st.open_door("c")
        target = {"entity_id": "camera.main", "call_id": "c1"}
        self.assertEqual(self.calls, [
            ("bticino_c300x", "answer_call", target, True),
            ("bticino_c300x", "hangup_call", target, True),
            ("button", "press", {"entity_id": "button.street"}, True),
        ])

    async def test_door_missing(self):
        self.states["button.street"].state = "unavailable"
        for door in ("c", "gone"):
            with self.assertRaises(HAError):
                await self.st.open_door(door)
        self.assertEqual(self.calls, [])

    async def test_new_picture_after_ring(self):
        self.assertEqual(await self.st.snapshot(1, 1), b"old")
        self.event("doorbell_pressed")
        self.assertIsNone(await self.st.snapshot(1, 1))
        CAMERA["images"] = [b"new"]
        self.assertEqual(await self.st.snapshot(1, 1), b"new")

    async def test_last_visitor_is_known_without_an_earlier_request(self):
        self.event("doorbell_pressed")
        self.assertIsNone(await self.st.snapshot(1, 1))
        self.st._ring_at -= 60
        self.assertEqual(await self.st.snapshot(1, 1), b"old")

    async def test_recorder_address(self):
        self.assertEqual(self.st.recorder_source(), "rtsp://192.0.2.9:6554/doorbell-recorder")
        self.st._event(NS(data={"entry_id": "E", "event_type": "doorbell_pressed", "call_id": "c", "recorder_stream_path": "/rec"}))
        self.assertEqual(self.st.recorder_source(), "rtsp://192.0.2.9:6554/rec")

    async def test_no_address(self):
        CAMERA["url"] = None
        with self.assertRaises(HAError):
            await self.st.stream_source()


class Server(unittest.IsolatedAsyncioTestCase):
    async def test_identity_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            args = {"address": "127.0.0.1", "port": 0, "persist_file": f"{folder}/x.state",
                    "loop": asyncio.get_running_loop(), "advertise": False}
            first, second = Driver(lambda: None, **args), Driver(lambda: None, **args)
            self.assertEqual(first.state.mac, second.state.mac)
            self.assertFalse(second.state.paired)


class Texts(unittest.TestCase):
    def test_languages_match(self):
        def keys(value, path=""):
            if not isinstance(value, dict):
                return {path}
            return set().union(*(keys(v, f"{path}/{k}") for k, v in value.items()))

        base = json.loads((ROOT / "strings.json").read_text())
        for language in ("en", "ca", "es"):
            self.assertEqual(keys(json.loads((ROOT / "translations" / f"{language}.json").read_text())), keys(base))


if __name__ == "__main__":
    unittest.main()
