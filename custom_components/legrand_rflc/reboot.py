"""Decide whether the LC7001 hub restarted between two TCP sessions.

Pure module: no Home Assistant imports, no I/O, no timers. The Reconciler
feeds it the frames of each session and asks for a verdict.

A Marker collects what one session saw of the hub's boot: MCUID, CurrentTime
(with the monotonic time it was received), EffectiveTimeZone,
firstSystemTime, the jansson Malloc_Count:/Free_Count: counters and whether a
restart was announced. Every field starts as None, meaning unknown: None is
never read as 0, and 0 is a value (firstSystemTime 0 means "not synced since
boot").

decide(baseline, candidate) compares the marker of the last trusted session
with the marker of the current one. The first decisive tier wins:

* R0 different MCUID: "unknown" (a different hub);
* R1 the baseline session saw a restart announcement: "rebooted";
* R2 the clock went from synced to a freshly seeded one: "rebooted";
* R3 firstSystemTime known and nonzero in the baseline: equal means
  "not_rebooted", any other value "rebooted";
* R4 both jansson counters went backwards: "rebooted".

Otherwise it returns (None, None): undecided. The Reconciler's cap turns
that into "unknown".

"rebooted" is the only verdict that makes the integration transmit (it
re-asserts the zones the hub forgot), so every tier that yields it is
limited to what the firmware cannot produce without a reset. When in doubt
a tier does not decide, and the hub's report wins. (A zone saved as
forgotten at a restart before an HA restart, and never re-asserted, is
re-asserted on "not_rebooted" too: either verdict means the same hub,
which still believes it off. See reconcile.py.)

Firmware citations are relative to "sept 2026 - 4.7.x/Embedded/" of the
LC7001 4.7.x source; "MQX/..." is relative to "sept 2026 - 4.7.x/".
Seqno, PingSeq, connectionSequenceNum and FirstTimeRecorded are never used:
Seqno is one global wrapping uint16 shared by debug, memory and diagnostics
frames (Includes/globals.h:352), PingSeq restarts with every connection
(Sources/Socket_Task.c:524, 3356), connectionSequenceNum is a cloud state
code (Sources/Eliot_Common.c:336) and FirstTimeRecorded is kept in flash.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

# ---- verdicts and tiers ----

REBOOTED: Final = "rebooted"
NOT_REBOOTED: Final = "not_rebooted"
UNKNOWN: Final = "unknown"

TIER_MCUID: Final = "R0"
TIER_ANNOUNCED: Final = "R1"
TIER_SEEDED_CLOCK: Final = "R2"
TIER_FIRST_SYNC: Final = "R3"
TIER_COUNTERS: Final = "R4"

# ---- firmware constants ----

# Every boot seeds the MQX clock with DEFAULT_SYSTEM_TIME = MIN_SYSTEM_TIME
# (Sources/Event_Task.c:2591-2593, Includes/defines.h:159-161).
SEEDED_TIME: Final = 1429810320

# JSA_VALID_TIME_MIN, the firmware's own "the clock has been set" threshold
# (Includes/typedefs.h:82). A CurrentTime below it: not synced since boot.
VALID_TIME_MIN: Final = 1575158400

# The jansson counters are unsigned 32-bit (Sources/jansson/memory.c:23-24);
# a baseline value this close to 2**32 may wrap without a reset.
COUNTER_LIMIT: Final = 2**32
COUNTER_WRAP_GUARD: Final = COUNTER_LIMIT - 2**24

# A seeded clock reads as 2015-04-23 local time, inside DST, so the first
# minute tick can add 3600 s to the offset of a hub that booted in standard
# time (Sources/Event_Task.c:2440-2450), or take 3600 s off a hub with DST
# disabled that booted in DST (Sources/Event_Task.c:2487-2499). Either moves
# the seeded uptime by one hour.
DST_SHIFT: Final = 3600
# Hub clock and HA monotonic clock drift, whole-second CurrentTime, network
# latency.
CLOCK_TOLERANCE: Final = 60
SEEDED_SLACK: Final = DST_SHIFT + CLOCK_TOLERANCE

# ---- frame keys ----

_SERVICE: Final = "Service"
_PROPERTY_LIST: Final = "PropertyList"
_CURRENT_TIME: Final = "CurrentTime"
_EFFECTIVE_TIME_ZONE: Final = "EffectiveTimeZone"
_FIRST_SYSTEM_TIME: Final = "firstSystemTime"
_MCUID: Final = "MCUID"
# The trailing colons are part of the key names (Sources/Event_Task.c:285-286).
_MALLOC_COUNT: Final = "Malloc_Count:"
_FREE_COUNT: Final = "Free_Count:"
_CONTEXT: Final = "Context"
_DEBUG_STR: Final = "DebugStr"
_NUMBER: Final = "Number"

_REPORT_SYSTEM_PROPERTIES: Final = "ReportSystemProperties"
_SYSTEM_PROPERTIES_CHANGED: Final = "SystemPropertiesChanged"
_PING: Final = "ping"
_BROADCAST_MEMORY: Final = "BroadcastMemory"
_BROADCAST_DIAGNOSTICS: Final = "BroadcastDiagnostics"

# Services whose CurrentTime is mqx - effectiveGmtOffsetSeconds, i.e. UTC
# once synced (Sources/Socket_Task.c:8336 inside PropertyList for the first
# two; top level Sources/Socket_Task.c:3355, Sources/Event_Task.c:301, 484).
# EliotErrors is not listed: its CurrentTime is the local MQX time
# (Sources/Eliot_Common.c:37, Sources/Eliot_REST_Task.c:136-141).
_PROPERTY_LIST_SERVICES: Final = frozenset(
    {_REPORT_SYSTEM_PROPERTIES, _SYSTEM_PROPERTIES_CHANGED}
)
_TOP_LEVEL_SERVICES: Final = frozenset(
    {_PING, _BROADCAST_MEMORY, _BROADCAST_DIAGNOSTICS}
)

# ---- debug frames ----

# broadcastDebug() builds Context as "%06dDebug %s" from a per-boot counter
# and a constant tag, or "%06dDebug" with no tag; DebugStr is the text or
# "null-string" (Sources/Event_Task.c:146-192). The frame has no Service.
_DEBUG_CONTEXT: Final = re.compile(r"(\d+)Debug(?: (.*))?", re.DOTALL)

RESTART_WATCHDOG: Final = "watchdog"
RESTART_SYSTEM: Final = "system_restart"
RESTART_FIRMWARE_INSTALL: Final = "firmware_install"
RESTART_FORCED: Final = "forced_restart"

_WATCHDOG_TAG: Final = "Watchdog:"
_WATCHDOG_REBOOT: Final = "Task has stalled - REBOOT"
_WATCHDOG_NORMAL: Final = "All task counters are normal"
_SOCKET_TASK_TAG: Final = "Socket_Task"
_SYSTEM_RESTART: Final = "SYSTEM RESTART"
_INSTALL_TAG: Final = "UPDATE_COMMAND_INSTALL_FIRMWARE"
_INSTALL_RETURNED: Final = "InstallFirmwareToFlash() returned code"
_FORCED_RESTART_TAG: Final = "restartSystemTimer failed - Forcing restart"


class DebugFrame(NamedTuple):
    """A broadcastDebug() frame: tag, DebugStr and Number."""

    tag: str
    text: str | None
    number: int | None


@dataclass(slots=True)
class Marker:
    """What one session saw of the hub's current boot; None is unknown."""

    mcuid: str | None = None
    current_time: int | None = None
    # time.monotonic() when current_time was received.
    current_time_monotonic: float | None = None
    effective_tz: int | None = None
    first_system_time: int | None = None
    malloc_count: int | None = None
    free_count: int | None = None
    # A restart announcement (see restart_kind) was seen in this session.
    announced_restart: bool = False


# ---- reading frames ----


def _int(value: Any) -> int | None:
    """Return value if it is a JSON integer (bool excluded), else None."""
    return value if type(value) is int else None


def _unsigned32(value: Any) -> int | None:
    """Return value if it is a JSON integer in 0 .. 2**32 - 1, else None."""
    number = _int(value)
    return number if number is not None and 0 <= number < COUNTER_LIMIT else None


def parse_debug(message: Mapping[str, Any]) -> DebugFrame | None:
    """Return the DebugFrame of a broadcastDebug() frame, else None."""
    if not isinstance(message, Mapping) or _SERVICE in message:
        return None
    context = message.get(_CONTEXT)
    if not isinstance(context, str):
        return None
    match = _DEBUG_CONTEXT.fullmatch(context)
    if match is None:
        return None
    text = message.get(_DEBUG_STR)
    return DebugFrame(
        tag=match.group(2) or "",
        text=text if isinstance(text, str) else None,
        number=_int(message.get(_NUMBER)),
    )


def restart_kind(debug: DebugFrame | Mapping[str, Any] | None) -> str | None:
    """Return which restart a debug frame announces, or None.

    Only frames that the firmware follows with an unconditional reset count
    (see R1 in decide). Tags are compile-time constants; DebugStr can carry
    other text (Sources/Socket_Task.c:3557), so it is compared exactly and
    never searched.
    """
    if debug is not None and not isinstance(debug, DebugFrame):
        debug = parse_debug(debug)
    if debug is None:
        return None
    tag, text, _number = debug
    if tag == _WATCHDOG_TAG and text == _WATCHDOG_REBOOT:
        return RESTART_WATCHDOG
    if tag == _SOCKET_TASK_TAG and text == _SYSTEM_RESTART:
        return RESTART_SYSTEM
    if tag == _INSTALL_TAG and text == _INSTALL_RETURNED:
        return RESTART_FIRMWARE_INSTALL
    if tag.startswith(_FORCED_RESTART_TAG):
        return RESTART_FORCED
    return None


def is_restart_announcement(debug: DebugFrame | Mapping[str, Any] | None) -> bool:
    """Return True if the debug frame (or raw message) announces a reset."""
    return restart_kind(debug) is not None


def is_watchdog_normal(debug: DebugFrame | Mapping[str, Any] | None) -> bool:
    """Return True for the 5-minute "All task counters are normal" frame.

    Sources/RFM100_Tasks.c:1723-1730. Its absence for more than about
    5 minutes means the watchdog has counted a stalled task.
    """
    if debug is not None and not isinstance(debug, DebugFrame):
        debug = parse_debug(debug)
    return (
        debug is not None
        and debug.tag == _WATCHDOG_TAG
        and debug.text == _WATCHDOG_NORMAL
    )


def update(marker: Marker, message: Mapping[str, Any], monotonic: float) -> bool:
    """Read the marker fields of message into marker, in place.

    monotonic is time.monotonic() when the message was received. Fields the
    message does not carry are left as they are. Returns True if the message
    set at least one field (announced_restart included).
    """
    if not isinstance(message, Mapping):
        return False
    service = message.get(_SERVICE)
    if service is not None and not isinstance(service, str):
        return False
    debug: DebugFrame | None = None
    if service in _PROPERTY_LIST_SERVICES:
        properties = message.get(_PROPERTY_LIST)
        if not isinstance(properties, Mapping):
            return False
        source: Mapping[str, Any] = properties
    elif service in _TOP_LEVEL_SERVICES:
        source = message
    elif service is None and (debug := parse_debug(message)) is not None:
        # CurrentTime of a debug frame: Sources/Event_Task.c:188.
        source = message
    else:
        return False

    changed = False
    if (current_time := _int(source.get(_CURRENT_TIME))) is not None:
        marker.current_time = current_time
        marker.current_time_monotonic = monotonic
        changed = True
    if service in _PROPERTY_LIST_SERVICES:
        # EffectiveTimeZone: Sources/Socket_Task.c:8313.
        if (tz := _int(source.get(_EFFECTIVE_TIME_ZONE))) is not None:
            marker.effective_tz = tz
            changed = True
    elif service == _BROADCAST_DIAGNOSTICS:
        # Sources/Event_Task.c:331, 336-337.
        first = _unsigned32(source.get(_FIRST_SYSTEM_TIME))
        if first is not None:
            marker.first_system_time = first
            changed = True
        mcuid = source.get(_MCUID)
        if isinstance(mcuid, str) and mcuid:
            marker.mcuid = mcuid
            changed = True
    elif service == _BROADCAST_MEMORY:
        # Sources/Event_Task.c:285-286.
        if (malloc_count := _unsigned32(source.get(_MALLOC_COUNT))) is not None:
            marker.malloc_count = malloc_count
            changed = True
        if (free_count := _unsigned32(source.get(_FREE_COUNT))) is not None:
            marker.free_count = free_count
            changed = True
    elif debug is not None and is_restart_announcement(debug):
        marker.announced_restart = True
        changed = True
    return changed


# ---- the verdict ----


def seeded_uptime(marker: Marker) -> int | None:
    """Seconds the MQX clock has run since its boot seed, or None.

    CurrentTime is mqx - EffectiveTimeZone, so mqx - seed is
    CurrentTime - SEEDED_TIME + EffectiveTimeZone. It is the uptime only
    while the clock is still seeded (CurrentTime < VALID_TIME_MIN), give or
    take DST_SHIFT.
    """
    if marker.current_time is None or marker.effective_tz is None:
        return None
    return marker.current_time - SEEDED_TIME + marker.effective_tz


def _seeded_since(baseline: Marker, candidate: Marker) -> bool:
    """R2: the clock was synced in the baseline and is freshly seeded now."""
    if baseline.current_time is None or baseline.current_time < VALID_TIME_MIN:
        return False
    if candidate.current_time is None or candidate.current_time >= VALID_TIME_MIN:
        return False
    # A seeded clock with a sync already recorded in this boot is not a
    # seeded clock: leave it to R3.
    if candidate.first_system_time is not None and candidate.first_system_time:
        return False
    # The candidate must look like a clock seeded after the baseline's last
    # CurrentTime: a time sync can also write a pre-2019 time (see decide),
    # but not one this close to the seed.
    uptime = seeded_uptime(candidate)
    if (
        uptime is None
        or baseline.current_time_monotonic is None
        or candidate.current_time_monotonic is None
    ):
        return False
    elapsed = candidate.current_time_monotonic - baseline.current_time_monotonic
    return -SEEDED_SLACK <= uptime <= elapsed + SEEDED_SLACK


def _counters_restarted(baseline: Marker, candidate: Marker) -> bool:
    """R4: both jansson counters went backwards, away from a wrap."""
    for old, new in (
        (baseline.malloc_count, candidate.malloc_count),
        (baseline.free_count, candidate.free_count),
    ):
        if old is None or new is None or old >= COUNTER_WRAP_GUARD or new >= old:
            return False
    return True


def decide(baseline: Marker, candidate: Marker) -> tuple[str | None, str | None]:
    """Compare the trusted baseline with the current session's candidate.

    Returns (verdict, tier), or (None, None) while undecided. Call it again
    after every marker frame of the candidate session until it decides.
    """
    # R0. MCUID is the chip's unique ID (SIM_UIDH..SIM_UIDL,
    # Sources/Event_Task.c:336-337): a different value is a different hub,
    # so nothing about this one's boot can be inferred. "unknown" never
    # transmits.
    if (
        baseline.mcuid is not None
        and candidate.mcuid is not None
        and baseline.mcuid != candidate.mcuid
    ):
        return UNKNOWN, TIER_MCUID

    # R1. Each announcement is followed by a reset that nothing cancels:
    # * watchdog: the REBOOT frame, 1 s delay, SYSRESETREQ
    #   (Sources/RFM100_Tasks.c:1713-1716);
    # * SYSTEM RESTART is broadcast only while restartSystemTimer counts
    #   down (Sources/Socket_Task.c:2640-2644); when it runs out the hub
    #   resets (Sources/RFM100_Tasks.c:1738-1759), and the only writer that
    #   sets it back to 0 is the task start (Sources/RFM100_Tasks.c:1504;
    #   the others set 1000 or 2000: Sources/Socket_Task.c:1564, 3986, 4637);
    # * firmware install: after "InstallFirmwareToFlash() returned code" both
    #   branches reach the 2000-tick countdown, the forced-restart frame and
    #   SYSRESETREQ (Sources/Socket_Task.c:3964-3991). The earlier "Entering
    #   InstallFirmwareToFlash()" frame (Sources/Socket_Task.c:3961) precedes
    #   a flash swap that might not return, so it does not count;
    # * the forced-restart frame is 1 s before SYSRESETREQ
    #   (Sources/Socket_Task.c:3989-3991).
    # So any later session is with a new boot.
    if baseline.announced_restart:
        return REBOOTED, TIER_ANNOUNCED

    # R2. Only a reset re-seeds the clock (Sources/Event_Task.c:2591-2593).
    # Time zone and DST changes move the MQX clock and the offset together
    # (Sources/Event_Task.c:2440-2450, 2463-2473, 2487-2499,
    # Sources/Socket_Task.c:9823-9839), so CurrentTime does not move. A synced
    # CurrentTime can still drop below VALID_TIME_MIN without a reset: a
    # client SetSystemProperties CurrentTime (Sources/Socket_Task.c:10081-
    # 10093), an SNTP reply, which is applied as the server sent it
    # (MQX/rtcs/source/apps/sntp.c:363), or the NIST HTTP fallback, which
    # accepts any "Date:" header and starts from a 2017-02-13 default
    # (Sources/Event_Task.c:721-783, 907-916). So R2 also requires the
    # candidate to read as a seeded clock that started after the baseline's
    # last CurrentTime: 0 <= uptime <= elapsed, within SEEDED_SLACK, with no
    # sync recorded in the candidate (_seeded_since). Both sessions unsynced:
    # no decision (an unsynced clock moves with EffectiveTimeZone and client
    # writes).
    if _seeded_since(baseline, candidate):
        return REBOOTED, TIER_SEEDED_CLOCK

    # R3. firstSystemTime has one writer, which runs only while it is 0, at
    # the first successful sync of the boot (Sources/Event_Task.c:1047-1051);
    # it lives in RAM and starts at 0 (Includes/globals.h:374-377). A nonzero
    # value therefore never changes within a boot: equal means the same
    # boot, anything else (0 included) a new one. Two boots that both synced
    # through the minute-resolution NIST fallback within the same minute
    # would compare equal: that yields "not_rebooted", which transmits
    # nothing (only the re-assert a zone saved as forgotten gets on either
    # verdict).
    base_first = baseline.first_system_time
    if base_first is not None and base_first != 0:
        if candidate.first_system_time is None:
            # BroadcastMemory precedes BroadcastDiagnostics in the same tick
            # (Sources/Event_Task.c:642-643): wait for R3 rather than let R4
            # decide first.
            return None, None
        if candidate.first_system_time == base_first:
            return NOT_REBOOTED, TIER_FIRST_SYNC
        return REBOOTED, TIER_FIRST_SYNC

    # R4. Malloc_Count: and Free_Count: start at 0 at boot and are only ever
    # incremented (Sources/jansson/memory.c:23-24, 76, 116); no other code
    # writes them. Growth proves nothing. The increments are unlocked
    # read-modify-writes shared by several tasks, so a lost update can step
    # one counter back a little: R4 needs both to be lower. Near 2**32 a
    # counter may wrap: COUNTER_WRAP_GUARD.
    if _counters_restarted(baseline, candidate):
        return REBOOTED, TIER_COUNTERS

    return None, None


# ---- boot time ----


def boot_estimate(
    marker: Marker, ha_utc_now: datetime, monotonic: float | None = None
) -> datetime | None:
    """Estimate when the hub's current boot started, in UTC, or None.

    * Clock still seeded: ha_utc_now - seeded_uptime(marker). ha_utc_now is
      taken as the time marker.current_time was received, unless monotonic
      (time.monotonic() at ha_utc_now) is given, which accounts for the time
      since. After the first minute tick it can be an hour early (see
      DST_SHIFT).
    * Otherwise firstSystemTime, if nonzero: the first sync of the boot, UTC
      (Sources/Event_Task.c:1047-1051), about 1 s after the timer task starts
      with internet (Sources/Event_Task.c:2608-2612), or later. When SNTP
      fails (20 s, Includes/defines.h:387) the NIST fallback sets the clock
      with the seconds at 0 (Sources/Event_Task.c:728, 907-914), so it can
      be off by up to a minute.
    * Otherwise None (never 1970).
    """
    if marker.current_time is not None and marker.current_time < VALID_TIME_MIN:
        uptime = seeded_uptime(marker)
        if uptime is None:
            return None
        since = 0.0
        if monotonic is not None and marker.current_time_monotonic is not None:
            since = monotonic - marker.current_time_monotonic
        if uptime < 0:
            return None
        return ha_utc_now - timedelta(seconds=uptime + since)
    if marker.first_system_time:
        return datetime.fromtimestamp(marker.first_system_time, tz=UTC)
    return None
