"""Constants for the Legrand RFLC integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from homeassistant.config_entries import ConfigEntry

from .hub import Hub

if TYPE_CHECKING:
    from .reconcile import Reconciler

DOMAIN: Final = "legrand_rflc"

# Seconds to wait for the hub to reply to a command.
COMMAND_TIMEOUT: Final = 5.0

# Seconds to wait for the zone reports of a refresh after (re)authentication
# before asking again for the missing zones, and again before giving up.
REFRESH_RETRY: Final = 10.0


@dataclass
class LegrandRFLCData:
    """Runtime data for the Legrand RFLC integration."""

    hub: Hub
    reconciler: Reconciler


type LegrandRFLCConfigEntry = ConfigEntry[LegrandRFLCData]
