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

# Seconds after a re-authentication within which the Reconciler must tell
# whether the hub restarted; after that the hub's report wins ("unknown").
# With a working time sync the first BroadcastDiagnostics comes 61-120 s
# after the hub's timer task starts, plus the failed sync tries of an
# unsynced tick (Sources/Event_Task.c:572-587, 642-643, 2562-2565; part 1,
# W3), so 75 s is too short.
VERDICT_CAP: Final = 210.0

# Seconds to wait for the hub to show a zone on (Power true) after a
# SetZoneProperties Power true: the re-assert after a restart, and step 1 of
# an off sent as on-then-off.
REASSERT_CONFIRM: Final = 10.0


@dataclass
class LegrandRFLCData:
    """Runtime data for the Legrand RFLC integration."""

    hub: Hub
    reconciler: Reconciler


type LegrandRFLCConfigEntry = ConfigEntry[LegrandRFLCData]
