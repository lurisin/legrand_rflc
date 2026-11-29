"""What the integration shows of the hub's restarts, on the real hub.py.

The WARNING logs of the hub's restart announcements, the "Last restart"
sensor and the restart info in the diagnostics, against LC7001Emulator.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.legrand_rflc import reboot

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
    SWITCH_ON,
    ZONE_OFF,
    _first_session,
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
