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
# With a working time sync the boot's clock is already synced, so the first
# proof is the first BroadcastDiagnostics: 61-120 s after the hub's timer
# task starts, more when a tick first tries to sync (Sources/Event_Task.c:
# 572-587, 642-643, 2562-2565). The cap must stay well above two minutes.
# An unsynced hub makes up to 4 sync tries before each tick's broadcasts,
# each resolving the time servers' names up to 3 times (Sources/
# Event_Task.c:578, Includes/defines.h:325); when those get no answer the
# first counters (R4) can come after the cap, and the verdict is "unknown".
VERDICT_CAP: Final = 210.0

# Seconds to wait for the hub to show a zone on (Power true) after a
# SetZoneProperties Power true: the re-assert after a restart, and step 1 of
# an off sent as on-then-off.
REASSERT_CONFIRM: Final = 10.0

# The verdict cap while the baseline is the one saved before an HA restart
# or entry reload and it has a firstSystemTime: then R3 decides at the
# hub's first BroadcastDiagnostics, however late, so the held zones wait
# for it. A hub that boots while no DNS server answers sends its first
# broadcasts only after 4 sync tries (Sources/Event_Task.c:572-587), each
# resolving pool.ntp.org and www.nist.gov up to 3 times (Sources/
# Event_Task.c:986-989, 819-822, Includes/defines.h:325) with up to 40 s per
# resolution (MQX/rtcs/source/if/dnsutil.c:837, MQX/rtcs/source/include/
# dns.h:84): 960 s per tick, plus up to a minute before the first tick.
RESTORED_VERDICT_CAP: Final = 1800.0

# Seconds a change of what HA shows waits before it is written to the
# store; later changes push the write back, up to SAVE_MAX_DELAY after the
# first change not written. A power cut can lose that much.
SAVE_DELAY: Final = 3.0
SAVE_MAX_DELAY: Final = 30.0


@dataclass
class LegrandRFLCData:
    """Runtime data for the Legrand RFLC integration."""

    hub: Hub
    reconciler: Reconciler
    # The hub's device registry id: each zone device is connected via it.
    hub_device_id: str | None = None


type LegrandRFLCConfigEntry = ConfigEntry[LegrandRFLCData]
