"""What the integration shows of the hub's restarts, on the real hub.py.

The WARNING logs of the hub's restart announcements, the "Last restart"
sensor and the restart info in the diagnostics, against LC7001Emulator.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.legrand_rflc import reboot
from custom_components.legrand_rflc import reconcile as reconcile_module
from custom_components.legrand_rflc.const import DOMAIN
from custom_components.legrand_rflc.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import EmulatedIntegration
from .lc7001_emulator import (
    ANNOUNCE_FIRMWARE_INSTALL,
    ANNOUNCE_FORCED_RESTART,
    ANNOUNCE_SYSTEM_RESTART,
    DIMMER,
    SWITCH,
    TASK_ELIOT_MQTT,
    TASK_ELIOT_REST,
    EmulatedZone,
    LC7001Emulator,
)
from .test_reboot_reconcile import (
    DIMMER_ON,
    LEVEL,
    ON_ZONES,
    RECONCILE_LOGGER,
    SHORT_CAP,
    SWITCH_ON,
    ZONE_OFF,
    _first_session,
    _outage,
    _reconciler,
    _reconnect_after,
    _records,
    _set_zone_requests,
    _wait_reconciled,
)

HOST = "127.0.0.1"


@pytest.fixture
def emulated_zones() -> list[EmulatedZone]:
    """A switch on, a dimmer on at LEVEL, a dimmer off at 100."""
    return [
        EmulatedZone(SWITCH_ON, "Hall", SWITCH, power=True),
        EmulatedZone(DIMMER_ON, "Lounge", DIMMER, power=True, power_level=LEVEL),
        EmulatedZone(ZONE_OFF, "Porch", DIMMER, power=False, power_level=100),
    ]


async def _barrier(emulated: EmulatedIntegration) -> None:
    """Return once the Hub has read every frame the emulator sent before.

    The reply to a request follows them on the socket.
    """
    hub = emulated.hub
    replied: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def handle(_message: Any) -> None:
        if not replied.done():
            replied.set_result(None)

    cancel = await hub.handle_send(handle, hub.compose_list_zones())
    try:
        await asyncio.wait_for(replied, 2.0)
    finally:
        cancel()


# ---- restart announcements ----


def _watchdog(task: int) -> Callable[[LC7001Emulator], Awaitable[Any]]:
    async def announce(emulator: LC7001Emulator) -> Any:
        return await emulator.broadcast_watchdog_reboot(task)

    return announce


def _announcement(kind: str) -> Callable[[LC7001Emulator], Awaitable[Any]]:
    async def announce(emulator: LC7001Emulator) -> Any:
        return await emulator.announce_restart(kind)

    return announce


_SYSTEM_RESTART_LOG = f"{HOST}: hub system restart: the hub is restarting"
_INSTALL_LOG = (
    f"{HOST}: hub firmware install returned code 0, the hub is restarting"
)


@pytest.mark.parametrize(
    ("announce", "expected"),
    [
        (
            _watchdog(TASK_ELIOT_MQTT),
            [
                f"{HOST}: hub watchdog: task 15 (cloud MQTT task) stalled, "
                "the hub is restarting"
            ],
        ),
        (
            _watchdog(TASK_ELIOT_REST),
            [
                f"{HOST}: hub watchdog: task 16 (cloud REST task) stalled, "
                "the hub is restarting"
            ],
        ),
        # Three SYSTEM RESTART frames: one line.
        (_announcement(ANNOUNCE_SYSTEM_RESTART), [_SYSTEM_RESTART_LOG]),
        # "Entering InstallFirmwareToFlash()" is not one (DEBUG).
        (
            _announcement(ANNOUNCE_FIRMWARE_INSTALL),
            [_INSTALL_LOG, _SYSTEM_RESTART_LOG],
        ),
        (
            _announcement(ANNOUNCE_FORCED_RESTART),
            [
                _INSTALL_LOG,
                f"{HOST}: hub restart timer failed, the hub is forcing a restart",
            ],
        ),
    ],
    ids=[
        "watchdog-mqtt",
        "watchdog-rest",
        "system-restart",
        "firmware-install",
        "forced-restart",
    ],
)
async def test_restart_announcement_is_logged_and_arms_r1(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    announce: Callable[[LC7001Emulator], Awaitable[Any]],
    expected: list[str],
) -> None:
    """A WARNING when the frames arrive; the reset after them is R1.

    No minute tick at all: only the announcement can decide, at the
    authentication of the next session.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    reconciler = _reconciler(emulated)

    await announce(emulator)
    await _barrier(emulated)
    assert reconciler._baseline.announced_restart  # noqa: SLF001
    assert _records(caplog, RECONCILE_LOGGER) == expected

    connection = await _reconnect_after(emulated, emulator.reboot)
    await _wait_reconciled(emulated)

    info = reconciler.restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_ANNOUNCED)
    assert [zid for zid, _p in _set_zone_requests(emulated, connection)] == list(
        ON_ZONES
    )
    warnings = _records(caplog, RECONCILE_LOGGER)
    assert warnings[:-1] == expected
    assert warnings[-1].startswith(f"{HOST}: the hub restarted (tier R1)")


async def test_restart_announcement_is_logged_once_per_connection(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hub repeats SYSTEM RESTART until it resets: one line per connection."""
    emulated = emulated_setup
    emulator = emulated.emulator
    for remaining_ms in (900, 600, 300):
        await emulator.broadcast_system_restart(remaining_ms)
    await _barrier(emulated)
    assert _records(caplog, RECONCILE_LOGGER) == [_SYSTEM_RESTART_LOG]

    await _reconnect_after(emulated, emulator.reboot)
    await _wait_reconciled(emulated)
    for remaining_ms in (900, 600):
        await emulator.broadcast_system_restart(remaining_ms)
    await _barrier(emulated)

    assert _records(caplog, RECONCILE_LOGGER).count(_SYSTEM_RESTART_LOG) == 2


async def test_other_debug_frames_are_debug_only(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No WARNING and no R1 for "All task counters are normal" and the like.

    The counters-normal frame is recorded in the restart info; a plain drop
    after these frames is not decided at authentication and sends nothing.
    """
    caplog.set_level(logging.DEBUG, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    reconciler = _reconciler(emulated)
    await _first_session(emulated)

    await emulator.broadcast_debug(
        0, "UPDATE_COMMAND_INSTALL_FIRMWARE", "Entering InstallFirmwareToFlash()"
    )
    await emulator.broadcast_task_counters_normal()
    await _barrier(emulated)

    assert reconciler.restart_info.watchdog_normal_at is not None
    assert _records(caplog, RECONCILE_LOGGER) == []
    assert _records(caplog, RECONCILE_LOGGER, logging.DEBUG) == [
        f"{HOST}: hub debug frame: tag 'UPDATE_COMMAND_INSTALL_FIRMWARE', "
        "text 'Entering InstallFirmwareToFlash()', Number 0",
        f"{HOST}: hub debug frame: tag 'Watchdog:', "
        "text 'All task counters are normal', Number 0",
    ]
    assert not reconciler._baseline.announced_restart  # noqa: SLF001

    connection = await _reconnect_after(emulated, emulator.drop)
    session = reconciler._session  # noqa: SLF001
    assert session is not None and session.verdict is None
    await emulator.minute()
    await _wait_reconciled(emulated)

    info = reconciler.restart_info
    assert (info.verdict, info.tier) == (reboot.NOT_REBOOTED, reboot.TIER_FIRST_SYNC)
    assert _set_zone_requests(emulated, connection) == []
    assert _records(caplog, RECONCILE_LOGGER) == []


# ---- the "Last restart" sensor ----

LAST_RESTART_ID = f"{HOST}:sensor:last_restart"


def _last_restart(hass: HomeAssistant) -> State:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, LAST_RESTART_ID
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def _attributes(state: State) -> dict[str, Any]:
    keys = (
        "verdict",
        "tier",
        "detected_at",
        "reasserted_zones",
        "failed_reasserts",
        "from_saved_state",
    )
    return {key: state.attributes[key] for key in keys}


def _from_timestamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


NO_VERDICT = {
    "verdict": None,
    "tier": None,
    "detected_at": None,
    "reasserted_zones": [],
    "failed_reasserts": [],
    "from_saved_state": None,
}


async def test_last_restart_sensor_entity(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A diagnostic timestamp sensor on the hub device."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, LAST_RESTART_ID)
    assert entity_id == "sensor.whole_house_lighting_controller_last_restart"
    entry = registry.async_get(entity_id)
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    assert entry.translation_key == "last_restart"
    assert entry.original_device_class == SensorDeviceClass.TIMESTAMP
    device = dr.async_get(hass).async_get(entry.device_id)
    assert device.identifiers == {(DOMAIN, HOST)}
    state = _last_restart(hass)
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TIMESTAMP
    assert state.attributes["friendly_name"] == (
        "Whole House Lighting Controller Last restart"
    )


async def test_last_restart_sensor_from_the_first_sync(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A synced clock: unknown until the first BroadcastDiagnostics.

    Then firstSystemTime, the boot's first time sync, in UTC.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    state = _last_restart(hass)
    assert state.state == STATE_UNKNOWN
    assert _attributes(state) == NO_VERDICT

    await emulator.minute()
    expected = _from_timestamp(emulator.first_system_time)
    await emulated.wait_until(
        lambda: _last_restart(hass).state == expected, what="first sync shown"
    )
    assert _attributes(_last_restart(hass)) == NO_VERDICT


@pytest.mark.parametrize(
    "emulator_options", [{"internet": False, "effective_time_zone": -10800}]
)
async def test_last_restart_sensor_from_the_seeded_clock(
    hass: HomeAssistant, emulated: EmulatedIntegration
) -> None:
    """No time sync since the boot: the uptime that the seeded clock gives.

    CurrentTime is 1429810320 + uptime - EffectiveTimeZone; the estimate is
    HA's now minus that uptime. A large uptime, so that "now" is not right.
    """
    emulator = emulated.emulator
    emulator.advance(1800)
    await emulated.async_setup()
    await emulated.wait_until(
        lambda: _last_restart(hass).state != STATE_UNKNOWN, what="estimate shown"
    )

    shown = dt_util.parse_datetime(_last_restart(hass).state)
    expected = dt_util.utcnow() - timedelta(seconds=emulator.uptime())
    assert abs((shown - expected).total_seconds()) < 2
    assert emulator.uptime() > 1800
    assert _attributes(_last_restart(hass)) == NO_VERDICT

    # A first sync long after the boot is not the boot: the estimate stays.
    emulator.internet = True
    await emulator.minute()
    await _barrier(emulated)
    assert emulator.first_system_time
    assert dt_util.parse_datetime(_last_restart(hass).state) == shown


async def test_boot_estimate_counts_the_time_since_the_frame(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A seeded CurrentTime read 100 s ago: the boot is 100 s further back."""
    marker = reboot.Marker(
        current_time=reboot.SEEDED_TIME + 600,
        current_time_monotonic=time.monotonic() - 100,
        effective_tz=0,
    )
    estimate = _reconciler(emulated_setup)._boot_estimate(marker)  # noqa: SLF001
    assert estimate is not None
    expected = dt_util.utcnow() - timedelta(seconds=700)
    assert abs((estimate - expected).total_seconds()) < 2


async def test_last_restart_sensor_after_a_restart(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The new boot's first sync, the verdict and the re-asserted zones."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    before = _from_timestamp(emulator.first_system_time)
    await emulated.wait_until(lambda: _last_restart(hass).state == before)

    await _reconnect_after(emulated, emulator.reboot)
    await emulated.wait_until(
        lambda: _last_restart(hass).state == before, what="old boot still shown"
    )
    await emulator.minute()
    await _wait_reconciled(emulated)

    state = _last_restart(hass)
    assert state.state == _from_timestamp(emulator.first_system_time)
    assert state.state != before
    attributes = _attributes(state)
    detected_at = dt_util.parse_datetime(attributes.pop("detected_at"))
    assert abs((dt_util.utcnow() - detected_at).total_seconds()) < 5
    assert attributes == {
        "verdict": reboot.REBOOTED,
        "tier": reboot.TIER_FIRST_SYNC,
        "reasserted_zones": [emulated.entity_id(zid) for zid in ON_ZONES],
        "failed_reasserts": [],
        "from_saved_state": False,
    }


async def test_last_restart_sensor_keeps_the_restarts_zones(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A later reconnection without restart: its verdict, the restart's zones."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await _reconnect_after(emulated, emulator.reboot)
    await emulator.minute()
    await _wait_reconciled(emulated)
    restarted = _attributes(_last_restart(hass))

    await _reconnect_after(emulated, emulator.drop)
    await emulator.minute()
    await _wait_reconciled(emulated)

    attributes = _attributes(_last_restart(hass))
    assert attributes["verdict"] == reboot.NOT_REBOOTED
    assert attributes["detected_at"] != restarted["detected_at"]
    assert attributes["reasserted_zones"] == [
        emulated.entity_id(zid) for zid in ON_ZONES
    ]
    assert attributes["failed_reasserts"] == []


async def test_last_restart_sensor_unknown_at_the_cap(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Undecided at the cap: unknown, until this session shows its boot.

    The reconciled session is trusted: its first diagnostics give the
    boot's first sync again, and the late verdict says no restart happened.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    first_sync = _from_timestamp(emulator.first_system_time)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        await _outage(emulated)
        await _wait_reconciled(emulated)

    state = _last_restart(hass)
    assert state.state == STATE_UNKNOWN
    assert state.attributes["verdict"] == reboot.UNKNOWN
    assert state.attributes["tier"] is None
    assert state.attributes["detected_at"] is not None
    assert state.attributes["reasserted_zones"] == []

    await emulator.minute()
    await emulated.wait_until(
        lambda: _last_restart(hass).state == first_sync, what="boot shown again"
    )
    late = _last_restart(hass).attributes
    assert (late["verdict"], late["tier"]) == (
        reboot.NOT_REBOOTED,
        reboot.TIER_FIRST_SYNC,
    )


# ---- diagnostics ----


async def test_diagnostics_carry_the_restart_info(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """After a restart, connected and while disconnected; JSON as it is."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _first_session(emulated)
    await _reconnect_after(emulated, emulator.reboot)
    emulator.diagnostic_counters["rfm100MsgAllocErr:"] = 3
    await emulator.broadcast_task_counters_normal()
    await emulator.minute()
    await _wait_reconciled(emulated)
    await _barrier(emulated)

    diag = await async_get_config_entry_diagnostics(hass, emulated.entry)

    restart = diag["restart"]
    detected_at = dt_util.parse_datetime(restart.pop("detected_at"))
    watchdog_normal_at = dt_util.parse_datetime(restart.pop("watchdog_normal_at"))
    assert detected_at is not None and watchdog_normal_at is not None
    assert restart == {
        "boot_estimate": _from_timestamp(emulator.first_system_time),
        "verdict": reboot.REBOOTED,
        "tier": reboot.TIER_FIRST_SYNC,
        "reasserted_zones": [emulated.entity_id(zid) for zid in ON_ZONES],
        "failed_reasserts": [],
        "from_saved_state": False,
        "diagnostic_errors": {
            "rfm100MsgAllocErr:": 3,
            "socketMonMsgAllocErr:": 0,
            "no_json_msg_slot:": 0,
        },
    }
    assert [zone["zid"] for zone in diag["zones"]] == list(emulator.zones)
    json.dumps(diag)

    async with emulator.offline():
        await emulated.wait_until(
            lambda: _last_restart(hass).state == STATE_UNAVAILABLE,
            what="disconnected",
        )
        offline = await async_get_config_entry_diagnostics(hass, emulated.entry)

    assert offline["hub"]["connected"] is False
    assert "zones" not in offline
    assert offline["restart"]["verdict"] == reboot.REBOOTED
    assert offline["restart"]["reasserted_zones"] == restart["reasserted_zones"]
    json.dumps(offline)
