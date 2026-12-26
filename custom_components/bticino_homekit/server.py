"""The HomeKit server of one door station."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from pyhap.accessory_driver import AccessoryDriver
from pyhap.util import generate_mac


class Driver(AccessoryDriver):  # type: ignore[misc]
    """Reports pairing changes."""

    def __init__(self, on_pairing: Callable[[], None], **kwargs: Any) -> None:
        """Load the pairing, or start a new one. Runs in the executor."""
        self._on_pairing = on_pairing
        super().__init__(**kwargs)
        if Path(self.persist_file).exists():
            self.load()
        else:
            self.state.mac = generate_mac()
            self.persist()

    def pair(self, *args: Any, **kwargs: Any) -> bool:
        """An iPhone paired."""
        done = bool(super().pair(*args, **kwargs))
        if done:
            self._on_pairing()
        return done

    def unpair(self, *args: Any, **kwargs: Any) -> None:
        """A pairing was removed."""
        super().unpair(*args, **kwargs)
        self._on_pairing()
