"""BTicino door station in the Apple Home app, with sound in both directions."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path

from homeassistant.components import network, persistent_notification, zeroconf
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_NAME, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.translation import async_get_translations

from .accessory import Doorbell
from .const import (
    ANSWER_ON_OPEN,
    CONF_ANSWER,
    CONF_BTICINO_ENTRY,
    CONF_DOORS,
    CONF_RECORD,
    CONF_TALK_GAIN,
    DOMAIN,
    RECORD_OFF,
)
from .server import Driver
from .station import HaStation, find_camera, find_doors
from .stream import StreamOptions

_LOGGER = logging.getLogger(__name__)


@dataclass
class Runtime:
    """What a loaded entry holds."""

    driver: Driver
    accessory: Doorbell


type HomeKitEntry = ConfigEntry[Runtime]


def _state_file(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(STORAGE_DIR, f"{DOMAIN}.{entry_id}.state"))


async def async_setup_entry(hass: HomeAssistant, entry: HomeKitEntry) -> bool:
    """Start the HomeKit server."""
    bticino_id = entry.data[CONF_BTICINO_ENTRY]
    bticino = hass.config_entries.async_get_entry(bticino_id)
    if bticino is None or bticino.state is not ConfigEntryState.LOADED:
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="not_loaded")
    camera = find_camera(hass, bticino_id)
    if camera is None:
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="no_camera")

    address = await network.async_get_source_ip(hass)
    zeroconf_instance = await zeroconf.async_get_async_instance(hass)
    texts = await async_get_translations(
        hass, hass.config.language, "exceptions", [DOMAIN]
    )
    notification = f"{DOMAIN}_{entry.entry_id}"

    @callback
    def show_code() -> None:
        """Show the pairing code while nobody is paired."""
        if driver.state.paired:
            persistent_notification.async_dismiss(hass, notification)
            return
        key = f"component.{DOMAIN}.exceptions.pairing_code.message"
        text = texts.get(key, "Pairing code for the Home app: {code}")
        persistent_notification.async_create(
            hass,
            text.replace("{code}", driver.state.pincode.decode()),
            entry.title,
            notification,
        )

    def create() -> Driver:
        return Driver(
            show_code,
            loop=hass.loop,
            address=address,
            port=entry.data[CONF_PORT],
            persist_file=str(_state_file(hass, entry.entry_id)),
            async_zeroconf_instance=zeroconf_instance,
        )

    driver = await hass.async_add_executor_job(create)

    station = HaStation(hass, bticino_id, camera, lambda: accessory.ring())
    names = find_doors(hass, bticino_id)
    doors = []
    for door in entry.options.get(CONF_DOORS, []):
        if door in names:
            doors.append((names[door], lambda door=door: station.open_door(door)))
        else:
            _LOGGER.warning("A configured door no longer exists; check the options")
    accessory = Doorbell(
        driver,
        entry.data[CONF_NAME],
        station,
        StreamOptions(
            answer_on_open=entry.options.get(CONF_ANSWER) == ANSWER_ON_OPEN,
            talk_gain=entry.options.get(CONF_TALK_GAIN, 1.0),
        ),
        address,
        doors,
        record_mode=entry.options.get(CONF_RECORD, RECORD_OFF),
        ffmpeg=get_ffmpeg_manager(hass).binary,
    )
    accessory.set_info_service(
        manufacturer="BTicino",
        model="Classe 300X/100X",
        serial_number=entry.entry_id[-12:],
        firmware_revision="0.2.2",
    )
    await hass.async_add_executor_job(driver.add_accessory, accessory)  # reads a file
    try:
        await driver.async_start()
    except OSError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="port_in_use",
            translation_placeholders={"port": str(entry.data[CONF_PORT])},
        ) from err
    entry.runtime_data = Runtime(driver, accessory)
    entry.async_on_unload(station.listen())

    async def stop(_: Event) -> None:
        await driver.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))
    show_code()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HomeKitEntry) -> bool:
    """Stop the HomeKit server."""
    await entry.runtime_data.driver.async_stop()
    persistent_notification.async_dismiss(hass, f"{DOMAIN}_{entry.entry_id}")
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HomeKitEntry) -> None:
    """Forget the pairing."""
    path = _state_file(hass, entry.entry_id)
    await hass.async_add_executor_job(lambda: path.unlink(missing_ok=True))
