"""Unit tests of reboot.py: markers, the reboot verdict and the boot time.

The frames are built here in the firmware's shape (Sources/Event_Task.c,
Sources/Socket_Task.c of the LC7001 4.7.x source). FakeHub models only what
the verdict reads: the MQX clock and its offset, firstSystemTime and the
jansson counters, per boot. Tracker hands markers over between sessions the
way the Reconciler does: the first session builds the baseline live; a later
session fills a candidate that replaces the baseline once the session is
reconciled, after which its frames update the baseline live; a session that
drops before that leaves the baseline untouched.
"""

from __future__ import annotations

import ast
import itertools
import random
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest

from custom_components.legrand_rflc import reboot
from custom_components.legrand_rflc.reboot import (
    COUNTER_WRAP_GUARD,
    NOT_REBOOTED,
    REBOOTED,
    RESTART_FIRMWARE_INSTALL,
    RESTART_FORCED,
    RESTART_SYSTEM,
    RESTART_WATCHDOG,
    SEEDED_SLACK,
    SEEDED_TIME,
    TIER_ANNOUNCED,
    TIER_COUNTERS,
    TIER_FIRST_SYNC,
    TIER_MCUID,
    TIER_SEEDED_CLOCK,
    UNKNOWN,
    VALID_TIME_MIN,
    DebugFrame,
    Marker,
    boot_estimate,
    decide,
    is_restart_announcement,
    is_watchdog_normal,
    parse_debug,
    restart_kind,
    seeded_uptime,
    update,
)

MCUID: Final = "FFFF1234 5678ABCD 0011AA22 33445566"
OTHER_MCUID: Final = "FFFF9876 5432DCBA 0011AA22 77889900"
TZ: Final = -10800  # EffectiveTimeZone of a hub at UTC-3.

# UTC at HA monotonic time 0, so a FakeHub maps monotonic seconds to UTC.
UTC_AT_ZERO: Final = 1800000000

# A synced CurrentTime, for tests that build markers by hand.
NOW_UTC: Final = UTC_AT_ZERO + 86400
FIRST_SYNC: Final = NOW_UTC - 7 * 86400


def utc_at(monotonic: float) -> int:
    """UTC seconds at an HA monotonic time."""
    return UTC_AT_ZERO + int(monotonic)


def utc_datetime(monotonic: float) -> datetime:
    """HA's aware UTC now at an HA monotonic time."""
    return datetime.fromtimestamp(utc_at(monotonic), tz=UTC)


# ---- firmware-shaped frames ----


def report_system_properties(current_time: int, tz: int = TZ) -> dict[str, Any]:
    """ReportSystemProperties reply (Sources/Socket_Task.c:8174-8349)."""
    return {
        "ID": 7,
        "Service": "ReportSystemProperties",
        "PropertyList": {
            "AddASceneController": False,
            "AddALight": False,
            "TimeZone": TZ,
            "DaylightSavingTime": True,
            "LocationInfo": "",
            "EffectiveTimeZone": tz,
            "Configured": True,
            "CurrentTime": current_time,
            "SupportsSceneFadeRate": True,
        },
        "Status": "Success",
    }


def time_changed(current_time: int) -> dict[str, Any]:
    """broadcastTimeChange(), sent every minute (Sources/Event_Task.c:242-260)."""
    return {
        "ID": 0,
        "Service": "SystemPropertiesChanged",
        "PropertyList": {"CurrentTime": current_time},
        "Status": "Success",
    }


def tz_changed(tz: int) -> dict[str, Any]:
    """broadcastEffGmtOffsetChange() (Sources/Event_Task.c:494-508)."""
    return {
        "ID": 0,
        "Service": "SystemPropertiesChanged",
        "PropertyList": {"EffectiveTimeZone": tz},
        "Status": "Success",
    }


def ping(current_time: int, seq: int = 1) -> dict[str, Any]:
    """Ping (Sources/Socket_Task.c:3351-3357)."""
    return {
        "ID": 0,
        "Service": "ping",
        "CurrentTime": current_time,
        "PingSeq": seq,
        "Status": "Success",
    }


def memory(
    current_time: int, malloc_count: int, free_count: int, seqno: int = 1
) -> dict[str, Any]:
    """BroadcastMemory (Sources/Event_Task.c:276-306)."""
    return {
        "ID": 0,
        "Service": "BroadcastMemory",
        "FreeMemory:": 61234,
        "FreeMemLowWater:": 40321,
        "Malloc_Count:": malloc_count,
        "Free_Count:": free_count,
        "JsonConnections:": 1,
        "StaticRamUsage:": 98765,
        "PeakRamUsage:": 187654,
        "CurrentTime": current_time,
        "uSec": 4321,
        "Seqno": seqno,
        "Status": "Success",
    }


def diagnostics(
    current_time: int, first_system_time: int, mcuid: str = MCUID, seqno: int = 2
) -> dict[str, Any]:
    """BroadcastDiagnostics (Sources/Event_Task.c:314-487)."""
    return {
        "ID": 0,
        "Service": "BroadcastDiagnostics",
        "FirmwareVersion": "2.2.x",
        "firstSystemTime": first_system_time,
        "MACAddress": "AA:BB:CC",
        "MCUID": mcuid,
        "connectionSequenceNum": 4,
        "FirstTimeRecorded": 1500000000,
        "AuthExempt": 0,
        "task_heartbeat_bitmask:": 98303,
        "CurrentTime": current_time,
        "uSec": 1234,
        "Seqno": seqno,
        "Status": "Success",
    }


def debug(
    current_time: int,
    tag: str | None,
    text: str,
    number: int = 0,
    count: int = 1,
    seqno: int = 3,
) -> dict[str, Any]:
    """broadcastDebug() (Sources/Event_Task.c:146-192); "" text is null-string."""
    context = f"{count:06d}Debug" if tag is None else f"{count:06d}Debug {tag}"
    return {
        "ID": 0,
        "Context": context,
        "DebugStr": text or "null-string",
        "CurrentTime": current_time,
        "uSec": 999,
        "Seqno": seqno,
        "Number": number,
    }


def watchdog_reboot(current_time: int, task: int = 15) -> dict[str, Any]:
    """The REBOOT frame (Sources/RFM100_Tasks.c:1713)."""
    return debug(current_time, "Watchdog:", "Task has stalled - REBOOT", task)


def eliot_errors(local_time: int) -> dict[str, Any]:
    """EliotErrors: CurrentTime is the local MQX time (Sources/Eliot_Common.c:37)."""
    return {"Service": "EliotErrors", "CurrentTime": local_time, "SSL_CONNECT": 3}


# ---- a model of the hub's boot ----


class FakeHub:
    """The clock, offset, firstSystemTime and counters of an LC7001.

    mqx is the MQX clock; every CurrentTime is mqx - eff. A boot seeds mqx
    with SEEDED_TIME and, with internet, syncs 1 s later; a sync sets mqx to
    UTC + eff and records firstSystemTime once per boot; a DST or time zone
    change moves mqx and eff together. The counters restart at each boot and
    grow with uptime.
    """

    RATE: Final = 40  # jansson allocations per second
    BOOT_ALLOCATIONS: Final = 4000
    LIVE: Final = 250  # allocations not freed yet

    def __init__(
        self,
        monotonic: float = 0.0,
        *,
        internet: bool = True,
        tz: int = TZ,
        mcuid: str = MCUID,
    ) -> None:
        self.internet = internet
        self.eff = tz
        self.mcuid = mcuid
        self.seqno = 65530  # wraps within a few frames: never a marker
        self.boots = 0
        self.boot(monotonic)

    def boot(self, monotonic: float) -> None:
        self.boots += 1
        self.boot_monotonic = monotonic
        self._set_mqx(monotonic, SEEDED_TIME)
        self.first_system_time = 0
        if self.internet:
            self.sync(monotonic + 1)

    def _set_mqx(self, monotonic: float, mqx: int) -> None:
        self._mqx_monotonic = monotonic
        self._mqx = mqx

    def mqx(self, monotonic: float) -> int:
        return self._mqx + int(monotonic - self._mqx_monotonic)

    def sync(self, monotonic: float) -> None:
        self._set_mqx(monotonic, utc_at(monotonic) + self.eff)
        if self.first_system_time == 0:
            self.first_system_time = utc_at(monotonic)

    def shift_offset(self, monotonic: float, delta: int) -> None:
        """DST or a client TimeZone change: clock and offset move together."""
        self._set_mqx(monotonic, self.mqx(monotonic) + delta)
        self.eff += delta

    def current_time(self, monotonic: float) -> int:
        return self.mqx(monotonic) - self.eff

    def counters(self, monotonic: float) -> tuple[int, int]:
        malloc_count = self.BOOT_ALLOCATIONS + int(
            self.RATE * (monotonic - self.boot_monotonic)
        )
        return malloc_count, malloc_count - self.LIVE

    def _seqno(self) -> int:
        self.seqno = (self.seqno + 1) & 0xFFFF
        return self.seqno

    # frames

    def report_system_properties(self, monotonic: float) -> dict[str, Any]:
        return report_system_properties(self.current_time(monotonic), self.eff)

    def ping(self, monotonic: float, seq: int) -> dict[str, Any]:
        return ping(self.current_time(monotonic), seq)

    def eliot_errors(self, monotonic: float) -> dict[str, Any]:
        return eliot_errors(self.mqx(monotonic))

    def debug(self, monotonic: float, tag: str, text: str, number: int = 0):
        return debug(self.current_time(monotonic), tag, text, number, 7, self._seqno())

    def minute(self, monotonic: float) -> list[dict[str, Any]]:
        """HandleMinuteChange (Sources/Event_Task.c:597, 642-643)."""
        current_time = self.current_time(monotonic)
        return [
            time_changed(current_time),
            memory(current_time, *self.counters(monotonic), seqno=self._seqno()),
            diagnostics(
                current_time, self.first_system_time, self.mcuid, self._seqno()
            ),
        ]


Frames = list[tuple[float, dict[str, Any]]]


def connect(hub: FakeHub, start: float, minutes: int = 2) -> Frames:
    """One session: the refresh's ReportSystemProperties reply, then pings,
    EliotErrors and debug frames, and `minutes` minute ticks."""
    frames: Frames = [(start + 0.5, hub.report_system_properties(start + 0.5))]
    for seq, at in enumerate((start + 6, start + 11, start + 16), start=1):
        frames.append((at, hub.ping(at, seq)))
    frames.append((start + 17, hub.eliot_errors(start + 17)))
    frames.append(
        (start + 18, hub.debug(start + 18, "Watchdog:", "All task counters are normal"))
    )
    for k in range(minutes):
        at = start + 40 + 60 * k
        frames.extend((at, frame) for frame in hub.minute(at))
        frames.append((at + 5, hub.ping(at + 5, 10 + k)))
    return frames


def end_of(frames: Frames) -> float:
    return frames[-1][0]


@dataclass
class Outcome:
    verdict: str | None
    tier: str | None
    # Index of the frame after which decide() returned the verdict.
    index: int | None


class Tracker:
    """Baseline and candidate handover, as the Reconciler does it."""

    def __init__(self) -> None:
        self.baseline: Marker | None = None

    def session(self, frames: Frames, *, reconciled: bool = True) -> Outcome:
        if self.baseline is None:
            self.baseline = Marker()
            for monotonic, frame in frames:
                update(self.baseline, frame, monotonic)
            return Outcome(None, None, None)
        candidate = Marker()
        outcome = Outcome(None, None, None)
        for index, (monotonic, frame) in enumerate(frames):
            if outcome.verdict is None:
                if update(candidate, frame, monotonic):
                    verdict, tier = decide(self.baseline, candidate)
                    if verdict is not None:
                        outcome = Outcome(verdict, tier, index)
                        if reconciled:
                            self.baseline = candidate
            elif reconciled:
                update(self.baseline, frame, monotonic)
        if outcome.verdict is None and reconciled:
            # Undecided until the cap: "unknown", then reconciled.
            self.baseline = candidate
        return outcome


def index_of(frames: Frames, service: str | None, *, nth: int = 0) -> int:
    """Index of the nth frame of a service (None: a debug frame)."""
    found = [i for i, (_, f) in enumerate(frames) if f.get("Service") == service]
    return found[nth]


def marker(**fields: Any) -> Marker:
    return Marker(**fields)


def synced(
    monotonic: float = 1000.0, *, first: int | None = FIRST_SYNC, **fields: Any
) -> Marker:
    """A marker of a synced hub, read at an HA monotonic time."""
    values: dict[str, Any] = {
        "mcuid": MCUID,
        "current_time": NOW_UTC,
        "current_time_monotonic": monotonic,
        "effective_tz": TZ,
        "first_system_time": first,
    }
    values.update(fields)
    return Marker(**values)


def seeded(
    uptime: int, monotonic: float = 1300.0, *, tz: int = TZ, **fields: Any
) -> Marker:
    """A marker of a hub whose clock is still seeded, `uptime` s after boot."""
    values: dict[str, Any] = {
        "current_time": SEEDED_TIME + uptime - tz,
        "current_time_monotonic": monotonic,
        "effective_tz": tz,
    }
    values.update(fields)
    return Marker(**values)


# ---- the module stays pure ----


def test_reboot_module_imports_nothing_with_io() -> None:
    """reboot.py imports no Home Assistant module and nothing that does I/O."""
    tree = ast.parse(Path(reboot.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            imported.add(node.module or "")
    assert imported <= {
        "__future__",
        "collections.abc",
        "dataclasses",
        "datetime",
        "re",
        "typing",
    }


# ---- update ----


def test_marker_starts_unknown() -> None:
    """Every field starts as None (unknown), never 0."""
    assert asdict(Marker()) == {
        "mcuid": None,
        "current_time": None,
        "current_time_monotonic": None,
        "effective_tz": None,
        "first_system_time": None,
        "malloc_count": None,
        "free_count": None,
        "announced_restart": False,
    }


def test_update_report_system_properties() -> None:
    """CurrentTime and EffectiveTimeZone are read from PropertyList."""
    m = Marker()
    assert update(m, report_system_properties(NOW_UTC, 3600), 12.5)
    assert (m.current_time, m.current_time_monotonic, m.effective_tz) == (
        NOW_UTC,
        12.5,
        3600,
    )
    assert m.first_system_time is None and m.malloc_count is None


def test_update_property_list_services_ignore_top_level_fields() -> None:
    """For these services the values live inside PropertyList only."""
    for service in ("ReportSystemProperties", "SystemPropertiesChanged"):
        m = Marker()
        frame = {"ID": 0, "Service": service, "CurrentTime": NOW_UTC}
        assert not update(m, frame, 1.0)
        frame["PropertyList"] = {"Name": "x"}
        assert not update(m, frame, 1.0)
        assert m == Marker()


def test_update_error_reply_reads_nothing() -> None:
    """An error reply carries no PropertyList."""
    m = Marker()
    frame = {
        "ID": 7,
        "Service": "ReportSystemProperties",
        "Status": "Error",
        "ErrorText": "x",
        "ErrorCode": 1,
    }
    assert not update(m, frame, 1.0)
    assert m == Marker()


def test_update_system_properties_changed() -> None:
    """The time broadcast sets the clock; the offset broadcast only the offset."""
    m = Marker()
    assert update(m, time_changed(NOW_UTC), 5.0)
    assert (m.current_time, m.current_time_monotonic, m.effective_tz) == (
        NOW_UTC,
        5.0,
        None,
    )
    assert update(m, tz_changed(TZ + 3600), 9.0)
    assert (m.current_time, m.current_time_monotonic, m.effective_tz) == (
        NOW_UTC,
        5.0,
        TZ + 3600,
    )


def test_update_ping_reads_only_the_clock() -> None:
    m = Marker()
    assert update(m, ping(NOW_UTC, seq=123), 3.0)
    assert m == Marker(current_time=NOW_UTC, current_time_monotonic=3.0)


def test_update_memory() -> None:
    """Malloc_Count: and Free_Count: keep their trailing colons."""
    m = Marker()
    assert update(m, memory(NOW_UTC, 123456, 123000), 4.0)
    assert m == Marker(
        current_time=NOW_UTC,
        current_time_monotonic=4.0,
        malloc_count=123456,
        free_count=123000,
    )
    # Without the colon the keys are not the firmware's.
    other = Marker()
    assert not update(
        other, {"Service": "BroadcastMemory", "Malloc_Count": 1, "Free_Count": 1}, 1.0
    )
    assert other == Marker()


def test_update_diagnostics() -> None:
    """firstSystemTime and MCUID; connectionSequenceNum etc. are not kept."""
    m = Marker()
    assert update(m, diagnostics(NOW_UTC, 0), 6.0)
    assert m == Marker(
        mcuid=MCUID,
        current_time=NOW_UTC,
        current_time_monotonic=6.0,
        first_system_time=0,
    )
    assert update(m, diagnostics(NOW_UTC + 60, FIRST_SYNC), 66.0)
    assert m.first_system_time == FIRST_SYNC


def test_update_debug_frame_reads_the_clock() -> None:
    m = Marker()
    assert update(m, debug(NOW_UTC, "Watchdog:", "All task counters are normal"), 2.0)
    assert m == Marker(current_time=NOW_UTC, current_time_monotonic=2.0)


def test_update_restart_announcement_sets_the_flag() -> None:
    m = Marker()
    assert update(m, watchdog_reboot(NOW_UTC), 2.0)
    assert m.announced_restart
    assert m.current_time == NOW_UTC
    # The flag stays set for the rest of the session.
    update(m, ping(NOW_UTC + 5), 7.0)
    assert m.announced_restart


def test_update_announcement_without_clock_still_counts() -> None:
    m = Marker()
    frame = watchdog_reboot(NOW_UTC)
    del frame["CurrentTime"]
    assert update(m, frame, 2.0)
    assert m == Marker(announced_restart=True)


def test_update_ignores_eliot_errors() -> None:
    """EliotErrors carries the local MQX time, not UTC."""
    m = synced(10.0)
    before = replace(m)
    assert not update(m, eliot_errors(SEEDED_TIME + 50), 20.0)
    assert m == before


@pytest.mark.parametrize(
    "frame",
    [
        {"ID": 0, "Service": "ZonePropertiesChanged", "ZID": 1, "CurrentTime": 5},
        {"ID": 3, "Service": "ReportZoneProperties", "ZID": 1, "CurrentTime": 5},
        {"ID": 0, "Service": "SystemInfo", "CurrentTime": 5},
        {"ID": 0, "Service": "BroadcastNTP", "Status": True},
        {"ID": 0, "CurrentTime": 5},  # no Service and no debug Context
        {"ID": 0, "Context": "Watchdog:", "CurrentTime": 5},
        {"Service": None, "CurrentTime": 5},
        {"Service": ["ping"], "CurrentTime": 5},
        {"Service": {"ping": 1}, "CurrentTime": 5},
    ],
)
def test_update_ignores_other_frames(frame: dict[str, Any]) -> None:
    m = Marker()
    assert not update(m, frame, 1.0)
    assert m == Marker()


def test_update_ignores_non_mappings() -> None:
    m = Marker()
    assert not update(m, ["Service", "ping"], 1.0)  # type: ignore[arg-type]
    assert not update(m, None, 1.0)  # type: ignore[arg-type]
    assert m == Marker()


@pytest.mark.parametrize("bad", [True, False, "1800000000", 1800000000.0, None])
def test_update_rejects_non_integers(bad: Any) -> None:
    """A JSON bool or string is not a number; the field stays unknown."""
    m = Marker()
    update(m, ping(bad), 1.0)
    update(m, report_system_properties(bad, bad), 1.0)
    update(m, memory(bad, bad, bad), 1.0)
    update(m, diagnostics(bad, bad, mcuid=7), 1.0)
    assert m == Marker()


@pytest.mark.parametrize("bad", [-1, 2**32, 2**40])
def test_update_rejects_out_of_range_counters(bad: int) -> None:
    """The counters and firstSystemTime are unsigned 32-bit in the firmware."""
    m = Marker()
    update(m, memory(NOW_UTC, bad, bad), 1.0)
    update(m, diagnostics(NOW_UTC, bad), 1.0)
    assert (m.malloc_count, m.free_count, m.first_system_time) == (None, None, None)


@pytest.mark.parametrize("bad", ["", 5, True, None, ["x"]])
def test_update_rejects_bad_mcuid(bad: Any) -> None:
    m = Marker()
    update(m, diagnostics(NOW_UTC, 0, mcuid=bad), 1.0)
    assert m.mcuid is None


def test_update_keeps_fields_a_frame_does_not_carry() -> None:
    """A ping after a diagnostics frame keeps firstSystemTime, MCUID, counters."""
    m = Marker()
    update(m, memory(NOW_UTC, 900, 800), 1.0)
    update(m, diagnostics(NOW_UTC, FIRST_SYNC), 1.0)
    update(m, ping(NOW_UTC + 5), 6.0)
    assert (m.mcuid, m.first_system_time, m.malloc_count, m.free_count) == (
        MCUID,
        FIRST_SYNC,
        900,
        800,
    )
    assert (m.current_time, m.current_time_monotonic) == (NOW_UTC + 5, 6.0)


def test_update_keeps_zero_values() -> None:
    """0 is a value: firstSystemTime 0 and counters 0 are stored as 0."""
    m = Marker()
    update(m, memory(NOW_UTC, 0, 0), 1.0)
    update(m, diagnostics(NOW_UTC, 0), 1.0)
    assert (m.first_system_time, m.malloc_count, m.free_count) == (0, 0, 0)


# ---- debug frames ----


def test_parse_debug_watchdog() -> None:
    assert parse_debug(watchdog_reboot(NOW_UTC, 16)) == DebugFrame(
        "Watchdog:", "Task has stalled - REBOOT", 16
    )


def test_parse_debug_long_counter_and_no_tag() -> None:
    """The per-boot counter can pass 6 digits; a frame may have no tag."""
    frame = debug(NOW_UTC, "Watchdog:", "x", count=12345678)
    assert frame["Context"] == "12345678Debug Watchdog:"
    assert parse_debug(frame) == DebugFrame("Watchdog:", "x", 0)
    assert parse_debug(debug(NOW_UTC, None, "")) == DebugFrame("", "null-string", 0)


def test_parse_debug_missing_or_odd_fields() -> None:
    frame = {"ID": 0, "Context": "000001Debug Socket_Task", "Number": "3"}
    assert parse_debug(frame) == DebugFrame("Socket_Task", None, None)


@pytest.mark.parametrize(
    "frame",
    [
        {"ID": 0, "Service": "ping", "Context": "000001Debug Watchdog:"},
        {"ID": 0, "Context": "Debug Watchdog:", "DebugStr": "x"},
        {"ID": 0, "Context": "000001Debugger", "DebugStr": "x"},
        {"ID": 0, "Context": "x000001Debug Watchdog:", "DebugStr": "x"},
        {"ID": 0, "Context": 1, "DebugStr": "x"},
        {"ID": 0, "DebugStr": "Task has stalled - REBOOT"},
        {"ID": 0, "Service": "ReportZoneProperties", "ZID": 1},
    ],
)
def test_parse_debug_rejects(frame: dict[str, Any]) -> None:
    assert parse_debug(frame) is None
    assert not is_restart_announcement(frame)


@pytest.mark.parametrize(
    ("frame", "kind"),
    [
        (watchdog_reboot(NOW_UTC, 15), RESTART_WATCHDOG),
        (watchdog_reboot(NOW_UTC, 16), RESTART_WATCHDOG),
        (debug(NOW_UTC, "Socket_Task", "SYSTEM RESTART", 734), RESTART_SYSTEM),
        (
            debug(
                NOW_UTC,
                "UPDATE_COMMAND_INSTALL_FIRMWARE",
                "InstallFirmwareToFlash() returned code",
            ),
            RESTART_FIRMWARE_INSTALL,
        ),
        (
            debug(NOW_UTC, "restartSystemTimer failed - Forcing restart...", ""),
            RESTART_FORCED,
        ),
    ],
)
def test_restart_announcements(frame: dict[str, Any], kind: str) -> None:
    """Each frame the firmware follows with an unconditional reset."""
    assert restart_kind(frame) == kind
    assert restart_kind(parse_debug(frame)) == kind
    assert is_restart_announcement(frame)
    assert is_restart_announcement(parse_debug(frame))


@pytest.mark.parametrize(
    "frame",
    [
        debug(NOW_UTC, "Watchdog:", "All task counters are normal"),
        # A non-final strike (Sources/RFM100_Tasks.c:1703-1707): no reset yet.
        debug(NOW_UTC, "Watchdog:", "Task #15 has stalled: watchdogResetTimer = 1"),
        # Precedes a flash swap that might not return.
        debug(
            NOW_UTC,
            "UPDATE_COMMAND_INSTALL_FIRMWARE",
            "Entering InstallFirmwareToFlash()",
        ),
        # The right text under another tag: DebugStr can carry other text.
        debug(NOW_UTC, "updateHostString", "Task has stalled - REBOOT"),
        debug(NOW_UTC, "updateHostString", "SYSTEM RESTART"),
        debug(NOW_UTC, "Watchdog:", "SYSTEM RESTART"),
        debug(NOW_UTC, "Socket_Task", "Task has stalled - REBOOT"),
        debug(NOW_UTC, ": Connection Log", "UPDATE_COMMAND_INSTALL_FIRMWARE"),
        debug(NOW_UTC, "Watchdog:", "Task has stalled - REBOOT later"),
        debug(NOW_UTC, "USER PASSWORD RESET", "", 12345),
        debug(NOW_UTC, "debugStr remainder", "SYSTEM RESTART"),
        ping(NOW_UTC),
    ],
)
def test_not_restart_announcements(frame: dict[str, Any]) -> None:
    assert restart_kind(frame) is None
    assert not is_restart_announcement(frame)
    m = Marker()
    update(m, frame, 1.0)
    assert not m.announced_restart


def test_restart_kind_of_nothing() -> None:
    assert restart_kind(None) is None
    assert not is_restart_announcement(None)


def test_is_watchdog_normal() -> None:
    normal = debug(NOW_UTC, "Watchdog:", "All task counters are normal")
    assert is_watchdog_normal(normal)
    assert is_watchdog_normal(parse_debug(normal))
    assert not is_watchdog_normal(watchdog_reboot(NOW_UTC))
    assert not is_watchdog_normal(debug(NOW_UTC, "x", "All task counters are normal"))
    assert not is_watchdog_normal(ping(NOW_UTC))
    assert not is_watchdog_normal(None)


# ---- decide, tier by tier ----


def test_decide_undecided_on_empty_candidate() -> None:
    """A fresh candidate decides nothing (except R1, see below)."""
    assert decide(synced(), Marker()) == (None, None)
    assert decide(Marker(), Marker()) == (None, None)


# R0


def test_r0_different_mcuid_is_unknown() -> None:
    """A different hub: unknown, whatever the other tiers would say."""
    baseline = synced(announced_restart=True, malloc_count=10**6, free_count=10**6)
    candidate = seeded(30, mcuid=OTHER_MCUID, malloc_count=5, free_count=4)
    candidate.first_system_time = 0
    assert decide(baseline, candidate) == (UNKNOWN, TIER_MCUID)


def test_r0_needs_both_mcuids() -> None:
    assert decide(synced(), synced(mcuid=None)) == (NOT_REBOOTED, TIER_FIRST_SYNC)
    assert decide(synced(mcuid=None), synced(mcuid=OTHER_MCUID)) == (
        NOT_REBOOTED,
        TIER_FIRST_SYNC,
    )


# R1


def test_r1_announced_restart_in_baseline() -> None:
    baseline = synced(announced_restart=True)
    assert decide(baseline, Marker()) == (REBOOTED, TIER_ANNOUNCED)


def test_r1_announcement_in_candidate_decides_nothing() -> None:
    """An announcement in this session says the next one is a new boot."""
    candidate = synced(2000.0, announced_restart=True, first=None)
    assert decide(synced(), candidate) == (None, None)


# R2


@pytest.mark.parametrize("tz", [TZ, 0, 3600, 19800, -36000])
def test_r2_synced_then_seeded(tz: int) -> None:
    """Synced in the baseline, seeded now, with an uptime that fits."""
    baseline = synced(1000.0, effective_tz=tz)
    candidate = seeded(30, 1300.0, tz=tz)
    assert decide(baseline, candidate) == (REBOOTED, TIER_SEEDED_CLOCK)


def test_r2_firmware_constants_and_the_synced_edge() -> None:
    """The firmware's seed and validity threshold, and the threshold itself.

    Includes/defines.h:159-161 and Includes/typedefs.h:82; a CurrentTime of
    exactly VALID_TIME_MIN counts as synced.
    """
    assert SEEDED_TIME == 1429810320
    assert VALID_TIME_MIN == 1575158400
    baseline = synced(1000.0, current_time=VALID_TIME_MIN)
    assert decide(baseline, seeded(30, 1300.0)) == (REBOOTED, TIER_SEEDED_CLOCK)
    below = synced(1000.0, current_time=VALID_TIME_MIN - 1, first=None)
    assert decide(below, seeded(30, 1300.0)) == (None, None)


def test_r2_allows_the_first_tick_dst_shift() -> None:
    """The first minute tick can move a seeded clock's offset by 3600 s."""
    baseline = synced(1000.0)
    shifted = seeded(30 + 3600, 1300.0, tz=TZ + 3600)
    shifted.current_time = SEEDED_TIME + 30 - TZ  # CurrentTime does not move
    assert seeded_uptime(shifted) == 30 + 3600
    assert decide(baseline, shifted) == (REBOOTED, TIER_SEEDED_CLOCK)
    back = seeded(0, 1300.0, tz=TZ - 3600)
    back.current_time = SEEDED_TIME + 30 - TZ
    assert seeded_uptime(back) == 30 - 3600
    assert decide(baseline, back) == (REBOOTED, TIER_SEEDED_CLOCK)


def test_r2_uptime_bounds() -> None:
    """0 <= uptime <= elapsed, within SEEDED_SLACK."""
    baseline = synced(1000.0)
    elapsed = 300
    edge = elapsed + SEEDED_SLACK
    assert decide(baseline, seeded(edge, 1000.0 + elapsed)) == (
        REBOOTED,
        TIER_SEEDED_CLOCK,
    )
    assert decide(baseline, seeded(edge + 1, 1000.0 + elapsed)) == (None, None)
    assert decide(baseline, seeded(-SEEDED_SLACK, 1000.0 + elapsed)) == (
        REBOOTED,
        TIER_SEEDED_CLOCK,
    )
    assert decide(baseline, seeded(-SEEDED_SLACK - 1, 1000.0 + elapsed)) == (
        None,
        None,
    )


@pytest.mark.parametrize(
    "current_time",
    [
        1486944000,  # 2017-02-13: the NIST parser's default date
        1514764800,  # 2018-01-01: a router clock answering the NIST fallback
        VALID_TIME_MIN - 1,
        0,
        -10800,
    ],
)
def test_r2_rejects_pre_2019_times_that_are_not_a_seed(current_time: int) -> None:
    """A sync or a client can write a pre-2019 time without a reset."""
    candidate = Marker(
        current_time=current_time, current_time_monotonic=1300.0, effective_tz=TZ
    )
    assert decide(synced(1000.0, first=None), candidate) == (None, None)


def test_r2_rejects_a_seeded_looking_clock_older_than_the_baseline() -> None:
    """A clock seeded before the baseline's last CurrentTime is no new boot."""
    baseline = synced(1000.0, first=None)
    assert decide(baseline, seeded(200, 1300.0)) == (REBOOTED, TIER_SEEDED_CLOCK)
    assert decide(baseline, seeded(2 * 86400, 1300.0)) == (None, None)


def test_r2_needs_the_candidate_offset_and_both_receipt_times() -> None:
    candidate = seeded(30, 1300.0)
    candidate.effective_tz = None  # None is never 0
    assert decide(synced(1000.0, first=None), candidate) == (None, None)
    assert decide(
        synced(1000.0, first=None, current_time_monotonic=None), seeded(30)
    ) == (None, None)
    assert decide(
        synced(1000.0, first=None), seeded(30, current_time_monotonic=None)
    ) == (None, None)


def test_r2_leaves_a_seeded_clock_with_a_recorded_sync_to_r3() -> None:
    """firstSystemTime nonzero in the candidate: a sync happened in its boot."""
    candidate = seeded(30, first_system_time=FIRST_SYNC)
    assert decide(synced(), candidate) == (NOT_REBOOTED, TIER_FIRST_SYNC)
    candidate.first_system_time = FIRST_SYNC + 10
    assert decide(synced(), candidate) == (REBOOTED, TIER_FIRST_SYNC)
    candidate.first_system_time = 0
    assert decide(synced(), candidate) == (REBOOTED, TIER_SEEDED_CLOCK)


def test_r2_both_unsynced_decides_nothing() -> None:
    """Both sessions unsynced: the clock decides nothing."""
    baseline = seeded(5000, 1000.0)
    for candidate in (seeded(30, 9000.0), seeded(9000, 9000.0), seeded(0, 1001.0)):
        assert decide(baseline, candidate) == (None, None)


def test_r2_clock_sync_mid_session_is_not_a_reboot() -> None:
    """Baseline unsynced, candidate synced: the hub synced, nothing more."""
    baseline = seeded(5000, 1000.0, first_system_time=0)
    candidate = synced(2000.0)
    assert decide(baseline, candidate) == (None, None)


def test_r2_offset_change_in_a_synced_session() -> None:
    """A synced CurrentTime does not move with EffectiveTimeZone."""
    baseline = synced(1000.0, effective_tz=TZ)
    candidate = synced(2000.0, effective_tz=TZ + 3600, current_time=NOW_UTC + 1000)
    assert decide(baseline, candidate) == (NOT_REBOOTED, TIER_FIRST_SYNC)
    baseline.first_system_time = None
    candidate.first_system_time = None
    assert decide(baseline, candidate) == (None, None)


# R3


def test_r3_equal_first_sync_is_the_same_boot() -> None:
    assert decide(synced(), synced(5000.0)) == (NOT_REBOOTED, TIER_FIRST_SYNC)


@pytest.mark.parametrize("first", [0, FIRST_SYNC + 1, FIRST_SYNC + 86400, 1])
def test_r3_other_first_sync_is_a_new_boot(first: int) -> None:
    assert decide(synced(), synced(5000.0, first=first)) == (REBOOTED, TIER_FIRST_SYNC)


def test_r3_baseline_zero_or_unknown_decides_nothing() -> None:
    """firstSystemTime 0 -> nonzero within one boot is the first sync."""
    for base_first in (0, None):
        baseline = synced(first=base_first)
        assert decide(baseline, synced(5000.0)) == (None, None)
        assert decide(baseline, synced(5000.0, first=0)) == (None, None)


def test_r3_pending_holds_back_r4() -> None:
    """Memory precedes Diagnostics in a tick: wait for R3 instead of R4."""
    baseline = synced(malloc_count=10**6, free_count=10**6 - 200)
    candidate = synced(5000.0, first=None, malloc_count=5000, free_count=4800)
    assert decide(baseline, candidate) == (None, None)
    candidate.first_system_time = FIRST_SYNC
    assert decide(baseline, candidate) == (NOT_REBOOTED, TIER_FIRST_SYNC)


# R4


def counters(malloc_count: int | None, free_count: int | None) -> Marker:
    return Marker(malloc_count=malloc_count, free_count=free_count)


def test_r4_both_counters_lower() -> None:
    assert decide(counters(10**6, 10**6 - 300), counters(5000, 4700)) == (
        REBOOTED,
        TIER_COUNTERS,
    )


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        ((5000, 4700), (10**6, 10**6 - 300)),  # growing
        ((5000, 4700), (5000, 4700)),  # equal
        ((5000, 4700), (4999, 4700)),  # only malloc lower
        ((5000, 4700), (5000, 4699)),  # only free lower (a lost update)
        ((5000, 4700), (6000, 4600)),
        ((None, 4700), (10, 5)),  # unknown is never 0
        ((5000, None), (10, 5)),
        ((5000, 4700), (None, 5)),
        ((5000, 4700), (10, None)),
        ((None, None), (0, 0)),
    ],
)
def test_r4_no_decision(
    baseline: tuple[int | None, int | None], candidate: tuple[int | None, int | None]
) -> None:
    assert decide(counters(*baseline), counters(*candidate)) == (None, None)


def test_r4_wrap_guard() -> None:
    """A baseline counter near 2**32 may wrap without a reset."""
    low = counters(100, 50)
    below = counters(COUNTER_WRAP_GUARD - 1, COUNTER_WRAP_GUARD - 1)
    assert decide(below, low) == (REBOOTED, TIER_COUNTERS)
    for baseline in (
        (COUNTER_WRAP_GUARD, COUNTER_WRAP_GUARD - 300),
        (COUNTER_WRAP_GUARD + 300, COUNTER_WRAP_GUARD),
        (2**32 - 1, 2**32 - 2),
    ):
        assert decide(counters(*baseline), low) == (None, None)


# Seqno and PingSeq


def test_seqno_and_pingseq_are_never_markers() -> None:
    """Seqno wraps and PingSeq restarts per connection within one boot."""
    baseline, candidate = Marker(), Marker()
    update(baseline, ping(NOW_UTC, seq=900), 1.0)
    update(baseline, memory(NOW_UTC, 9000, 8800, seqno=65535), 1.0)
    update(baseline, diagnostics(NOW_UTC, FIRST_SYNC, seqno=65534), 1.0)
    update(candidate, ping(NOW_UTC + 60, seq=1), 61.0)
    update(candidate, memory(NOW_UTC + 60, 9500, 9200, seqno=0), 61.0)
    assert decide(baseline, candidate) == (None, None)  # R3 pending
    update(candidate, diagnostics(NOW_UTC + 60, FIRST_SYNC, seqno=1), 61.0)
    assert decide(baseline, candidate) == (NOT_REBOOTED, TIER_FIRST_SYNC)


# ---- the tiers never fire outside their plain conditions ----

_CT_CASES: Final = [
    None,
    NOW_UTC,
    VALID_TIME_MIN,
    VALID_TIME_MIN - 1,
    SEEDED_TIME + 30 - TZ,
    SEEDED_TIME + 4000 - TZ,
    1486944000,
]
_FIRST_CASES: Final = [None, 0, FIRST_SYNC, FIRST_SYNC + 60]
_COUNTER_CASES: Final = [
    (None, None),
    (5000, 4800),
    (10**6, 10**6 - 200),
    (5000, 10**6),
    (COUNTER_WRAP_GUARD + 5, COUNTER_WRAP_GUARD),
]


_MCUID_CASES: Final = [(MCUID, MCUID), (None, MCUID), (MCUID, OTHER_MCUID)]


def _grid() -> Iterable[tuple[Marker, Marker]]:
    for base_ct, cand_ct, base_first, cand_first in itertools.product(
        _CT_CASES, _CT_CASES, _FIRST_CASES, _FIRST_CASES
    ):
        for (b_malloc, b_free), (c_malloc, c_free) in itertools.product(
            _COUNTER_CASES, repeat=2
        ):
            for b_mcuid, c_mcuid in _MCUID_CASES:
                baseline = Marker(
                    mcuid=b_mcuid,
                    current_time=base_ct,
                    current_time_monotonic=1000.0,
                    effective_tz=TZ,
                    first_system_time=base_first,
                    malloc_count=b_malloc,
                    free_count=b_free,
                )
                candidate = Marker(
                    mcuid=c_mcuid,
                    current_time=cand_ct,
                    current_time_monotonic=1300.0,
                    effective_tz=TZ,
                    first_system_time=cand_first,
                    malloc_count=c_malloc,
                    free_count=c_free,
                )
                yield baseline, candidate
                yield replace(baseline, announced_restart=True), candidate


def _spec_condition(tier: str, baseline: Marker, candidate: Marker) -> bool:
    """The tier's plain condition, without the narrowing reboot.py adds.

    That narrowing is R2's seeded-clock plausibility window, R4's need for
    both counters, and R3 pending while firstSystemTime is unknown.
    """
    if tier == TIER_MCUID:
        return (
            baseline.mcuid is not None
            and candidate.mcuid is not None
            and baseline.mcuid != candidate.mcuid
        )
    if tier == TIER_ANNOUNCED:
        return baseline.announced_restart
    if tier == TIER_SEEDED_CLOCK:
        return (
            baseline.current_time is not None
            and baseline.current_time >= VALID_TIME_MIN
            and candidate.current_time is not None
            and candidate.current_time < VALID_TIME_MIN
        )
    if tier == TIER_FIRST_SYNC:
        return baseline.first_system_time not in (None, 0) and (
            candidate.first_system_time is not None
        )
    if tier == TIER_COUNTERS:
        return any(
            old is not None
            and new is not None
            and new < old
            and old < COUNTER_WRAP_GUARD
            for old, new in (
                (baseline.malloc_count, candidate.malloc_count),
                (baseline.free_count, candidate.free_count),
            )
        )
    raise AssertionError(tier)


def test_tiers_fire_only_within_the_spec_conditions() -> None:
    """Narrowed tiers: every decision also meets the plain condition."""
    expected = {
        TIER_MCUID: {UNKNOWN},
        TIER_ANNOUNCED: {REBOOTED},
        TIER_SEEDED_CLOCK: {REBOOTED},
        TIER_FIRST_SYNC: {REBOOTED, NOT_REBOOTED},
        TIER_COUNTERS: {REBOOTED},
    }
    seen: set[str] = set()
    count = 0
    for baseline, candidate in _grid():
        count += 1
        verdict, tier = decide(baseline, candidate)
        if verdict is None:
            assert tier is None
            continue
        seen.add(tier)
        assert verdict in expected[tier]
        assert _spec_condition(tier, baseline, candidate), (baseline, candidate)
        if tier == TIER_FIRST_SYNC:
            same = candidate.first_system_time == baseline.first_system_time
            assert (verdict == NOT_REBOOTED) == same
    assert seen == set(expected)
    assert count > 10000


# ---- sequences of sessions ----


def test_first_session_builds_the_baseline() -> None:
    """No baseline yet: nothing is decided, every marker frame counts."""
    hub = FakeHub()
    tracker = Tracker()
    frames = connect(hub, 100.0)
    assert tracker.session(frames) == Outcome(None, None, None)
    assert tracker.baseline is not None
    assert tracker.baseline.first_system_time == hub.first_system_time
    assert tracker.baseline.mcuid == MCUID
    assert tracker.baseline.current_time_monotonic == end_of(frames)


def test_network_drop_without_reboot() -> None:
    """With internet: not_rebooted at the first diagnostics frame (R3)."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    frames = connect(hub, end_of(first) + 63)
    outcome = tracker.session(frames)
    assert outcome == Outcome(
        NOT_REBOOTED, TIER_FIRST_SYNC, index_of(frames, "BroadcastDiagnostics")
    )


def test_reboot_with_internet() -> None:
    """The seed is synced away 1 s after boot: R3 at the first diagnostics."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    hub.boot(end_of(first) + 5)
    frames = connect(hub, end_of(first) + 40)
    outcome = tracker.session(frames)
    assert outcome == Outcome(
        REBOOTED, TIER_FIRST_SYNC, index_of(frames, "BroadcastDiagnostics")
    )
    # The memory frame just before had lower counters: R4 waited for R3.
    assert index_of(frames, "BroadcastMemory") == outcome.index - 1


def test_reboot_without_internet_is_seen_at_the_first_reply() -> None:
    """Synced before, seeded now: R2 at the ReportSystemProperties reply."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    hub.internet = False
    hub.boot(end_of(first) + 5)
    frames = connect(hub, end_of(first) + 40)
    assert tracker.session(frames) == Outcome(REBOOTED, TIER_SEEDED_CLOCK, 0)


def test_reboot_without_internet_after_dst_shift() -> None:
    """In standard time the first tick moves a seeded hub's offset by 3600 s."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    hub.internet = False
    boot = end_of(first) + 5
    hub.boot(boot)
    hub.shift_offset(boot + 60, 3600)
    frames = connect(hub, boot + 200)
    assert tracker.session(frames) == Outcome(REBOOTED, TIER_SEEDED_CLOCK, 0)


def test_announced_restart() -> None:
    """A watchdog REBOOT frame in the trusted session: R1 at the first frame."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    at = end_of(first) + 1
    first.append((at, hub.debug(at, "Watchdog:", "Task has stalled - REBOOT", 15)))
    tracker.session(first)
    hub.boot(at + 1)
    frames = connect(hub, at + 30)
    assert tracker.session(frames) == Outcome(REBOOTED, TIER_ANNOUNCED, 0)


def test_never_synced_hub_reboot_seen_by_counters() -> None:
    """No internet in either boot: R4 at the first memory frame."""
    hub = FakeHub(internet=False)
    tracker = Tracker()
    first = connect(hub, 100.0, minutes=60)
    tracker.session(first)
    hub.boot(end_of(first) + 5)
    frames = connect(hub, end_of(first) + 40)
    assert tracker.session(frames) == Outcome(
        REBOOTED, TIER_COUNTERS, index_of(frames, "BroadcastMemory")
    )


def test_never_synced_hub_network_drop_is_undecided() -> None:
    """No internet, no reboot: counters grow and the clock decides nothing."""
    hub = FakeHub(internet=False)
    tracker = Tracker()
    first = connect(hub, 100.0, minutes=3)
    tracker.session(first)
    frames = connect(hub, end_of(first) + 63, minutes=4)
    assert tracker.session(frames) == Outcome(None, None, None)


def test_never_synced_hub_reboot_after_a_short_boot_is_undecided() -> None:
    """Known limit: the new boot's counters already exceed the old boot's."""
    hub = FakeHub(internet=False)
    tracker = Tracker()
    first = connect(hub, 100.0, minutes=1)
    tracker.session(first)
    hub.boot(end_of(first) + 5)
    # By the first tick, this boot has allocated more than the old one.
    frames = connect(hub, end_of(first) + 3600, minutes=3)
    assert tracker.session(frames) == Outcome(None, None, None)


def test_clock_sync_between_sessions_is_not_a_reboot() -> None:
    """Unsynced baseline, synced candidate (firstSystemTime 0 -> nonzero)."""
    hub = FakeHub(internet=False)
    tracker = Tracker()
    first = connect(hub, 100.0, minutes=3)
    tracker.session(first)
    assert tracker.baseline is not None
    assert tracker.baseline.first_system_time == 0
    assert tracker.baseline.current_time < VALID_TIME_MIN
    hub.internet = True
    hub.sync(end_of(first) + 10)
    frames = connect(hub, end_of(first) + 40, minutes=3)
    assert tracker.session(frames) == Outcome(None, None, None)


def test_clock_sync_inside_a_trusted_session_updates_the_baseline() -> None:
    """A sync during a trusted session is an update: the next drop is R3."""
    hub = FakeHub(internet=False)
    tracker = Tracker()
    first = connect(hub, 100.0, minutes=1)
    sync_at = end_of(first) + 1
    hub.internet = True
    hub.sync(sync_at)
    first += [(at, f) for at, f in connect(hub, sync_at + 1, minutes=2)]
    tracker.session(first)
    assert tracker.baseline is not None
    assert tracker.baseline.first_system_time == utc_at(sync_at)
    frames = connect(hub, end_of(first) + 63)
    assert tracker.session(frames).verdict == NOT_REBOOTED


def test_eliot_errors_frames_do_not_count() -> None:
    """A seeded-looking local time in EliotErrors is not a CurrentTime."""
    hub = FakeHub(tz=3600)
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    start = end_of(first) + 63
    frames: Frames = [
        (start, tz_changed(hub.eff)),
        (start + 1, eliot_errors(SEEDED_TIME + 50)),
    ]
    frames += connect(hub, start + 2)
    outcome = tracker.session(frames)
    assert outcome.verdict == NOT_REBOOTED
    assert outcome.index == index_of(frames, "BroadcastDiagnostics")


def test_outage_longer_than_the_previous_uptime() -> None:
    """A 5 min boot, then a 3 h outage with a reboot: still rebooted."""
    for internet, tier, after in (
        (True, TIER_FIRST_SYNC, NOT_REBOOTED),
        (False, TIER_SEEDED_CLOCK, None),
    ):
        hub = FakeHub()
        tracker = Tracker()
        first = connect(hub, 100.0, minutes=5)
        tracker.session(first)
        hub.internet = internet
        hub.boot(end_of(first) + 2 * 3600)
        frames = connect(hub, end_of(first) + 3 * 3600)
        outcome = tracker.session(frames)
        assert (outcome.verdict, outcome.tier) == (REBOOTED, tier)
        # The new boot's counters already exceed the old boot's: R4 alone
        # would not have seen it.
        assert tracker.baseline is not None
        assert tracker.baseline.malloc_count > FakeHub.BOOT_ALLOCATIONS + 40 * 400
        # The next drop, without a reboot, compares with this boot.
        assert tracker.session(connect(hub, end_of(frames) + 63)).verdict == after


def test_several_reboots_in_a_row() -> None:
    """Every reboot is seen against the last trusted session."""
    hub = FakeHub()
    tracker = Tracker()
    frames = connect(hub, 100.0)
    tracker.session(frames)
    tiers = []
    for internet in (True, True, False, False, True):
        hub.internet = internet
        hub.boot(end_of(frames) + 5)
        frames = connect(hub, end_of(frames) + 40, minutes=30)
        outcome = tracker.session(frames)
        assert outcome.verdict == REBOOTED, (internet, outcome)
        tiers.append(outcome.tier)
    assert tiers == [
        TIER_FIRST_SYNC,
        TIER_FIRST_SYNC,
        TIER_SEEDED_CLOCK,
        TIER_COUNTERS,
        TIER_COUNTERS,
    ]


def test_two_reboots_in_one_outage() -> None:
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    hub.boot(end_of(first) + 5)
    hub.boot(end_of(first) + 200)
    frames = connect(hub, end_of(first) + 240)
    assert tracker.session(frames).verdict == REBOOTED


def test_session_dropped_before_reconciliation_keeps_the_baseline() -> None:
    """The next session is compared with the last trusted one."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    trusted = replace(tracker.baseline)
    hub.boot(end_of(first) + 5)
    # The reply arrives (undecided with internet), then the hub drops again.
    short = connect(hub, end_of(first) + 40, minutes=0)
    assert tracker.session(short, reconciled=False) == Outcome(None, None, None)
    assert tracker.baseline == trusted
    frames = connect(hub, end_of(short) + 63)
    assert tracker.session(frames).verdict == REBOOTED


def test_unreconciled_session_with_verdict_keeps_the_baseline() -> None:
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    trusted = replace(tracker.baseline)
    hub.internet = False
    hub.boot(end_of(first) + 5)
    second = connect(hub, end_of(first) + 40)
    assert tracker.session(second, reconciled=False).verdict == REBOOTED
    assert tracker.baseline == trusted
    third = connect(hub, end_of(second) + 63)
    assert tracker.session(third) == Outcome(REBOOTED, TIER_SEEDED_CLOCK, 0)


def test_mcuid_change_between_sessions() -> None:
    """Another hub at the same address: unknown at its first diagnostics."""
    hub = FakeHub()
    tracker = Tracker()
    first = connect(hub, 100.0)
    tracker.session(first)
    hub.mcuid = OTHER_MCUID
    frames = connect(hub, end_of(first) + 63)
    assert tracker.session(frames) == Outcome(
        UNKNOWN, TIER_MCUID, index_of(frames, "BroadcastDiagnostics")
    )


def _random_timeline(rng: random.Random, *, reboots: bool) -> None:
    """Sessions and outages with syncs, offset changes and maybe reboots."""
    hub = FakeHub(
        internet=rng.random() < 0.6,
        tz=rng.choice([-10800, -7200, 0, 3600, 19800]),
    )
    tracker = Tracker()
    frames = connect(hub, 100.0 + rng.random() * 50, minutes=rng.randint(0, 3))
    tracker.session(frames)
    rebooted_since_baseline = False
    for _ in range(rng.randint(2, 6)):
        outage_start = end_of(frames)
        outage = rng.choice([25, 63, 300, 3600, 86400])
        middle = outage_start + outage / 2
        if rng.random() < 0.3:
            hub.internet = not hub.internet
        if rng.random() < 0.2:
            hub.shift_offset(middle - 1, rng.choice([3600, -3600]))
        if reboots and rng.random() < 0.5:
            hub.boot(middle)
            rebooted_since_baseline = True
            if rng.random() < 0.3:
                hub.boot(middle + outage / 4)
        if hub.internet and rng.random() < 0.7:
            hub.sync(middle + 2)
        reconciled = rng.random() < 0.8
        frames = connect(hub, outage_start + outage, minutes=rng.randint(0, 3))
        outcome = tracker.session(frames, reconciled=reconciled)
        if rebooted_since_baseline:
            assert outcome.verdict != NOT_REBOOTED, outcome
        else:
            assert outcome.verdict != REBOOTED, outcome
        if reconciled:
            rebooted_since_baseline = False


@pytest.mark.parametrize("seed", range(150))
def test_random_timelines_without_reset_never_reboot(seed: int) -> None:
    _random_timeline(random.Random(seed), reboots=False)


@pytest.mark.parametrize("seed", range(150))
def test_random_timelines_with_resets_are_never_not_rebooted(seed: int) -> None:
    _random_timeline(random.Random(1000 + seed), reboots=True)


# ---- boot_estimate ----


@pytest.mark.parametrize("tz", [TZ, -7200, 0, 3600, 19800])
def test_boot_estimate_seeded_clock(tz: int) -> None:
    """now - (CurrentTime - 1429810320 + EffectiveTimeZone)."""
    hub = FakeHub(1000.0, internet=False, tz=tz)
    m = Marker()
    update(m, hub.report_system_properties(1300.0), 1300.0)
    assert seeded_uptime(m) == 300
    assert boot_estimate(m, utc_datetime(1300.0)) == utc_datetime(1000.0)


def test_boot_estimate_sign() -> None:
    m = Marker(current_time=SEEDED_TIME + 300 + 10800, effective_tz=-10800)
    now = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
    assert boot_estimate(m, now) == now - timedelta(seconds=300)
    m = Marker(current_time=SEEDED_TIME + 300 - 3600, effective_tz=3600)
    assert boot_estimate(m, now) == now - timedelta(seconds=300)


def test_boot_estimate_accounts_for_time_since_receipt() -> None:
    hub = FakeHub(1000.0, internet=False)
    m = Marker()
    update(m, hub.ping(1300.0, 1), 1300.0)
    update(m, tz_changed(hub.eff), 1301.0)
    assert boot_estimate(m, utc_datetime(1400.0), 1400.0) == utc_datetime(1000.0)
    # Without monotonic, now is taken as the receipt time.
    assert boot_estimate(m, utc_datetime(1300.0)) == utc_datetime(1000.0)


def test_boot_estimate_first_system_time_is_utc() -> None:
    m = Marker(current_time=NOW_UTC, effective_tz=TZ, first_system_time=FIRST_SYNC)
    estimate = boot_estimate(m, utc_datetime(5000.0))
    assert estimate == datetime.fromtimestamp(FIRST_SYNC, tz=UTC)
    assert estimate is not None and estimate.utcoffset() == timedelta(0)
    # The clock unknown, firstSystemTime known: still the first sync.
    assert boot_estimate(
        Marker(first_system_time=FIRST_SYNC), utc_datetime(5000.0)
    ) == datetime.fromtimestamp(FIRST_SYNC, tz=UTC)


def test_boot_estimate_with_internet_is_the_first_sync() -> None:
    hub = FakeHub(1000.0)
    m = Marker()
    for frame in hub.minute(1100.0):
        update(m, frame, 1100.0)
    assert boot_estimate(m, utc_datetime(1100.0)) == utc_datetime(1001.0)


@pytest.mark.parametrize(
    "m",
    [
        Marker(),
        Marker(current_time=NOW_UTC, effective_tz=TZ, first_system_time=0),
        Marker(current_time=NOW_UTC, effective_tz=TZ),
        Marker(first_system_time=0),
        Marker(current_time=SEEDED_TIME + 300 - TZ),  # offset unknown
        Marker(current_time=SEEDED_TIME + 300 - TZ, first_system_time=0),
        Marker(current_time=SEEDED_TIME - 100 - TZ, effective_tz=TZ),  # negative
        Marker(current_time=0, effective_tz=TZ),
    ],
)
def test_boot_estimate_unknown(m: Marker) -> None:
    """Never 1970, never in the future."""
    assert boot_estimate(m, utc_datetime(5000.0)) is None
