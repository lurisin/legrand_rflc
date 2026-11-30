"""Hub restarts across reconnections, end to end on the real hub.py.

The Reconciler's verdict (reconcile.py), the holds and re-asserts of the
light entities and the on-then-off for an off during a hold (light.py),
against LC7001Emulator. The emulator keeps the hub's belief (zone.power)
apart from the physical lamp (zone.lamp_on), and drops a command whose
Power matches the hub's belief, as the firmware does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from custom_components.legrand_rflc import reboot
from custom_components.legrand_rflc import reconcile as reconcile_module
from custom_components.legrand_rflc.const import (
    COMMAND_TIMEOUT,
    DOMAIN,
    REASSERT_CONFIRM,
)
from custom_components.legrand_rflc.reconcile import Reconciler

from .conftest import TIME_SCALE, EmulatedIntegration
from .lc7001_emulator import (
    DIMMER,
    SWITCH,
    VALID_TIME_MIN,
    EmulatedZone,
    LC7001Emulator,
    ReplyRule,
)

RECONCILE_LOGGER = "custom_components.legrand_rflc.reconcile"
LIGHT_LOGGER = "custom_components.legrand_rflc.light"

SWITCH_ON = 0
DIMMER_ON = 1
ZONE_OFF = 2
ON_ZONES = (SWITCH_ON, DIMMER_ON)
# 75 -> HA brightness 191 -> 74: only the hub's raw level gives 75 back.
LEVEL = 75
# What HA shows before every outage.
SHOWN = {SWITCH_ON: STATE_ON, DIMMER_ON: STATE_ON, ZONE_OFF: STATE_OFF}
# A cap that the scaled asyncio turns into 0.3 s.
SHORT_CAP = 10.0
# A refresh retry that the scaled asyncio turns into 3 s: the session stays
# open while a report is held back.
LONG_RETRY = 100.0
OTHER_MCUID = "11111111 22222222 33333333 44444444"
SCALED_REASSERT_CONFIRM = REASSERT_CONFIRM * TIME_SCALE

HELD = "held"
QUEUED = "queued"
REASSERTING = "reasserting"
DONE = "done"


@pytest.fixture
def emulated_zones() -> list[EmulatedZone]:
    """A switch on, a dimmer on at LEVEL, a dimmer off at 100."""
    return [
        EmulatedZone(SWITCH_ON, "Hall", SWITCH, power=True),
        EmulatedZone(DIMMER_ON, "Lounge", DIMMER, power=True, power_level=LEVEL),
        EmulatedZone(ZONE_OFF, "Porch", DIMMER, power=False, power_level=100),
    ]


# ---- helpers ----


def _reconciler(emulated: EmulatedIntegration) -> Reconciler:
    return emulated.entry.runtime_data.reconciler


def _session_zones(emulated: EmulatedIntegration) -> dict[int, str] | None:
    """Zone states of the unreconciled session; None once reconciled."""
    session = _reconciler(emulated)._session  # noqa: SLF001
    return None if session is None else dict(session.zones)


def _set_zone_requests(
    emulated: EmulatedIntegration, connection: int | None = None
) -> list[tuple[int, dict]]:
    return [
        (frame.message["ZID"], frame.message["PropertyList"])
        for frame in emulated.emulator.requests(
            "SetZoneProperties", connection=connection
        )
    ]


def _records(
    caplog: pytest.LogCaptureFixture, logger: str, level: int = logging.WARNING
) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == logger and record.levelno == level
    ]


async def _call_light(
    hass: HomeAssistant, service: str, entity_id: str, **data: Any
) -> None:
    await hass.services.async_call(
        "light", service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )


class StateLog:
    """Every state written for the light entities, per zone."""

    def __init__(self, hass: HomeAssistant, emulated: EmulatedIntegration) -> None:
        self._zids = {emulated.entity_id(zid): zid for zid in emulated.emulator.zones}
        self.changes: list[tuple[int, str]] = []
        self.remove = hass.bus.async_listen(EVENT_STATE_CHANGED, self._record)

    @callback
    def _record(self, event: Event) -> None:
        zid = self._zids.get(event.data["entity_id"])
        new_state = event.data["new_state"]
        if zid is not None and new_state is not None:
            self.changes.append((zid, new_state.state))

    def states(self, zid: int) -> list[str]:
        return [state for z, state in self.changes if z == zid]


async def _first_session(emulated: EmulatedIntegration) -> reboot.Marker:
    """A minute tick of the first session: firstSystemTime and counters."""
    await emulated.emulator.minute()
    reconciler = _reconciler(emulated)
    await emulated.wait_until(
        lambda: reconciler._baseline is not None  # noqa: SLF001
        and reconciler._baseline.first_system_time,  # noqa: SLF001
        what="baseline with firstSystemTime",
    )
    return reconciler._baseline  # noqa: SLF001


async def _reconnect_after(
    emulated: EmulatedIntegration, action: Callable[[], Awaitable[Any]]
) -> int:
    """Run action (a drop, an outage, a reboot); return the new connection."""
    emulator = emulated.emulator
    number = len(emulator.connections) + 1
    authentications = emulated.event_count("authenticated")
    await action()
    await emulator.wait_authenticated(number)
    await emulated.wait_hub_event("authenticated", authentications + 1)
    return number


async def _outage(
    emulated: EmulatedIntegration, changes: dict[int, dict[str, Any]] | None = None
) -> int:
    """The hub unreachable (no reboot); changes made at the wall meanwhile."""
    emulator = emulated.emulator

    async def outage() -> None:
        async with emulator.offline():
            await emulated.wait_states(dict.fromkeys(SHOWN, STATE_UNAVAILABLE))
            for zid, change in (changes or {}).items():
                emulator.set_zone(zid, **change)

    return await _reconnect_after(emulated, outage)


async def _wait_zones(
    emulated: EmulatedIntegration, expected: dict[int, str]
) -> None:
    await emulated.wait_until(
        lambda: (zones := _session_zones(emulated)) is not None
        and all(zones.get(zid) == state for zid, state in expected.items()),
        what=f"session zones {expected}",
    )


async def _wait_reconciled(emulated: EmulatedIntegration, timeout: float = 2.0) -> None:
    await emulated.wait_until(
        lambda: _session_zones(emulated) is None, timeout, "session reconciled"
    )


def _record_sends(emulated: EmulatedIntegration) -> list[tuple[float, dict]]:
    """Record (loop time, message) of every request the Hub writes."""
    hub = emulated.hub
    sent: list[tuple[float, dict]] = []
    send = hub.send

    async def recording_send(message: dict) -> None:
        sent.append((asyncio.get_running_loop().time(), dict(message)))
        await send(message)

    patcher = patch.object(hub, "send", recording_send)
    patcher.start()
    emulated.stop_patches = getattr(emulated, "stop_patches", [])
    emulated.stop_patches.append(patcher.stop)
    return sent


def _record_power_on(emulated: EmulatedIntegration, zid: int) -> list[float]:
    """Loop times at which the Hub read a Power true broadcast for zid."""
    hub = emulated.hub
    times: list[float] = []

    async def record(message: dict) -> None:
        if message.get("PropertyList", {}).get("Power") is True:
            times.append(asyncio.get_running_loop().time())

    hub.on(f"{hub.EVENT_ZONE_PROPERTIES_CHANGED}:{zid}", record)
    return times


@pytest.fixture
async def emulated_rec(emulated_setup: EmulatedIntegration) -> Any:
    """emulated_setup, with the send recorders undone at teardown."""
    yield emulated_setup
    for stop in getattr(emulated_setup, "stop_patches", []):
        stop()


# ---- first connection ----


async def test_first_connection_uses_the_hub_and_records_the_baseline(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """At HA start: hub states as they are, a baseline, no hold."""
    emulated = emulated_setup
    emulator = emulated.emulator
    reconciler = _reconciler(emulated)
    baseline = await _first_session(emulated)

    assert emulated.states() == SHOWN
    assert reconciler._session is None  # noqa: SLF001
    assert reconciler._trusted  # noqa: SLF001
    assert baseline.current_time is not None
    assert baseline.current_time >= VALID_TIME_MIN
    assert baseline.effective_tz == 0
    assert baseline.first_system_time == emulator.first_system_time
    assert baseline.mcuid == emulator.mcuid
    assert baseline.malloc_count is not None and baseline.free_count is not None
    assert _set_zone_requests(emulated) == []
    info = reconciler.restart_info
    assert info.verdict is None
    assert info.boot_estimate == datetime.fromtimestamp(
        emulator.first_system_time, tz=UTC
    )
    assert info.diagnostic_errors == dict.fromkeys(
        reconcile_module.DIAGNOSTIC_ERRORS, 0
    )


# ---- reboot ----


@pytest.mark.parametrize(
    ("internet", "tier"),
    [(True, reboot.TIER_FIRST_SYNC), (False, reboot.TIER_SEEDED_CLOCK)],
    ids=["internet-first-diagnostics", "no-internet-system-properties"],
)
async def test_reboot_reasserts_the_zones_the_hub_forgot(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    internet: bool,
    tier: str,
) -> None:
    """HA keeps showing the lamps on; each is re-asserted once, at its level.

    With internet the boot syncs at once, so the verdict waits for the first
    BroadcastDiagnostics (R3). Without, the ReportSystemProperties reply
    already shows a freshly seeded clock (R2).
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)

    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=internet)
    )
    if internet:
        await _wait_zones(
            emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD, ZONE_OFF: DONE}
        )
        assert emulated.states() == SHOWN
        assert _set_zone_requests(emulated, connection) == []
        await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    assert emulated.states() == SHOWN
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)
    hall, lounge, porch = (emulator.zones[zid] for zid in (0, 1, 2))
    assert hall.power and lounge.power and lounge.power_level == LEVEL
    assert not porch.power and not porch.lamp_on

    ids = [emulated.entity_id(zid) for zid in ON_ZONES]
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        f"127.0.0.1: reconnection verdict: rebooted (tier {tier})"
    ]
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"127.0.0.1: the hub restarted (tier {tier}) and forgot the zone "
        f"states; re-asserted: {', '.join(ids)}; failed: none"
    ]
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, tier)
    assert info.reasserted_zones == ids
    assert info.failed_reasserts == []
    assert info.detected_at is not None
    assert info.boot_estimate is not None

    # The hub believes them on again: an off really turns them off.
    for zid in ON_ZONES:
        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert not hall.lamp_on and not lounge.lamp_on
    assert len(_set_zone_requests(emulated, connection)) == 4


@pytest.mark.parametrize(
    "emulator_options",
    [{"broadcast_before_reply": True}, {"broadcast_before_reply": False}],
    ids=["broadcast-first", "reply-first"],
)
async def test_reassert_is_confirmed_in_either_order(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The ZID listener is registered before the send: both orders confirm."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_reconciled(emulated)

    assert len(_set_zone_requests(emulated, connection)) == 2
    info = _reconciler(emulated).restart_info
    assert info.reasserted_zones == [emulated.entity_id(zid) for zid in ON_ZONES]
    assert info.failed_reasserts == []
    assert not any("re-assert failed" in m for m in _records(caplog, RECONCILE_LOGGER))


async def test_reassert_runs_one_zone_at_a_time(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration
) -> None:
    """The next zone is sent only once the previous one is confirmed."""
    emulated = emulated_rec
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.05  # the RF task is busy: reply first
    sent = _record_sends(emulated)
    confirmed = _record_power_on(emulated, SWITCH_ON)
    await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
    await _wait_reconciled(emulated)

    sends = [
        (t, message["ZID"])
        for t, message in sent
        if message.get("Service") == "SetZoneProperties"
    ]
    assert [zid for _t, zid in sends] == [SWITCH_ON, DIMMER_ON]
    assert len(confirmed) == 1
    assert sends[1][0] > confirmed[0]


async def test_reassert_without_reply_but_shown_on_counts(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The dimmer's reply is lost, its Power true broadcast is not: done."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.drop_replies(
        lambda _conn, request: request.get("Service") == "SetZoneProperties"
        and request.get("ZID") == DIMMER_ON
    )
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_reconciled(emulated)

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    info = _reconciler(emulated).restart_info
    assert info.reasserted_zones == [emulated.entity_id(zid) for zid in ON_ZONES]
    assert info.failed_reasserts == []
    assert not any("re-assert failed" in m for m in _records(caplog, RECONCILE_LOGGER))


async def test_failed_reassert_is_reported(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error reply: one attempt, listed as failed; HA still shows on."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    reconciler = _reconciler(emulated)
    changes: list[reconcile_module.RestartInfo] = []
    remove = reconciler.async_add_listener(
        lambda: changes.append(reconciler.restart_info)
    )
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})
    # The hub now rejects the dimmer's SetZoneProperties.
    del emulator.zones[DIMMER_ON]
    await _wait_reconciled(emulated)
    remove()

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    hall, lounge = (emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"{lounge}: re-assert failed: hub error: Zone ID {DIMMER_ON} doesn't exist.",
        "127.0.0.1: the hub restarted (tier R2) and forgot the zone states; "
        f"re-asserted: {hall}; failed: {lounge}",
    ]
    info = reconciler.restart_info
    assert (info.reasserted_zones, info.failed_reasserts) == ([hall], [lounge])
    # The listener saw the verdict, then the re-assert result.
    assert changes[0].verdict == reboot.REBOOTED
    assert changes[-1].failed_reasserts == [lounge]
    # The lamp is still on, whatever the hub believes.
    assert emulated.state(DIMMER_ON) == STATE_ON


def _broadcast_for(
    emulator: LC7001Emulator, zid: int, properties: dict[str, Any] | None
) -> Any:
    """Patch the hub's ZonePropertiesChanged for zid: properties, or none."""
    original = emulator.broadcast_zone_changed

    async def broadcast(z: int) -> None:
        if z != zid:
            await original(z)
        elif properties is not None:
            await emulator.broadcast(
                {
                    "ID": 0,
                    "Service": "ZonePropertiesChanged",
                    "ZID": z,
                    "PropertyList": properties,
                    "Status": "Success",
                }
            )

    return patch.object(emulator, "broadcast_zone_changed", broadcast)


@pytest.mark.parametrize(
    ("properties", "lose_reply", "failure"),
    [
        (None, False, f"no confirmation from the hub within {REASSERT_CONFIRM} s"),
        (None, True, f"no reply within {COMMAND_TIMEOUT} s"),
        (
            {"PowerLevel": LEVEL, "Power": False},
            False,
            f"no confirmation from the hub within {REASSERT_CONFIRM} s",
        ),
    ],
    ids=["no-broadcast", "no-reply-no-broadcast", "power-false-broadcast"],
)
async def test_unconfirmed_reassert_is_reported(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    properties: dict[str, Any] | None,
    lose_reply: bool,
    failure: str,
) -> None:
    """Only a Power true from the hub confirms a re-assert.

    A Success reply without it, no reply and no sign, or a Power false
    broadcast (e.g. the hub storing a new level for a zone it believes off,
    Sources/RFM100_Tasks.c:2730-2749): failed, with a WARNING.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    if lose_reply:
        emulator.drop_replies(
            lambda _conn, request: request.get("Service") == "SetZoneProperties"
            and request.get("ZID") == DIMMER_ON
        )
    with _broadcast_for(emulator, DIMMER_ON, properties):
        await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
        await _wait_reconciled(emulated)

    hall, lounge = (emulated.entity_id(zid) for zid in ON_ZONES)
    info = _reconciler(emulated).restart_info
    assert (info.reasserted_zones, info.failed_reasserts) == ([hall], [lounge])
    warnings = _records(caplog, RECONCILE_LOGGER)
    assert f"{lounge}: re-assert failed: {failure}" in warnings
    assert warnings[-1] == (
        "127.0.0.1: the hub restarted (tier R2) and forgot the zone states; "
        f"re-asserted: {hall}; failed: {lounge}"
    )


async def test_restart_announced_before_the_drop_decides_at_authentication(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A watchdog REBOOT frame in the trusted session: R1, no minute needed."""
    emulated = emulated_setup
    emulator = emulated.emulator
    # No minute tick at all: only the announcement can decide.
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(announce="watchdog")
    )
    await _wait_reconciled(emulated)

    assert [zid for zid, _p in _set_zone_requests(emulated, connection)] == [
        SWITCH_ON,
        DIMMER_ON,
    ]
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_ANNOUNCED)
    # The new baseline has no announcement: the next drop is judged anew.
    assert not _reconciler(emulated)._baseline.announced_restart  # noqa: SLF001


async def test_restart_announced_in_an_unreconciled_session_is_kept(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The session that saw the announcement drops: the next one has R1.

    Without a minute tick in the last session only the announcement,
    carried into the kept baseline, can decide.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await _reconnect_after(emulated, emulator.drop)
    session = _reconciler(emulated)._session  # noqa: SLF001
    assert session is not None and session.verdict is None
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(announce="watchdog")
    )
    await _wait_reconciled(emulated)

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_ANNOUNCED)


# ---- network drop without reboot ----


async def test_drop_without_reboot_the_hubs_off_wins(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Switched off at the wall during the outage: held, then off; no send."""
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: DONE, ZONE_OFF: DONE})
    assert emulated.state(SWITCH_ON) == STATE_ON

    await emulator.minute()
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_ON})
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert not emulator.zones[SWITCH_ON].lamp_on
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        "127.0.0.1: reconnection verdict: not_rebooted (tier R3)"
    ]
    assert _records(caplog, RECONCILE_LOGGER) == []


async def test_dimmer_off_at_another_level_is_applied_at_once(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Off at 75 is not the boot default: shown before any verdict."""
    emulated = emulated_setup
    await _first_session(emulated)
    connection = await _outage(emulated, {DIMMER_ON: {"power": False}})
    await emulated.wait_states({DIMMER_ON: STATE_OFF})

    session = _reconciler(emulated)._session  # noqa: SLF001
    assert session is not None and session.verdict is None
    assert session.zones[DIMMER_ON] == DONE
    assert _set_zone_requests(emulated, connection) == []


async def test_another_hub_is_unknown_and_the_hubs_off_wins(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A different MCUID (R0) decides "unknown" before the cap: nothing sent."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.mcuid = OTHER_MCUID
    connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
    await _wait_zones(emulated, {SWITCH_ON: HELD})

    await emulator.minute()
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert not emulator.zones[SWITCH_ON].lamp_on
    assert emulated.state(DIMMER_ON) == STATE_ON
    reconciler = _reconciler(emulated)
    info = reconciler.restart_info
    assert (info.verdict, info.tier) == (reboot.UNKNOWN, reboot.TIER_MCUID)
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: cannot tell whether the hub restarted (tier R0); its report "
        "wins, nothing is re-asserted; shown as reported: "
        f"{emulated.entity_id(SWITCH_ON)}"
    ]
    # Only the cap arms the late proof.
    assert reconciler._late is None  # noqa: SLF001


# ---- a zone's first report after the verdict ----


def _hold_switch_reports(emulated: EmulatedIntegration) -> ReplyRule:
    """Hold the replies to the switch's report requests of the next session."""
    emulator = emulated.emulator
    number = len(emulator.connections) + 1
    return emulator.hold_replies(
        lambda conn, request: conn == number
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )


async def _release_late_report(
    emulated: EmulatedIntegration,
    held: ReplyRule,
    connection: int,
    verdict: str,
    log: StateLog,
) -> None:
    """Release the switch's report after the verdict: the hub's off wins."""
    session = _reconciler(emulated)._session  # noqa: SLF001
    # The verdict came first: the switch has not reported yet.
    assert session is not None and session.verdict == verdict
    assert session.zones[SWITCH_ON] == "new"
    assert emulated.state(SWITCH_ON) == STATE_ON

    await emulated.emulator.release_replies(held)
    await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == []
    assert emulated.state(SWITCH_ON) == STATE_OFF
    assert log.states(SWITCH_ON)[-1] == STATE_OFF
    assert not emulated.emulator.zones[SWITCH_ON].lamp_on
    assert emulated.state(DIMMER_ON) == STATE_ON


async def test_report_after_not_rebooted_is_applied(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """R3 "not_rebooted" before the switch's report (e.g. a lost reply)."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    held = _hold_switch_reports(emulated)
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await emulator.wait_request(
            "ReportZoneProperties", connection=connection, zid=SWITCH_ON
        )
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict
            == reboot.NOT_REBOOTED,
            what="not_rebooted",
        )
        await _release_late_report(
            emulated, held, connection, reboot.NOT_REBOOTED, log
        )


async def test_report_after_unknown_from_another_hub_is_applied(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """R0 "unknown" (another MCUID) before the switch's report."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    held = _hold_switch_reports(emulated)
    emulator.mcuid = OTHER_MCUID
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await emulator.wait_request(
            "ReportZoneProperties", connection=connection, zid=SWITCH_ON
        )
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.tier == reboot.TIER_MCUID,
            what="unknown (R0)",
        )
        await _release_late_report(emulated, held, connection, reboot.UNKNOWN, log)


async def test_report_after_unknown_at_the_cap_is_applied(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The cap before the switch's report.

    With the real constants the refresh gives up long before the cap; the
    shortened cap and the long retry only force this order.
    """
    emulated = emulated_setup
    log = StateLog(hass, emulated)
    held = _hold_switch_reports(emulated)
    with (
        patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP),
        patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY),
    ):
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict == reboot.UNKNOWN,
            what="unknown at the cap",
        )
        await _release_late_report(emulated, held, connection, reboot.UNKNOWN, log)


# ---- the cap ----


async def test_unknown_at_the_cap_the_hub_wins(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing can decide (no minute tick ever): at the cap the report wins."""
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await _wait_zones(emulated, {SWITCH_ON: HELD})
        await emulated.wait_states({SWITCH_ON: STATE_OFF})
        await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert emulated.state(DIMMER_ON) == STATE_ON
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: cannot tell whether the hub restarted (no proof within "
        f"{SHORT_CAP} s); its report wins, nothing is re-asserted; shown as "
        f"reported: {emulated.entity_id(SWITCH_ON)}"
    ]
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.UNKNOWN, None)


async def test_late_proof_after_the_cap_sends_nothing_and_warns(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first diagnostics after the cap prove the reboot: only a WARNING."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        connection = await _reconnect_after(emulated, emulator.reboot)
        await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
        await _wait_reconciled(emulated)
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict == reboot.REBOOTED,
            what="late verdict",
        )

    assert _set_zone_requests(emulated, connection) == []
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    warnings = _records(caplog, RECONCILE_LOGGER)
    assert len(warnings) == 2
    assert warnings[0].startswith("127.0.0.1: cannot tell whether the hub restarted")
    assert warnings[1] == (
        f"127.0.0.1: the hub had restarted (tier R3, proof after the {SHORT_CAP} s "
        f"limit); nothing was re-asserted. Shown off at the limit and maybe "
        f"still on: {ids}"
    )
    assert emulator.zones[SWITCH_ON].lamp_on and emulator.zones[DIMMER_ON].lamp_on
    assert _reconciler(emulated).restart_info.tier == reboot.TIER_FIRST_SYNC


# ---- newer information during a hold ----


@pytest.mark.parametrize(
    ("zid", "step_one"),
    [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ],
    ids=["switch", "dimmer"],
)
async def test_off_during_a_hold_is_on_then_off(
    hass: HomeAssistant,
    emulated_rec: EmulatedIntegration,
    zid: int,
    step_one: dict,
) -> None:
    """The off goes only after the hub showed the zone on; the lamp ends off."""
    emulated = emulated_rec
    emulator = emulated.emulator
    other = DIMMER_ON if zid == SWITCH_ON else SWITCH_ON
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.05  # the RF task is busy: reply first
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, zid)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))

    assert [p for z, p in _set_zone_requests(emulated, connection) if z == zid] == [
        step_one,
        {"Power": False},
    ]
    off_sent = [
        t
        for t, message in sent
        if message.get("Service") == "SetZoneProperties"
        and message["ZID"] == zid
        and message["PropertyList"] == {"Power": False}
    ]
    assert len(shown_on) == 1 and len(off_sent) == 1
    assert off_sent[0] > shown_on[0]
    lamp = emulator.zones[zid]
    # The reply comes before the RF task acts (rf_broadcast_delay).
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")
    assert not lamp.power
    await emulated.wait_states({zid: STATE_OFF})

    # The command ended the hold: the verdict re-asserts only the other.
    await emulator.minute()
    await _wait_reconciled(emulated)
    assert [z for z, _p in _set_zone_requests(emulated, connection)] == [
        zid,
        zid,
        other,
    ]
    assert emulated.state(zid) == STATE_OFF and not lamp.lamp_on


async def test_off_during_a_hold_ignores_a_power_false_broadcast(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Step 1 waits for Power true; a Power false frame does not release it."""
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulated.entity_id(SWITCH_ON)
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    with _broadcast_for(emulator, SWITCH_ON, {"PowerLevel": 100, "Power": False}):
        start = asyncio.get_running_loop().time()
        await _call_light(hass, SERVICE_TURN_OFF, hall)
        elapsed = asyncio.get_running_loop().time() - start

    assert [
        p for z, p in _set_zone_requests(emulated, connection) if z == SWITCH_ON
    ] == [{"Power": True}, {"Power": False}]
    assert elapsed >= SCALED_REASSERT_CONFIRM, f"off after {elapsed:.3f} s"
    assert _records(caplog, LIGHT_LOGGER) == [
        f"{hall}: the hub did not show the light on within "
        f"{REASSERT_CONFIRM} s; sending the off anyway"
    ]


@pytest.mark.parametrize("ending", ["report", "no-sign", "drop"])
async def test_off_before_the_zones_report_is_on_then_off(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    ending: str,
) -> None:
    """An off for an unreported zone HA shows on, in an unreconciled session.

    No reboot: the hub believes the switch on, so step 1 is a same-state
    on that it drops without a broadcast. The sign that the hub believes
    the zone on is then its report (held back here until released); with
    no sign at all the off goes after REASSERT_CONFIRM with a WARNING; a
    drop during the wait fails the command at once.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulated.entity_id(SWITCH_ON)
    number = len(emulator.connections) + 1
    held = emulator.hold_replies(
        lambda conn, request: conn == number
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    assert await _outage(emulated) == number
    await _wait_zones(emulated, {SWITCH_ON: "new", DIMMER_ON: DONE})
    call = asyncio.create_task(_call_light(hass, SERVICE_TURN_OFF, hall))
    await emulator.wait_request("SetZoneProperties", connection=number, zid=SWITCH_ON)
    start = asyncio.get_running_loop().time()
    lamp = emulator.zones[SWITCH_ON]

    if ending == "drop":
        await emulator.drop()
        with pytest.raises(HomeAssistantError) as error:
            await call
        assert error.value.translation_key == "not_connected"
        elapsed = asyncio.get_running_loop().time() - start
        assert elapsed < SCALED_REASSERT_CONFIRM / 2, f"failed after {elapsed:.3f} s"
        assert lamp.lamp_on
        return

    if ending == "report":
        await emulator.release_replies(held)
    await call
    elapsed = asyncio.get_running_loop().time() - start

    assert [p for z, p in _set_zone_requests(emulated, number) if z == SWITCH_ON] == [
        {"Power": True},
        {"Power": False},
    ]
    assert emulator.rf(SWITCH_ON, power=True, connection=number)[0].transmitted is False
    assert not lamp.lamp_on and not lamp.power
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    warnings = _records(caplog, LIGHT_LOGGER)
    if ending == "report":
        assert elapsed < SCALED_REASSERT_CONFIRM / 2, f"done after {elapsed:.3f} s"
        assert warnings == []
    else:
        assert elapsed >= SCALED_REASSERT_CONFIRM
        assert warnings == [
            f"{hall}: the hub did not show the light on within "
            f"{REASSERT_CONFIRM} s; sending the off anyway"
        ]


async def test_off_before_the_zones_report_for_a_zone_shown_off_is_plain(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """An off for an unreported zone HA shows off: turn_off is unchanged.

    Only a zone HA shows on is sent as on-then-off before its report; here
    the off goes alone and the hub drops it, so the lamp never lights.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulated.entity_id(ZONE_OFF)
    number = len(emulator.connections) + 1
    held = emulator.hold_replies(
        lambda conn, request: conn == number
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == ZONE_OFF
    )
    assert await _outage(emulated) == number
    await _wait_zones(emulated, {ZONE_OFF: "new", DIMMER_ON: DONE})

    await _call_light(hass, SERVICE_TURN_OFF, porch)
    await emulator.release_replies(held)

    assert [p for z, p in _set_zone_requests(emulated, number) if z == ZONE_OFF] == [
        {"Power": False}
    ]
    assert not emulator.rf(ZONE_OFF, power=True, connection=number)
    assert not emulator.zones[ZONE_OFF].lamp_on
    await emulated.wait_states({ZONE_OFF: STATE_OFF})


@pytest.mark.parametrize("zid", [SWITCH_ON, DIMMER_ON], ids=["switch", "dimmer"])
async def test_drop_between_the_steps_of_an_on_then_off_leaves_the_lamp_on(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, zid: int
) -> None:
    """The connection drops after step 1 reached the hub, before step 2.

    No restart: the lamp was switched off at the wall during the outage, so
    HA still shows it on and holds it. Step 1 turns it on and the off
    fails at once. Nothing is sent on its own afterwards: the hub reports
    the zone on, HA shows it on, and a second off turns it off.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    lamp = emulator.zones[zid]
    await _first_session(emulated)
    connection = await _outage(emulated, {zid: {"power": False, "power_level": 100}})
    await _wait_zones(emulated, {zid: HELD})
    assert not lamp.lamp_on and emulated.state(zid) == STATE_ON
    emulator.rf_broadcast_delay = 0.1  # the RF task is busy: reply first
    authentications = emulated.event_count("authenticated")
    call = asyncio.create_task(
        _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))
    )
    await emulator.wait_request("SetZoneProperties", connection=connection, zid=zid)
    await emulator.drop()
    with pytest.raises(HomeAssistantError) as error:
        await call
    assert error.value.translation_key == "not_connected"
    await emulator.wait_for(lambda: lamp.lamp_on, what="lamp on")
    await emulated.wait_hub_event("authenticated", authentications + 1)
    emulator.rf_broadcast_delay = 0
    # The new connection's report shows the zone on: applied at once.
    await _wait_zones(emulated, {zid: DONE})
    assert emulated.state(zid) == STATE_ON
    assert lamp.power
    assert _set_zone_requests(emulated, connection + 1) == []

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))

    assert _set_zone_requests(emulated, connection + 1) == [(zid, {"Power": False})]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")
    await emulated.wait_states({zid: STATE_OFF})


async def test_off_before_the_zones_report_after_not_rebooted_is_plain(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The verdict says the hub did not restart before the hall reports.

    The hall was switched off at the wall during a plain outage, and its
    report is late. The hub cannot have forgotten anything, so an off from
    HA goes alone (the hub drops it as same-state) and the lamp, really
    off, does not light for a moment.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    held = _hold_switch_reports(emulated)
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await emulator.minute()
        await emulated.wait_until(
            lambda: (session := _reconciler(emulated)._session) is not None  # noqa: SLF001
            and session.verdict == reboot.NOT_REBOOTED,
            what="not_rebooted",
        )
        assert _session_zones(emulated)[SWITCH_ON] == "new"
        assert emulated.state(SWITCH_ON) == STATE_ON and not hall.lamp_on

        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
        await emulator.release_replies(held)
        await _wait_reconciled(emulated, 3)

    assert _zone_writes(emulated, connection, SWITCH_ON) == [{"Power": False}]
    assert not emulator.rf(SWITCH_ON, power=True, connection=connection)
    assert not hall.lamp_on
    await emulated.wait_states({SWITCH_ON: STATE_OFF})


async def test_off_during_a_reassert_reuses_its_confirmation(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration
) -> None:
    """Off while the zone's re-assert is in flight: no second on.

    The off goes only after the hub showed the zone on. Sent while the
    re-assert's on is still queued in the hub's RF task, the two would
    transmit neither: a queued message carries no target, and the task
    compares the zone's state with its target when it runs
    (Sources/Socket_Task.c:6424, 6427-6428; Sources/RFM100_Tasks.c:
    2083-2087, 2712-2735). The emulator handles one request at a time, so
    only the send order shows it.
    """
    emulated = emulated_rec
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.1
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, SWITCH_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING})
    assert not shown_on

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
    off_sent = [
        t
        for t, message in sent
        if message.get("Service") == "SetZoneProperties"
        and message["ZID"] == SWITCH_ON
        and message["PropertyList"] == {"Power": False}
    ]
    assert len(off_sent) == 1 and shown_on
    assert off_sent[0] > shown_on[0]
    await _wait_reconciled(emulated)
    lamp = emulator.zones[SWITCH_ON]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")

    requests = _set_zone_requests(emulated, connection)
    assert [p for z, p in requests if z == SWITCH_ON] == [
        {"Power": True},
        {"Power": False},
    ]
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    assert _reconciler(emulated).restart_info.reasserted_zones == [
        emulated.entity_id(zid) for zid in ON_ZONES
    ]


async def test_off_for_a_queued_reassert_is_on_then_off(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration
) -> None:
    """Off while the zone's re-assert waits behind another: on, then off.

    The restarted hub believes the dimmer off, so a plain off would be
    dropped as same-state. The command cancels the queued re-assert.
    """
    emulated = emulated_rec
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, DIMMER_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(DIMMER_ON))
    lamp = emulator.zones[DIMMER_ON]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")
    await _wait_reconciled(emulated)
    emulator.rf_broadcast_delay = 0
    await emulator.minute()

    requests = _set_zone_requests(emulated, connection)
    assert [p for z, p in requests if z == DIMMER_ON] == [
        {"Power": True, "PowerLevel": LEVEL},
        {"Power": False},
    ]
    off_sent = [
        t
        for t, message in sent
        if message.get("Service") == "SetZoneProperties"
        and message["ZID"] == DIMMER_ON
        and message["PropertyList"] == {"Power": False}
    ]
    assert len(shown_on) >= 1 and len(off_sent) == 1
    assert off_sent[0] > shown_on[0]
    assert not lamp.lamp_on and not lamp.power
    await emulated.wait_states({SWITCH_ON: STATE_ON, DIMMER_ON: STATE_OFF})
    assert _reconciler(emulated).restart_info.reasserted_zones == [
        emulated.entity_id(SWITCH_ON)
    ]


async def test_turn_on_during_a_hold_is_sent_and_ends_it(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A brightness change on a held dimmer goes as is; no re-assert after."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {DIMMER_ON: HELD})

    await _call_light(
        hass, SERVICE_TURN_ON, emulated.entity_id(DIMMER_ON), brightness=255
    )
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == [
        (DIMMER_ON, {"Power": True, "PowerLevel": 100}),
        (SWITCH_ON, {"Power": True}),
    ]
    assert emulator.zones[DIMMER_ON].lamp_level == 100


def _offs_sent(sent: list[tuple[float, dict]], zid: int) -> list[float]:
    """Loop times at which the Hub wrote a SetZoneProperties Power false."""
    return [
        t
        for t, message in sent
        if message.get("Service") == "SetZoneProperties"
        and message["ZID"] == zid
        and message["PropertyList"] == {"Power": False}
    ]


@pytest.mark.parametrize("order", ["on-then-off", "overlapping-on-then-off"])
async def test_off_after_an_on_during_a_hold_waits_for_the_hubs_power_true(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration, order: str
) -> None:
    """An on for a held zone, then an off: the off follows the hub's Power true.

    The restarted hub believes the hall off, and its RF task is busy: the
    reply comes first. The firmware's queued RAMP carries no target, so an
    off written before the RF task ran the on would cancel it, and the hub
    would drop every later off as same-state (Sources/RFM100_Tasks.c:
    2065-2089, 2712-2735). The on waits until the hub shows the zone on;
    an off issued meanwhile waits for the same Power true. The emulator
    reads the target at request time, so only the write order shows it.
    """
    emulated = emulated_rec
    emulator = emulated.emulator
    hall = emulated.entity_id(SWITCH_ON)
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, SWITCH_ON)
    emulator.rf_broadcast_delay = 0.1

    if order == "on-then-off":
        await _call_light(hass, SERVICE_TURN_ON, hall)
        await _call_light(hass, SERVICE_TURN_OFF, hall)
    else:
        on = asyncio.create_task(_call_light(hass, SERVICE_TURN_ON, hall))
        await emulator.wait_request(
            "SetZoneProperties", connection=connection, zid=SWITCH_ON
        )
        await _call_light(hass, SERVICE_TURN_OFF, hall)
        await on
    emulator.rf_broadcast_delay = 0
    lamp = emulator.zones[SWITCH_ON]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")

    offs = _offs_sent(sent, SWITCH_ON)
    assert shown_on and offs
    assert offs[0] > shown_on[0]
    assert _zone_writes(emulated, connection, SWITCH_ON) == [
        {"Power": True},
        {"Power": False},
    ]
    await emulated.wait_states({SWITCH_ON: STATE_OFF})


async def test_overlapping_offs_during_a_hold_wait_for_the_hubs_power_true(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration
) -> None:
    """A second off during the first one's step 1 waits for its Power true.

    HA 2026.2 runs the two calls at once (one entity's calls are not
    serialized there); a second off sent alone would be written before the
    hub ran step 1.
    """
    emulated = emulated_rec
    emulator = emulated.emulator
    hall = emulated.entity_id(SWITCH_ON)
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, SWITCH_ON)
    emulator.rf_broadcast_delay = 0.1

    first = asyncio.create_task(_call_light(hass, SERVICE_TURN_OFF, hall))
    await emulator.wait_request(
        "SetZoneProperties", connection=connection, zid=SWITCH_ON
    )
    await _call_light(hass, SERVICE_TURN_OFF, hall)
    await first
    emulator.rf_broadcast_delay = 0
    lamp = emulator.zones[SWITCH_ON]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")

    offs = _offs_sent(sent, SWITCH_ON)
    assert shown_on and len(offs) == 2
    assert min(offs) > shown_on[0]


async def test_light_added_again_during_a_hold_keeps_its_hold(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """HA removes and adds the same light again, as when its entity id changes.

    The hall is held when that happens; the verdict then re-asserts it, so
    that a later off from HA reaches the lamp.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    entity = _reconciler(emulated)._entities[SWITCH_ON]  # noqa: SLF001
    await entity.async_will_remove_from_hass()
    await entity.async_added_to_hass()
    assert _session_zones(emulated) == {
        SWITCH_ON: HELD,
        DIMMER_ON: HELD,
        ZONE_OFF: DONE,
    }

    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    assert hall.power
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
    assert not hall.lamp_on


async def test_light_removed_during_its_reassert_is_not_reported(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A light removed while its re-assert waits: neither done nor failed."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})
    entity = _reconciler(emulated)._entities[SWITCH_ON]  # noqa: SLF001
    await entity.async_will_remove_from_hass()
    emulator.rf_broadcast_delay = 0
    await _wait_reconciled(emulated, 3)

    info = _reconciler(emulated).restart_info
    assert info.reasserted_zones == [emulated.entity_id(DIMMER_ON)]
    assert info.failed_reasserts == []


async def test_wall_switch_during_a_hold_wins(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A Power broadcast ends the hold: shown off, never re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    await emulator.wall_switch(SWITCH_ON, False)
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == [DIMMER_ON]
    assert emulated.state(SWITCH_ON) == STATE_OFF
    assert _reconciler(emulated).restart_info.reasserted_zones == [
        emulated.entity_id(DIMMER_ON)
    ]


async def test_reports_during_the_reasserts_change_nothing(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Boot-default reports for zones being re-asserted: no state, no resend.

    The switch's re-assert is in flight; a report the hub sent before it
    (one a diagnostics download asked for, say) is read now: it is older
    than the re-assert and not shown. The dimmer's re-assert is queued; a
    second report of it queues no second re-assert.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})

    hub = emulated.hub
    seen: list[int] = []

    async def record(message: dict) -> None:
        seen.append(message["ZID"])

    for zid in ON_ZONES:
        hub.on(f"{hub.EVENT_REPORT_ZONE_PROPERTIES}:{zid}", record)
    # Frames as the hub would send them; its request loop is busy.
    for zid, name, device_type in (
        (SWITCH_ON, "Hall", SWITCH),
        (DIMMER_ON, "Lounge", DIMMER),
    ):
        await emulator.broadcast(
            {
                "ID": 0,
                "Service": "ReportZoneProperties",
                "ZID": zid,
                "PropertyList": {
                    "Name": name,
                    "DeviceType": device_type,
                    "PowerLevel": 100,
                    "Power": False,
                },
                "Status": "Success",
            }
        )
    await emulated.wait_until(lambda: len(seen) == 2, what="reports read")
    assert _session_zones(emulated) == {
        SWITCH_ON: REASSERTING,
        DIMMER_ON: QUEUED,
        ZONE_OFF: DONE,
    }
    emulator.rf_broadcast_delay = 0
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)


async def test_wall_switch_cancels_a_queued_reassert(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """While the switch is re-asserted, the queued dimmer is switched off."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})

    await emulator.wall_switch(DIMMER_ON, False)
    await _wait_reconciled(emulated)

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == [SWITCH_ON]
    assert emulated.states() == {
        SWITCH_ON: STATE_ON,
        DIMMER_ON: STATE_OFF,
        ZONE_OFF: STATE_OFF,
    }
    assert not emulator.zones[DIMMER_ON].lamp_on


async def test_all_on_during_a_hold_ends_the_holds(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its per-zone broadcasts carry Power: no re-assert afterwards."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    await hass.services.async_call(DOMAIN, "all_on", {}, blocking=True)
    await _wait_zones(emulated, dict.fromkeys(SHOWN, DONE))
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert len(emulator.requests("TriggerRampAllCommand", connection=connection)) == 1
    assert emulated.states() == dict.fromkeys(SHOWN, STATE_ON)
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: the hub restarted (tier R3) and forgot the zone states; "
        "re-asserted: none; failed: none"
    ]


class _Latency:
    """Network latency both ways once a connection is authenticated.

    Each request reaches the hub's handler up seconds after HA wrote it,
    and each frame of the hub reaches HA down seconds after the hub sent
    it, in order. The hub itself answers at once. on_processed(conn,
    request), if set, runs once the hub has handled a request.
    """

    def __init__(self, emulator: LC7001Emulator, up: float, down: float) -> None:
        self._emulator = emulator
        self._up = up
        self._down = down
        self._tasks: list[asyncio.Task[None]] = []
        self._queues: dict[int, asyncio.Queue[tuple[float, bytes]]] = {}
        self.on_processed: Callable[[Any, dict[str, Any]], None] | None = None
        self._write = emulator._write  # noqa: SLF001
        self._process = emulator._process  # noqa: SLF001
        emulator._write = self._delayed_write  # type: ignore[method-assign]  # noqa: SLF001
        emulator._process = self._delayed_process  # type: ignore[method-assign]  # noqa: SLF001

    async def _delayed_write(self, conn: Any, data: bytes) -> bool:
        if conn.authenticated_at is None or not conn.json_enabled:
            return await self._write(conn, data)
        loop = asyncio.get_running_loop()
        if (queue := self._queues.get(conn.number)) is None:
            queue = self._queues[conn.number] = asyncio.Queue()

            async def deliver() -> None:
                while True:
                    due, frame = await queue.get()
                    if (delay := due - loop.time()) > 0:
                        await asyncio.sleep(delay)
                    await self._write(conn, frame)

            self._tasks.append(loop.create_task(deliver()))
        queue.put_nowait((loop.time() + self._down, data))
        return True

    async def _delayed_process(self, conn: Any, request: dict[str, Any]) -> None:
        if conn.authenticated_at is not None:
            await asyncio.sleep(self._up)
        await self._process(conn, request)
        if self.on_processed is not None:
            self.on_processed(conn, request)

    async def close(self) -> None:
        self._emulator._write = self._write  # type: ignore[method-assign]  # noqa: SLF001
        self._emulator._process = self._process  # type: ignore[method-assign]  # noqa: SLF001
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _ramp_all_order(
    emulated: EmulatedIntegration, connection: int
) -> list[tuple[str, int | None]]:
    """SetZoneProperties and TriggerRampAllCommand requests, in order."""
    return [
        (frame.message["Service"], frame.message.get("ZID"))
        for frame in emulated.emulator.requests(connection=connection)
        if frame.message["Service"] in ("SetZoneProperties", "TriggerRampAllCommand")
    ]


def _lose_ramp_all_broadcast(emulator: LC7001Emulator, zid: int) -> Any:
    """The hub drops zid's per-zone frame of TriggerRampAllCommand.

    The firmware drops frames when its transmit pools run out
    (Sources/Socket_Task.c:1606, 1637-1650).
    """
    handle = emulator._handle_TriggerRampAllCommand  # noqa: SLF001

    def lossy_handle(conn: Any, request: Any, reply: Any) -> Any:
        actions = handle(conn, request, reply)
        if actions is None:
            return None
        ramp_all = actions.before
        broadcast = emulator.broadcast

        async def drop(message: Mapping[str, Any]) -> None:
            if message.get("ZID") != zid:
                await broadcast(message)

        async def lossy() -> None:
            with patch.object(emulator, "broadcast", drop):
                for action in ramp_all:
                    await action()

        actions.before = [lossy]
        return actions

    return patch.object(emulator, "_handle_TriggerRampAllCommand", lossy_handle)


async def _call_ramp_all(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(DOMAIN, service, {}, blocking=True)


async def test_all_off_during_the_reasserts_is_not_undone(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """All Off while the hall's re-assert is on its way back: all stay off.

    The hub restarted without internet (R2). HA calls All Off once the hub
    has handled the hall's re-assert, before its frames reach HA; the
    lounge's re-assert is still queued. The All Off ends it before the
    TriggerRampAllCommand is written: a re-assert sent after that would be
    handled after it and turn the lounge back on.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    latency = _Latency(emulator, 0.002, 0.002)
    calls: list[asyncio.Task[None]] = []
    number = len(emulator.connections) + 1

    def after(conn: Any, request: dict[str, Any]) -> None:
        if (
            not calls
            and conn.number == number
            and request.get("Service") == "SetZoneProperties"
            and request.get("ZID") == SWITCH_ON
        ):
            calls.append(hass.async_create_task(_call_ramp_all(hass, "all_off")))

    latency.on_processed = after
    try:
        connection = await _reconnect_after(
            emulated, lambda: emulator.reboot(internet=False)
        )
        await emulated.wait_until(lambda: bool(calls), what="All Off called")
        await calls[0]
        await _wait_reconciled(emulated)
        await emulated.wait_states(dict.fromkeys(SHOWN, STATE_OFF))
    finally:
        await latency.close()

    assert _ramp_all_order(emulated, connection) == [
        ("SetZoneProperties", SWITCH_ON),
        ("TriggerRampAllCommand", None),
    ]
    assert not any(zone.lamp_on for zone in emulator.zones.values())


async def test_all_off_during_a_hold_when_the_verdict_crosses_it(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The minute tick proving the restart (R3) crosses an All Off.

    The zones are held; HA has written the All Off when the hub sends its
    minute frames, which reach HA before the All Off's per-zone frames. The
    All Off already ended the holds, so the verdict queues nothing.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    latency = _Latency(emulator, 0.002, 0.002)
    try:
        connection = await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        call = hass.async_create_task(_call_ramp_all(hass, "all_off"))
        await emulator.wait_request("TriggerRampAllCommand", connection=connection)
        await emulator.minute()
        await call
        await _wait_reconciled(emulated)
        await emulated.wait_states(dict.fromkeys(SHOWN, STATE_OFF))
    finally:
        await latency.close()

    assert _ramp_all_order(emulated, connection) == [("TriggerRampAllCommand", None)]
    assert not any(zone.lamp_on for zone in emulator.zones.values())
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: the hub restarted (tier R3) and forgot the zone states; "
        "re-asserted: none; failed: none"
    ]


@pytest.mark.parametrize("service", ["all_off", "all_on"])
async def test_ramp_all_crossing_a_report_after_a_restart(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, service: str
) -> None:
    """The hall's report, asked for before All On / All Off, crosses it.

    The restart is known (R2) before the hall reports. Its report shows
    the hub before the command, so it is kept back: it neither queues a
    re-assert after the command nor shows the hall off for a moment.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    held = _hold_switch_reports(emulated)
    latency = _Latency(emulator, 0.002, 0.002)
    log = StateLog(hass, emulated)
    try:
        with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
            connection = await _reconnect_after(
                emulated, lambda: emulator.reboot(internet=False)
            )
            await _wait_zones(emulated, {SWITCH_ON: "new", DIMMER_ON: DONE})
            await emulated.wait_until(
                lambda: _reconciler(emulated)._worker_task is None,  # noqa: SLF001
                what="the lounge re-asserted",
            )
            log.changes.clear()
            call = hass.async_create_task(_call_ramp_all(hass, service))
            await emulator.wait_request("TriggerRampAllCommand", connection=connection)
            # The report the hub owed from before the command leaves now.
            await emulator.release_replies(held)
            await call
            await _wait_reconciled(emulated)
            expected = STATE_ON if service == "all_on" else STATE_OFF
            await emulated.wait_states(dict.fromkeys(SHOWN, expected))
    finally:
        await latency.close()

    assert _ramp_all_order(emulated, connection) == [
        ("SetZoneProperties", DIMMER_ON),
        ("TriggerRampAllCommand", None),
    ]
    lamps = {zone.lamp_on for zone in emulator.zones.values()}
    assert lamps == {service == "all_on"}
    assert log.states(SWITCH_ON) == ([] if service == "all_on" else [STATE_OFF])


async def test_all_off_during_a_hold_with_a_lost_broadcast(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The hub drops the hall's per-zone frame of an All Off during a hold.

    The All Off ended the hold when it was called, so the verdict does not
    re-assert the hall. HA keeps showing it on until its next frame.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    with _lose_ramp_all_broadcast(emulator, SWITCH_ON):
        await _call_ramp_all(hass, "all_off")
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _ramp_all_order(emulated, connection) == [("TriggerRampAllCommand", None)]
    assert not any(zone.lamp_on for zone in emulator.zones.values())
    assert emulated.states() == {
        SWITCH_ON: STATE_ON,
        DIMMER_ON: STATE_OFF,
        ZONE_OFF: STATE_OFF,
    }


async def test_all_off_with_a_lost_broadcast_then_a_drop(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """As above, and the connection drops before the verdict.

    The All Off settled every zone in that session, so the next one judges
    them against it: the restart before it re-asserts nothing.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    with _lose_ramp_all_broadcast(emulator, SWITCH_ON):
        await _call_ramp_all(hass, "all_off")
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        connection = await _outage(emulated)
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == []
    assert not any(zone.lamp_on for zone in emulator.zones.values())
    assert emulated.states() == dict.fromkeys(SHOWN, STATE_OFF)


async def test_echo_without_power_does_not_end_a_hold(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """RampRate-only and level-only broadcasts: still held, still re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    for zid, properties in (
        (SWITCH_ON, {"RampRate": 20}),
        (DIMMER_ON, {"RampRate": 20}),
        (DIMMER_ON, {"PowerLevel": 30}),
    ):
        await emulator.broadcast(
            {
                "ID": 0,
                "Service": "ZonePropertiesChanged",
                "ZID": zid,
                "PropertyList": properties,
                "Status": "Success",
            }
        )
    lounge = emulated.entity_id(DIMMER_ON)
    await emulated.wait_until(
        lambda: hass.states.get(lounge).attributes.get("brightness") == 76,
        what="level-only echo applied",
    )
    assert _session_zones(emulated) == {
        SWITCH_ON: HELD,
        DIMMER_ON: HELD,
        ZONE_OFF: DONE,
    }

    await emulator.minute()
    await _wait_reconciled(emulated)
    # The remembered level comes from frames with Power true, not from 30.
    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]


# ---- a command while the zone's report is on the way ----
#
# The hub answers one request at a time, in order (Sources/Socket_Task.c:
# 3258-3303): a report asked for before a command shows the hub before it,
# and arrives before the command's own broadcast.


def _shown(log: StateLog, zid: int) -> list[str]:
    """The states shown for zid after the drop, repeats folded."""
    shown: list[str] = []
    for state in log.states(zid):
        if state != STATE_UNAVAILABLE and (not shown or shown[-1] != state):
            shown.append(state)
    return shown


def _report_before_command(emulated: EmulatedIntegration, zid: int) -> Any:
    """Hold zid's report on the next connection until its first command.

    It is released just before that SetZoneProperties is written: the
    order of a report asked for before the command.
    """
    emulator = emulated.emulator
    number = len(emulator.connections) + 1
    rule = emulator.hold_replies(
        lambda conn, request: conn == number
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == zid
    )
    hub = emulated.hub
    send = hub.send

    async def send_releasing(message: dict) -> None:
        if (
            rule.active
            and message.get("Service") == "SetZoneProperties"
            and message.get("ZID") == zid
        ):
            await emulator.release_replies(rule)
        await send(message)

    return patch.object(hub, "send", send_releasing)


@pytest.mark.parametrize("service", [SERVICE_TURN_ON, SERVICE_TURN_OFF])
async def test_two_reports_before_a_command_after_a_retry(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, service: str
) -> None:
    """The hall's first report is late and the refresh asks again.

    Both replies come just before the command's SetZoneProperties is
    written: both show the hub before the command, so neither is shown
    for a moment.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    number = len(emulator.connections) + 1
    with _report_before_command(emulated, SWITCH_ON):
        await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
        await emulator.wait_request(
            "ReportZoneProperties", connection=number, zid=SWITCH_ON, count=2
        )
        await _call_light(hass, service, emulated.entity_id(SWITCH_ON))
    await _wait_reconciled(emulated)

    expected = [STATE_ON] if service == SERVICE_TURN_ON else [STATE_ON, STATE_OFF]
    assert _shown(log, SWITCH_ON) == expected
    assert emulator.zones[SWITCH_ON].lamp_on == (service == SERVICE_TURN_ON)


@pytest.mark.parametrize(
    "emulator_options",
    [{"broadcast_before_reply": True}, {"broadcast_before_reply": False}],
    ids=["broadcast-first", "reply-first"],
)
@pytest.mark.parametrize("case", ["switch-on", "dimmer-on", "switch-off"])
async def test_command_during_the_refresh_after_a_reboot(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, case: str
) -> None:
    """The boot-default report asked for before the command is not shown."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    emulator.reply_delay = 0.01  # the reports are still on the way
    await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
    zid = DIMMER_ON if case == "dimmer-on" else SWITCH_ON
    entity_id = emulated.entity_id(zid)
    if case == "switch-on":
        await _call_light(hass, SERVICE_TURN_ON, entity_id)
    elif case == "dimmer-on":
        await _call_light(hass, SERVICE_TURN_ON, entity_id, brightness=255)
    else:
        await _call_light(hass, SERVICE_TURN_OFF, entity_id)
    emulator.reply_delay = 0.0
    await _wait_reconciled(emulated)
    lamp = emulator.zones[zid]
    if case == "switch-off":
        await emulated.wait_states({zid: STATE_OFF})
        await asyncio.sleep(0.1)
        assert _shown(log, zid) == [STATE_ON, STATE_OFF]
        assert not lamp.lamp_on and not lamp.power
    else:
        await asyncio.sleep(0.1)
        assert _shown(log, zid) == [STATE_ON]
        assert lamp.lamp_on and lamp.power
        if case == "dimmer-on":
            assert lamp.power_level == 100


async def test_command_during_the_refresh_when_the_hub_changed_nothing(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A same-state command gets no broadcast: the report is the hub's word.

    HA shows the switch off; it was switched on at the wall during the
    outage. The hub believes it on, so it drops the turn_on without RF or
    broadcast, and only the report says the lamp is on.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await emulator.wall_switch(SWITCH_ON, False)
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    with _report_before_command(emulated, SWITCH_ON):
        connection = await _outage(emulated, {SWITCH_ON: {"power": True}})
        await _wait_zones(emulated, {SWITCH_ON: "new"})
        await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))
        await emulated.wait_states({SWITCH_ON: STATE_ON})

    assert emulator.rf(SWITCH_ON, connection=connection)[-1].transmitted is False
    assert emulator.zones[SWITCH_ON].lamp_on


async def test_level_change_during_the_refresh_ends_at_the_new_level(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Dimmed at the wall during the outage, then set to 100% from HA.

    The report (on at 50) shows the command's Power, so it is applied as
    it comes; the command's broadcast then brings the new level.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    lounge = emulated.entity_id(DIMMER_ON)
    await _first_session(emulated)
    with _report_before_command(emulated, DIMMER_ON):
        await _outage(emulated, {DIMMER_ON: {"power_level": 50}})
        await _wait_zones(emulated, {DIMMER_ON: "new"})
        await _call_light(hass, SERVICE_TURN_ON, lounge, brightness=255)
    await asyncio.sleep(0.1)

    assert emulator.zones[DIMMER_ON].lamp_level == 100
    assert hass.states.get(lounge).attributes.get("brightness") == 255


@pytest.mark.parametrize(
    ("zid", "shown", "change"),
    [
        (SWITCH_ON, STATE_ON, {"power": False}),
        (DIMMER_ON, STATE_ON, {"power": False}),
        (ZONE_OFF, STATE_OFF, {"power": True, "power_level": 60}),
    ],
    ids=["switch-off-at-the-wall", "dimmer-off-at-its-level", "porch-on-at-the-wall"],
)
async def test_off_during_the_refresh_without_a_reboot(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    zid: int,
    shown: str,
    change: dict[str, Any],
) -> None:
    """Changed at the wall during the outage, then turned off from HA.

    The report shows the change, the off's broadcast follows: HA goes
    straight to off, with no flap through the reported state.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    with _report_before_command(emulated, zid):
        await _outage(emulated, {zid: change})
        await _wait_zones(emulated, {zid: "new"})
        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))
        await emulated.wait_states({zid: STATE_OFF})
    await asyncio.sleep(0.1)

    assert _shown(log, zid) == list(dict.fromkeys([shown, STATE_OFF]))
    assert not emulator.zones[zid].lamp_on


async def test_command_during_the_refresh_whose_reply_is_lost(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The on is carried out and broadcast, but its reply never comes."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    log = StateLog(hass, emulated)
    emulator.drop_replies(
        lambda _c, request: request.get("Service") == "SetZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    with _report_before_command(emulated, SWITCH_ON):
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: "new", DIMMER_ON: HELD})
        with pytest.raises(HomeAssistantError) as error:
            await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))

    assert error.value.translation_key == "command_timeout"
    assert emulator.zones[SWITCH_ON].lamp_on
    assert emulated.state(SWITCH_ON) == STATE_ON
    assert STATE_OFF not in log.states(SWITCH_ON)


async def test_failed_command_during_the_refresh_shows_the_report(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hub rejects the on: its report (off) is all there is."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    original = emulator._handle_SetZoneProperties  # noqa: SLF001

    def rejecting(conn: Any, request: dict, reply: dict) -> Any:
        if request.get("ZID") == SWITCH_ON:
            emulator._error(reply, "rejected", 99)  # noqa: SLF001
            return None
        return original(conn, request, reply)

    monkeypatch.setattr(emulator, "_handle_SetZoneProperties", rejecting)
    log = StateLog(hass, emulated)
    with _report_before_command(emulated, SWITCH_ON):
        await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
        await _wait_zones(emulated, {SWITCH_ON: "new"})
        with pytest.raises(HomeAssistantError):
            await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))

    assert _shown(log, SWITCH_ON) == [STATE_ON, STATE_OFF]


async def test_off_during_the_refresh_that_the_hub_never_shows(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Success replies with no broadcast at all: the off shows the report."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    original = emulator._handle_SetZoneProperties  # noqa: SLF001

    def silent(conn: Any, request: dict, reply: dict) -> Any:
        if request.get("ZID") == SWITCH_ON:
            return None  # Success, no RF, no broadcast
        return original(conn, request, reply)

    monkeypatch.setattr(emulator, "_handle_SetZoneProperties", silent)
    log = StateLog(hass, emulated)
    with _report_before_command(emulated, SWITCH_ON):
        await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
        await _wait_zones(emulated, {SWITCH_ON: "new"})
        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))

    assert _shown(log, SWITCH_ON) == [STATE_ON, STATE_OFF]


# ---- sessions ----


async def test_drop_during_a_hold_keeps_the_baseline(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The next session is compared with the last trusted one."""
    emulated = emulated_setup
    emulator = emulated.emulator
    baseline = await _first_session(emulated)
    first_sync = baseline.first_system_time
    log = StateLog(hass, emulated)
    dropped = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})

    connection = await _reconnect_after(emulated, emulator.drop)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    assert _reconciler(emulated)._baseline is baseline  # noqa: SLF001
    assert baseline.first_system_time == first_sync
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, dropped) == []
    assert [z for z, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid)
    new = _reconciler(emulated)._baseline  # noqa: SLF001
    assert new is not baseline
    assert new.first_system_time == emulator.first_system_time != first_sync


async def test_drop_during_a_reassert_keeps_the_baseline(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A "rebooted" session is not trusted until its re-asserts finish.

    It drops with the switch's re-assert in flight and the dimmer's queued:
    the next session is still compared with the last trusted one, decides
    "rebooted" again and re-asserts the dimmer, which is never shown off.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    baseline = await _first_session(emulated)
    log = StateLog(hass, emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
        await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})
        # Verdict "rebooted", re-asserts unfinished: not reconciled yet.
        assert _reconciler(emulated)._baseline is baseline  # noqa: SLF001
        emulator.rf_broadcast_delay = 0
        connection = await _reconnect_after(emulated, emulator.drop)
        await _wait_reconciled(emulated)

    info = _reconciler(emulated).restart_info
    assert info.verdict == reboot.REBOOTED
    assert _reconciler(emulated)._baseline is not baseline  # noqa: SLF001
    assert DIMMER_ON in [z for z, _p in _set_zone_requests(emulated, connection)]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)
    assert emulator.zones[DIMMER_ON].power


# ---- a zone that never reports in a session that finds a restart ----


def _drop_reports(emulated: EmulatedIntegration, zid: int) -> ReplyRule:
    """Never answer zid's report requests on the next connection."""
    emulator = emulated.emulator
    number = len(emulator.connections) + 1
    return emulator.drop_replies(
        lambda conn, request: conn == number
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == zid
    )


def _in_doubt(emulated: EmulatedIntegration) -> set[int]:
    return set(_reconciler(emulated)._in_doubt)  # noqa: SLF001


def _zone_writes(
    emulated: EmulatedIntegration, connection: int, zid: int
) -> list[dict[str, Any]]:
    return [p for z, p in _set_zone_requests(emulated, connection) if z == zid]


@pytest.mark.parametrize("internet", [False, True])
async def test_off_for_a_zone_unreported_after_a_restart_is_on_then_off(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    internet: bool,
) -> None:
    """The hall never answers the refresh of the session that finds a restart.

    Its report would be the boot default, so the hub may believe it off:
    nothing is sent for it on its own, and an off after the session is
    reconciled is still sent as on-then-off, so that it reaches the lamp.
    Without internet the verdict (R2) comes before the refresh gives up;
    with internet (R3) after.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    rule = _drop_reports(emulated, SWITCH_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=internet)
    )
    if internet:
        await emulated.wait_until(
            lambda: any(
                "no report from the hub" in message
                for message in _records(caplog, RECONCILE_LOGGER)
            ),
            what="the refresh gave up",
        )
        await emulator.minute()
    await _wait_reconciled(emulated, 3)
    rule.active = False
    assert _set_zone_requests(emulated, connection) == [
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL})
    ]
    assert emulated.state(SWITCH_ON) == STATE_ON
    assert hall.lamp_on and not hall.power
    assert _in_doubt(emulated) == {SWITCH_ON}
    hall_id = emulated.entity_id(SWITCH_ON)
    assert _restart_warnings(caplog)[-1].endswith(
        f"re-asserted: {emulated.entity_id(DIMMER_ON)}; failed: none; "
        f"not reported: {hall_id}"
    )

    await _call_light(hass, SERVICE_TURN_OFF, hall_id)

    assert _zone_writes(emulated, connection, SWITCH_ON) == [
        {"Power": True},
        {"Power": False},
    ]
    assert not hall.lamp_on
    assert emulated.state(SWITCH_ON) == STATE_OFF
    assert _in_doubt(emulated) == set()


async def test_late_boot_default_report_keeps_the_doubt(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The hall's report comes after the session was reconciled.

    It is the boot default: it is shown (the session is trusted), but it
    says nothing new, so an off from HA is still on-then-off and turns the
    lamp off.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    held = _hold_switch_reports(emulated)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_reconciled(emulated, 3)
    assert _in_doubt(emulated) == {SWITCH_ON}
    await emulator.release_replies(held)
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    assert hall.lamp_on
    assert _in_doubt(emulated) == {SWITCH_ON}

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))

    assert _zone_writes(emulated, connection, SWITCH_ON) == [
        {"Power": True},
        {"Power": False},
    ]
    assert not hall.lamp_on


async def test_a_hub_frame_ends_the_doubt(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A wall switch shows the hall: a later off from HA goes alone."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    rule = _drop_reports(emulated, SWITCH_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_reconciled(emulated, 3)
    rule.active = False
    assert _in_doubt(emulated) == {SWITCH_ON}
    await emulator.wall_switch(SWITCH_ON, True)
    await emulated.wait_until(lambda: not _in_doubt(emulated), what="doubt ended")

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))

    assert _zone_writes(emulated, connection, SWITCH_ON) == [{"Power": False}]
    assert not emulator.zones[SWITCH_ON].lamp_on


@pytest.mark.parametrize("case", ["shown-off", "no-restart"])
async def test_no_doubt_for_an_unreported_zone_without_a_proved_restart(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, case: str
) -> None:
    """No doubt for a zone HA shows off, or when the hub did not restart.

    The porch never reports after a restart (HA shows it off), or the hall
    never reports after a plain outage (not_rebooted): an off from HA goes
    alone, as before.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    zid = ZONE_OFF if case == "shown-off" else SWITCH_ON
    await _first_session(emulated)
    rule = _drop_reports(emulated, zid)
    if case == "shown-off":
        connection = await _reconnect_after(
            emulated, lambda: emulator.reboot(internet=False)
        )
    else:
        connection = await _outage(emulated)
        await emulator.minute()
    await _wait_reconciled(emulated, 3)
    rule.active = False
    assert _in_doubt(emulated) == set()

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))

    assert _zone_writes(emulated, connection, zid) == [{"Power": False}]
    assert not emulator.zones[zid].lamp_on


async def test_on_then_off_for_a_zone_in_doubt_waits_for_the_hubs_power_true(
    hass: HomeAssistant, emulated_rec: EmulatedIntegration
) -> None:
    """An on, then an off, for a zone in doubt after the session is reconciled.

    The hub believes the hall off since the boot. The on waits until the
    hub shows the zone on, and the off goes after that, alone: the on's
    Power true ended the doubt.
    """
    emulated = emulated_rec
    emulator = emulated.emulator
    hall = emulated.entity_id(SWITCH_ON)
    await _first_session(emulated)
    rule = _drop_reports(emulated, SWITCH_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    await _wait_reconciled(emulated, 3)
    rule.active = False
    assert _in_doubt(emulated) == {SWITCH_ON}
    sent = _record_sends(emulated)
    shown_on = _record_power_on(emulated, SWITCH_ON)
    emulator.rf_broadcast_delay = 0.1

    await _call_light(hass, SERVICE_TURN_ON, hall)
    await _call_light(hass, SERVICE_TURN_OFF, hall)
    emulator.rf_broadcast_delay = 0
    lamp = emulator.zones[SWITCH_ON]
    await emulator.wait_for(lambda: not lamp.lamp_on, what="lamp off")

    offs = _offs_sent(sent, SWITCH_ON)
    assert shown_on and offs
    assert offs[0] > shown_on[0]
    assert _zone_writes(emulated, connection, SWITCH_ON) == [
        {"Power": True},
        {"Power": False},
    ]
    assert _in_doubt(emulated) == set()


async def test_unreported_zone_judged_rebooted_is_in_doubt(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The hall was settled in a session that dropped; its judge proves R2.

    A plain outage: the hall reports on (settled), and the session drops
    before its verdict. The hub then restarts without internet, and the
    hall never answers: its judge (the dropped session's synced clock)
    proves the restart, so the hall is in doubt.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    keep = _keep_open(emulated)
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        await _outage(emulated)
        await _wait_zones(emulated, {SWITCH_ON: DONE})
    keep.active = False
    rule = _drop_reports(emulated, SWITCH_ON)
    connection = await _reconnect_after(
        emulated, lambda: emulator.reboot(internet=False)
    )
    session = _reconciler(emulated)._session  # noqa: SLF001
    assert session is not None
    judge = session.judges[SWITCH_ON]
    await _wait_reconciled(emulated, 3)
    rule.active = False
    assert judge.verdict == reboot.REBOOTED
    assert _in_doubt(emulated) == {SWITCH_ON}

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))

    assert _zone_writes(emulated, connection, SWITCH_ON) == [
        {"Power": True},
        {"Power": False},
    ]
    assert not hall.lamp_on


# ---- zones settled in a session that dropped ----
#
# A zone that an unreconciled session settled (report applied, Power
# broadcast, HA command that wrote a message, re-assert confirmed) is
# judged in the next session
# against that session, not against the baseline: a restart before it says
# nothing about what the hub knows of the zone since.

# A cap the scaled asyncio turns into 0.9 s: long enough for a minute tick
# sent right after the reconnection to decide first.
MEDIUM_CAP = 30.0


def _restart_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        message
        for message in _records(caplog, RECONCILE_LOGGER)
        if ": the hub restarted (tier " in message
    ]


def _keep_open(emulated: EmulatedIntegration) -> ReplyRule:
    """Never answer the porch's reports: the session waits for its refresh."""
    return emulated.emulator.drop_replies(
        lambda _conn, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == ZONE_OFF
    )


@pytest.mark.parametrize("how", ["wall", "command", "report"])
async def test_zone_settled_before_a_drop_takes_the_hubs_report(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    """Settled after the restart, then off at the wall: not turned back on.

    The hub restarts once. The next session sees the porch on (switched at
    the wall, from HA, or reported on), and drops before its verdict. The
    porch is then turned off at the wall, which looks like the boot
    default. The session after that proves the restart against the
    baseline, but the porch was settled after it: only the hall and the
    lounge, still held, are re-asserted. No proof about the porch comes, so
    its report wins at the cap.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulator.zones[ZONE_OFF]
    await _first_session(emulated)

    async def reboot() -> None:
        if how == "report":
            # Turned on at the wall after the restart, before HA is back.
            emulator.hold_greeting = True
            await emulator.reboot()
            emulator.set_zone(ZONE_OFF, power=True, power_level=100)
            emulator.release_greeting()
        else:
            await emulator.reboot()

    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _reconnect_after(emulated, reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD, ZONE_OFF: DONE})
        if how == "wall":
            await emulator.wall_switch(ZONE_OFF, True, 100)
        elif how == "command":
            await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(ZONE_OFF))
        await emulated.wait_states({ZONE_OFF: STATE_ON})
        assert porch.lamp_on

        connection = await _outage(emulated, {ZONE_OFF: {"power": False}})
        await _wait_zones(emulated, {ZONE_OFF: HELD})
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    assert not porch.lamp_on
    assert emulated.states() == {
        SWITCH_ON: STATE_ON,
        DIMMER_ON: STATE_ON,
        ZONE_OFF: STATE_OFF,
    }
    porch_id = emulated.entity_id(ZONE_OFF)
    assert (
        "127.0.0.1: cannot tell whether the hub restarted since the connection "
        f"that last showed these zones (no proof within {MEDIUM_CAP} s); its "
        f"report wins, nothing is re-asserted; shown as reported: {porch_id}"
    ) in _records(caplog, RECONCILE_LOGGER)


def _lose_set_zone(emulated: EmulatedIntegration, zid: int) -> Any:
    """The hub never receives a SetZoneProperties for zid (a stalled network)."""
    emulator = emulated.emulator
    process = emulator._process  # noqa: SLF001

    async def lose(conn: Any, request: dict[str, Any]) -> None:
        if request.get("Service") == "SetZoneProperties" and request.get("ZID") == zid:
            return
        await process(conn, request)

    return patch.object(emulator, "_process", lose)


async def test_off_that_wrote_nothing_leaves_the_zone_to_the_baseline(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """An off waiting for the re-assert's confirmation has sent nothing.

    The hall's re-assert never reaches the hub, and the connection drops
    while an off from HA waits for its confirmation. The off fails having
    written nothing, so the hall was not settled in that session: the next
    one judges it against the baseline, finds the same restart and
    re-asserts it, instead of showing it off at the cap while it is lit.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    reconciler = _reconciler(emulated)
    await _first_session(emulated)
    plans: list[Any] = []
    command = reconciler.command

    def recording(zid: int, *, off: bool) -> Any:
        plans.append(plan := command(zid, off=off))
        return plan

    lose = _lose_set_zone(emulated, SWITCH_ON)
    lose.start()

    async def drop() -> None:
        await emulator.drop()
        lose.stop()

    with (
        patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP),
        patch.object(reconciler, "command", recording),
    ):
        first = await _reconnect_after(
            emulated, lambda: emulator.reboot(internet=False)
        )
        await _wait_zones(emulated, {SWITCH_ON: REASSERTING})
        call = asyncio.create_task(
            _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
        )
        await emulated.wait_until(lambda: bool(plans), what="the off planned")
        assert plans[0].confirmation is not None  # waits for the re-assert's
        connection = await _reconnect_after(emulated, drop)
        with pytest.raises(HomeAssistantError) as error:
            await call
        await _wait_reconciled(emulated, 3)

    assert error.value.translation_key == "not_connected"
    assert _set_zone_requests(emulated, first) == [(SWITCH_ON, {"Power": True})]
    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    assert hall.lamp_on and hall.power
    assert emulated.states() == SHOWN


def _is_hall_off(message: dict[str, Any]) -> bool:
    return (
        message.get("Service") == "SetZoneProperties"
        and message.get("ZID") == SWITCH_ON
        and message.get("PropertyList") == {"Power": False}
    )


@pytest.mark.parametrize("command", ["lost", "reached"])
async def test_on_cut_off_by_a_drop_keeps_a_later_wall_off(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, command: str
) -> None:
    """An on for the held hall fails, the session drops, then a wall off.

    The on never reaches the hub, or reaches it with its reply and its
    broadcast lost: HA cannot tell which. Its zone was settled when it was
    written, so the next session judges it against the dropped one and
    keeps the off made at the wall during the outage. Settling only on the
    reply would re-assert it, and turn the lamp back on.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _reconnect_after(emulated, emulator.reboot)  # R3 pending
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        if command == "lost":
            with (
                _lose_set_zone(emulated, SWITCH_ON),
                pytest.raises(HomeAssistantError),
            ):
                await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))
        else:
            rule = emulator.drop_replies(
                lambda _conn, request: request.get("Service") == "SetZoneProperties"
                and request.get("ZID") == SWITCH_ON
            )
            with (
                _broadcast_for(emulator, SWITCH_ON, None),
                pytest.raises(HomeAssistantError),
            ):
                await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))
            rule.active = False
        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _zone_writes(emulated, connection, SWITCH_ON) == []
    assert not hall.lamp_on
    assert emulated.state(SWITCH_ON) == STATE_OFF


@pytest.mark.parametrize("how", ["send_raises", "send_returns_after_drop"])
async def test_off_cut_off_after_its_write_settles_the_zone(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration, how: str
) -> None:
    """An off that reached the hub, then a drop: not turned back on.

    During a hold, an off for the hall goes as on-then-off; the hub never
    shows step 1, so the off goes after REASSERT_CONFIRM and turns the lamp
    off. Then the send fails after the write, or returns only after the
    drop. The zone was settled before its first message was written, so
    the next session judges it against the dropped one (no proof: the
    report wins at the cap) and sends nothing for it.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    hub = emulated.hub
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _reconnect_after(emulated, emulator.reboot)  # R3 pending
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        send = hub.send
        number = len(emulator.connections)
        disconnects = emulated.event_count("disconnected")

        async def cut_off(message: dict[str, Any]) -> None:
            await send(message)
            if not _is_hall_off(message):
                return
            await emulator.wait_for(lambda: not hall.lamp_on, what="hall off")
            if how == "send_raises":
                raise ConnectionResetError("drain failed after the write")
            await emulator.drop()
            await emulated.wait_hub_event("disconnected", disconnects + 1)

        error: str | None = None
        with (
            _broadcast_for(emulator, SWITCH_ON, None),
            patch.object(hub, "send", cut_off),
        ):
            try:
                await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
            except HomeAssistantError as err:
                error = err.translation_key
        if how == "send_raises":
            assert error == "not_connected"
            connection = await _reconnect_after(emulated, emulator.drop)
        else:
            connection = number + 1
            await emulator.wait_authenticated(connection)
            await emulated.wait_hub_event("authenticated", 3)
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == [
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL})
    ]
    assert not hall.lamp_on
    assert emulated.state(SWITCH_ON) == STATE_OFF


@pytest.mark.parametrize("tier", ["R3", "R1", "R2"])
async def test_zone_reasserted_before_a_drop_is_not_reasserted_again(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    tier: str,
) -> None:
    """One restart, re-asserted and confirmed, then a drop: no second on.

    The session re-asserts the hall and the lounge and drops while it still
    waits for the porch's report. The hall is turned off at the wall. The
    next session finds the same restart against the baseline, but the hall
    was settled after it, so its off wins: at once with R3 (same
    firstSystemTime), at the cap otherwise. The restart is logged and
    reported once, with both re-asserts.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    rule = _keep_open(emulated)
    reboot_options: dict[str, Any] = {
        "R3": {},
        "R1": {"announce": "watchdog"},
        "R2": {"internet": False},
    }[tier]
    with (
        patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY),
        patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP),
    ):
        dropped = await _reconnect_after(
            emulated, lambda: emulator.reboot(**reboot_options)
        )
        if tier == "R3":
            await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
            await emulator.minute()
        await _wait_zones(emulated, {SWITCH_ON: DONE, DIMMER_ON: DONE})
        assert hall.power and hall.lamp_on
        assert [z for z, _p in _set_zone_requests(emulated, dropped)] == list(
            ON_ZONES
        )
        rule.active = False

        connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
        if tier == "R3":
            await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == []
    assert not hall.lamp_on
    assert emulated.state(SWITCH_ON) == STATE_OFF
    assert emulated.state(DIMMER_ON) == STATE_ON
    ids = [emulated.entity_id(zid) for zid in ON_ZONES]
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        f"127.0.0.1: reconnection verdict: rebooted (tier {tier})"
    ]
    assert _restart_warnings(caplog) == [
        f"127.0.0.1: the hub restarted (tier {tier}) and forgot the zone "
        f"states; re-asserted: {', '.join(ids)}; failed: none"
    ]
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, tier)
    assert info.reasserted_zones == ids


async def test_zone_settled_before_a_drop_without_restart_waits_no_cap(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two drops, no restart: "not_rebooted" holds for the settled zones too.

    The session that dropped settled the hall (reported on) but proved
    nothing; the baseline's "not_rebooted" (R3) also covers every session
    since, so the hall's off at the wall is shown at the minute tick.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await _outage(emulated)
    await _wait_zones(emulated, {SWITCH_ON: DONE, DIMMER_ON: DONE})
    connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
    await _wait_zones(emulated, {SWITCH_ON: HELD})

    await emulator.minute()
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert _records(caplog, RECONCILE_LOGGER) == []
    assert _reconciler(emulated).restart_info.verdict == reboot.NOT_REBOOTED


@pytest.mark.parametrize("proof", ["announced", "first-sync"])
async def test_second_restart_after_a_settled_zone_is_reasserted(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    proof: str,
) -> None:
    """The session that settled the porch proves a later restart: re-asserted.

    After the first restart the porch is switched on at the wall; the hub
    then restarts again. The dropped session's own data proves that second
    restart: its restart announcement (R1), or its firstSystemTime against
    the next one (R3, after a minute tick in both sessions).
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulator.zones[ZONE_OFF]
    await _first_session(emulated)
    rule = _keep_open(emulated)
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        if proof == "first-sync":
            await emulator.minute()
            await _wait_zones(emulated, {SWITCH_ON: DONE, DIMMER_ON: DONE})
        await emulator.wall_switch(ZONE_OFF, True, 100)
        await emulated.wait_states({ZONE_OFF: STATE_ON})
        rule.active = False
        announce = "watchdog" if proof == "announced" else None
        connection = await _reconnect_after(
            emulated, lambda: emulator.reboot(announce=announce)
        )
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    requests = _set_zone_requests(emulated, connection)
    assert (ZONE_OFF, {"Power": True, "PowerLevel": 100}) in requests
    assert porch.power and porch.lamp_on
    assert emulated.states() == dict.fromkeys(SHOWN, STATE_ON)
    ids = [emulated.entity_id(zid) for zid in SHOWN]
    warnings = _restart_warnings(caplog)
    assert len(warnings) == 1, warnings
    assert warnings[0].endswith(f"re-asserted: {', '.join(ids)}; failed: none")
    # The sensor shows the newest boot.
    info = _reconciler(emulated).restart_info
    assert info.boot_estimate == datetime.fromtimestamp(
        emulator.first_system_time, tz=UTC
    )


async def test_second_restart_the_dropped_session_cannot_prove(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The accepted limit: no proof of a second restart, the hub's report wins.

    The porch was switched on at the wall in a session that dropped before
    any minute tick, and the hub restarted again meanwhile. That session's
    data cannot prove the second restart, so at the cap the porch is shown
    off as reported while its lamp is still on, and nothing is sent for it.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulator.zones[ZONE_OFF]
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        await emulator.wall_switch(ZONE_OFF, True, 100)
        await emulated.wait_states({ZONE_OFF: STATE_ON})
        connection = await _reconnect_after(emulated, emulator.reboot)
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert [z for z, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    assert porch.lamp_on and not porch.power
    assert emulated.state(ZONE_OFF) == STATE_OFF
    assert any(
        "since the connection that last showed these zones" in message
        for message in _records(caplog, RECONCILE_LOGGER)
    )


async def test_restart_right_after_a_plain_reconnection_is_not_seen(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The accepted limit after a plain reconnection, before its verdict.

    The connection drops and comes back; every zone reports as before and
    is settled. It drops again before any minute tick, and the hub restarts
    meanwhile. Its data cannot prove that restart, so at the cap the lamps
    are shown off as reported while still on, and nothing is sent.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _outage(emulated)
        await _wait_zones(emulated, dict.fromkeys(SHOWN, DONE))
        connection = await _reconnect_after(emulated, emulator.reboot)
        await emulator.minute()
        await _wait_reconciled(emulated, 3)

    assert _set_zone_requests(emulated, connection) == []
    assert all(emulator.zones[zid].lamp_on for zid in ON_ZONES)
    assert emulated.states() == dict.fromkeys(SHOWN, STATE_OFF)
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: cannot tell whether the hub restarted since the connection "
        f"that last showed these zones (no proof within {MEDIUM_CAP} s); its "
        f"report wins, nothing is re-asserted; shown as reported: {ids}",
        "127.0.0.1: the hub restarted (tier R3) and forgot the zone states; "
        "re-asserted: none; failed: none",
    ]
    # Against the baseline the restart is proved: logged, nothing to send.
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_FIRST_SYNC)


async def test_restart_announced_later_covers_zones_settled_before(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """An announcement in a later session that drops proves a restart for all.

    The porch, settled in a session that dropped, is held in the next one
    (the hub restarted unseen meanwhile, and it reports the boot default
    while lit). That session sees a restart announcement and drops too: the
    reset after it comes after the session that settled the porch, so the
    porch is re-asserted.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulator.zones[ZONE_OFF]
    await _first_session(emulated)
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        await emulator.wall_switch(ZONE_OFF, True, 100)
        await emulated.wait_states({ZONE_OFF: STATE_ON})
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {ZONE_OFF: HELD})
        connection = await _reconnect_after(
            emulated, lambda: emulator.reboot(announce="watchdog")
        )
        await _wait_reconciled(emulated)

    requests = _set_zone_requests(emulated, connection)
    assert [z for z, _p in requests] == [*ON_ZONES, ZONE_OFF]
    assert porch.power and porch.lamp_on
    assert emulated.states() == dict.fromkeys(SHOWN, STATE_ON)
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_ANNOUNCED)


async def test_zone_is_judged_against_the_session_that_last_settled_it(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two sessions drop in a row; the zone held in the second keeps the first.

    The porch is settled (switched on at the wall) in a session with a
    minute tick, after its restart was proved and re-asserted; it is then
    turned off at the wall. The next session holds it and drops before any
    minute tick. The session after that judges the porch against the one
    that settled it: same firstSystemTime, so its off wins at the minute
    tick, without waiting for the cap.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    porch = emulator.zones[ZONE_OFF]
    await _first_session(emulated)
    rule = _keep_open(emulated)
    with patch.object(reconcile_module, "REFRESH_RETRY", LONG_RETRY):
        await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
        await emulator.minute()
        await _wait_zones(emulated, {SWITCH_ON: DONE, DIMMER_ON: DONE})
        await emulator.wall_switch(ZONE_OFF, True, 100)
        await emulated.wait_states({ZONE_OFF: STATE_ON})
        rule.active = False

        second = await _outage(emulated, {ZONE_OFF: {"power": False}})
        await _wait_zones(emulated, {ZONE_OFF: HELD})
        third = await _reconnect_after(emulated, emulator.drop)
        await _wait_zones(emulated, {ZONE_OFF: HELD})
        await emulator.minute()
        await emulated.wait_states({ZONE_OFF: STATE_OFF})
        await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, second) == []
    assert _set_zone_requests(emulated, third) == []
    assert not porch.lamp_on
    assert emulated.states() == {
        SWITCH_ON: STATE_ON,
        DIMMER_ON: STATE_ON,
        ZONE_OFF: STATE_OFF,
    }
    ids = [emulated.entity_id(zid) for zid in ON_ZONES]
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        "127.0.0.1: reconnection verdict: rebooted (tier R3)"
    ]
    assert _restart_warnings(caplog) == [
        "127.0.0.1: the hub restarted (tier R3) and forgot the zone states; "
        f"re-asserted: {', '.join(ids)}; failed: none"
    ]


async def test_reconciled_session_is_the_new_baseline(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The restart's session reconciles: the next drop is judged against it."""
    emulated = emulated_setup
    emulator = emulated.emulator
    hall = emulator.zones[SWITCH_ON]
    await _first_session(emulated)
    await _reconnect_after(emulated, emulator.reboot)
    await emulator.minute()
    await _wait_reconciled(emulated)
    assert not _reconciler(emulated)._settled  # noqa: SLF001

    connection = await _outage(emulated, {SWITCH_ON: {"power": False}})
    await emulator.minute()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated, connection) == []
    assert not hall.lamp_on and emulated.state(SWITCH_ON) == STATE_OFF
    assert _reconciler(emulated).restart_info.verdict == reboot.NOT_REBOOTED


async def test_disconnect_cancels_the_verdict_cap(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """An undecided session's cap ends with the connection."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    reconciler = _reconciler(emulated)
    await _reconnect_after(emulated, emulator.reboot)  # with internet: undecided
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    cap = reconciler._cap_task  # noqa: SLF001
    assert cap is not None and not cap.done()

    disconnects = emulated.event_count("disconnected")
    async with emulator.offline():
        # Before any unload, which would cancel the entry's tasks anyway.
        await emulated.wait_hub_event("disconnected", disconnects + 1)
        await asyncio.sleep(0)
        assert cap.cancelled()
        assert reconciler._cap_task is None  # noqa: SLF001


async def test_disconnect_cancels_the_reassert_worker(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A re-assert in flight ends with the connection; the next session's own."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    reconciler = _reconciler(emulated)
    emulator.rf_broadcast_delay = 0.1  # keeps the first re-assert in flight
    await _reconnect_after(emulated, lambda: emulator.reboot(internet=False))
    await _wait_zones(emulated, {SWITCH_ON: REASSERTING, DIMMER_ON: QUEUED})
    worker = reconciler._worker_task  # noqa: SLF001
    assert worker is not None and not worker.done()

    disconnects = emulated.event_count("disconnected")

    async def outage() -> None:
        async with emulator.offline():
            await emulated.wait_hub_event("disconnected", disconnects + 1)
            await asyncio.sleep(0)
            assert worker.cancelled()
            assert reconciler._worker_task is None  # noqa: SLF001
            emulator.rf_broadcast_delay = 0

    number = await _reconnect_after(emulated, outage)
    await _wait_reconciled(emulated)

    # The switch's re-assert may have reached the hub before the drop.
    zids = [z for z, _p in _set_zone_requests(emulated, number)]
    assert zids.count(DIMMER_ON) == 1 and set(zids) <= set(ON_ZONES), zids
    assert emulator.zones[DIMMER_ON].power
    assert not any("re-assert failed" in m for m in _records(caplog, RECONCILE_LOGGER))


async def test_unload_during_a_hold_schedules_nothing(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """hub.cancel() at unload ends the session's tasks and starts none."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    reconciler = _reconciler(emulated)
    await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    cap = reconciler._cap_task  # noqa: SLF001
    assert cap is not None and not cap.done()

    entry = emulated.entry
    created = entry.async_create_background_task
    with patch.object(
        entry, "async_create_background_task", wraps=created
    ) as create:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    create.assert_not_called()
    await asyncio.sleep(0)
    assert cap.cancelled()
    assert reconciler._session is None  # noqa: SLF001
    assert all(emulated.state(zid) == STATE_UNAVAILABLE for zid in SHOWN)


async def test_ha_stop_during_a_hold_schedules_nothing(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """HA stops during a hold; the hub connection outlives the tasks.

    HA cancels the entry's background tasks and then fires
    EVENT_HOMEASSISTANT_STOP; the hub loop is a plain task and keeps
    reading frames. A minute tick that proves the restart then re-asserts
    nothing and starts no task.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    reconciler = _reconciler(emulated)
    await _first_session(emulated)
    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_zones(emulated, {SWITCH_ON: HELD, DIMMER_ON: HELD})
    tasks = [
        task
        for task in (reconciler._refresh_task, reconciler._cap_task)  # noqa: SLF001
        if task is not None
    ]
    for task in tasks:
        task.cancel("Home Assistant is stopping")
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await asyncio.gather(*tasks, return_exceptions=True)
    assert emulated.hub.connected

    await emulator.minute()
    await asyncio.sleep(0.1)

    assert reconciler._session is None  # noqa: SLF001
    assert reconciler._worker_task is None  # noqa: SLF001
    assert _set_zone_requests(emulated, connection) == []


@pytest.mark.parametrize(
    ("emulator_options", "tier"),
    [
        ({"internet": True}, reboot.TIER_FIRST_SYNC),
        ({"internet": False}, reboot.TIER_COUNTERS),
    ],
    ids=["synced-late-R3", "no-internet-late-R4"],
)
async def test_late_proof_names_the_lamps_settled_in_the_dropped_session(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    emulator_options: dict,
    tier: str,
) -> None:
    """Baseline and a judge both undecided at the cap, then a late proof.

    One WARNING at the cap names the lamps shown as reported, and the late
    one names them as maybe still on (v1.2.0, HA up throughout).
    synced-late-R3: the first diagnostics after the restart come after the
    cap. no-internet-late-R4: the hub never syncs, so R2 cannot decide and
    the first minute tick, which the firmware sends only after its sync
    attempts (Sources/Event_Task.c:2608-2632, 572-587), proves the restart
    late by the counters.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    reconciler = _reconciler(emulated)
    if emulator_options["internet"]:
        await _first_session(emulated)
    else:
        # A hub that has run for a while: its jansson counters are high, so
        # the first BroadcastMemory after a restart shows them lower (R4).
        emulator._allocate(1_000_000)  # noqa: SLF001
        await emulator.minute()
        await emulated.wait_until(
            lambda: reconciler._baseline is not None  # noqa: SLF001
            and reconciler._baseline.malloc_count is not None,  # noqa: SLF001
            what="baseline with counters",
        )
        assert reconciler._baseline.first_system_time == 0  # noqa: SLF001
    with patch.object(reconcile_module, "VERDICT_CAP", MEDIUM_CAP):
        # A plain outage: the next session settles every zone, then drops
        # before any minute tick.
        await _outage(emulated)
        await _wait_zones(emulated, dict.fromkeys(SHOWN, DONE))
        # The hub restarts meanwhile.
        connection = await _reconnect_after(emulated, emulator.reboot)
        await _wait_zones(emulated, dict.fromkeys(ON_ZONES, HELD))
        session = reconciler._session  # noqa: SLF001
        assert session is not None
        assert session.verdict is None
        for zid in ON_ZONES:
            judge = session.judges.get(zid)
            assert judge is not None, zid
            assert judge.verdict is None, zid

        await emulated.wait_until(
            lambda: reconciler.restart_info.verdict == reboot.UNKNOWN,
            3,
            "unknown at the cap",
        )
        await _wait_reconciled(emulated, 3)
        await emulated.wait_states(dict.fromkeys(SHOWN, STATE_OFF))
        await emulator.minute()
        await emulated.wait_until(
            lambda: reconciler.restart_info.verdict == reboot.REBOOTED,
            3,
            "late verdict",
        )

    assert _set_zone_requests(emulated, connection) == []
    assert all(emulator.zones[zid].lamp_on for zid in ON_ZONES)
    info = reconciler.restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, tier)
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: cannot tell whether the hub restarted (no proof within "
        f"{MEDIUM_CAP} s); its report wins, nothing is re-asserted; shown as "
        f"reported: {ids}",
        f"127.0.0.1: the hub had restarted (tier {tier}, proof after the "
        f"{MEDIUM_CAP} s limit); nothing was re-asserted. Shown off at the "
        f"limit and maybe still on: {ids}",
    ]
