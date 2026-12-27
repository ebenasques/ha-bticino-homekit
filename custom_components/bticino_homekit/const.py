"""Constants."""

from typing import Final

DOMAIN: Final = "bticino_homekit"
BTICINO_DOMAIN: Final = "bticino_c300x"
BTICINO_EVENT: Final = "bticino_c300x_agent_event_received"

STATION_PORT: Final = 6554
RECORDER_PATH: Final = "/doorbell-recorder"

CONF_BTICINO_ENTRY: Final = "bticino_entry"
CONF_DOORS: Final = "doors"
CONF_ANSWER: Final = "answer"
CONF_TALK_GAIN: Final = "talk_gain"

CONF_RECORD: Final = "record"

ANSWER_ON_TALK: Final = "on_talk"
ANSWER_ON_OPEN: Final = "on_open"

RECORD_OFF: Final = "off"
RECORD_COPY: Final = "copy"
RECORD_CONVERT: Final = "convert"

FIRST_PORT: Final = 21080
