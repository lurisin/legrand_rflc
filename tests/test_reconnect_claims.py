"""Claims F1-F4 about reconnection, on the real hub.py and integration.

Every test states the correct behaviour. A test that fails on the code at
a574b66 is marked ``xfail(strict=True)`` with the claim id, and ``raises=``
names the failure that was observed there, so a broken harness is not taken
for the bug. The fix removes the marker. The observed failure is in each
docstring ("a574b66: ...").

All timeouts of the integration are scaled by TIME_SCALE (conftest.py): the
5 s per-zone refresh wait is REFRESH_WAIT and COMMAND_TIMEOUT is
SCALED_COMMAND_TIMEOUT, so the ratios are as in production.

Where a test needs the hub's report to be applied after a reconnection, it
first lets the hub send its minute broadcasts, so that a reboot check based
on them can decide "not rebooted". If the fix decides on another signal,
send that signal there instead.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.legrand_rflc.hub import Hub

from .conftest import (
    REFRESH_WAIT,
    SCALED_COMMAND_TIMEOUT,
    EmulatedIntegration,
)

HUB_LOGGER = "custom_components.legrand_rflc.hub"
REFRESH_TIMEOUT_LOG = "timeout refreshing state"

# What HA shows before each scenario (default_emulated_zones()).
CACHED = {0: STATE_ON, 1: STATE_OFF, 2: STATE_ON}
UNAVAILABLE = {zid: STATE_UNAVAILABLE for zid in CACHED}
# Wall switches used while HA was disconnected, and what HA should then show.
OUTAGE_CHANGES = {0: False, 1: True, 2: False}
AFTER_OUTAGE = {0: STATE_OFF, 1: STATE_ON, 2: STATE_OFF}
# Long enough for the slow refresh of a574b66 (3 zones x REFRESH_WAIT).
SLOW = 5.0


def _now() -> float:
    return asyncio.get_running_loop().time()


async def _call_light(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call(
        "light", service, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def _reconnect(
    emulated: EmulatedIntegration, changes: dict[int, bool] | None = None
) -> tuple[Any, float]:
    """Make the hub unreachable, apply wall changes, bring it back.

    Return the new connection and the time the Hub re-authenticated.
    """
    emulator = emulated.emulator
    authentications = emulated.event_count("authenticated")
    async with emulator.offline():
        await emulated.wait_states(UNAVAILABLE)
        for zid, power in (changes or {}).items():
            emulator.set_zone(zid, power=power)
    conn = await emulator.wait_authenticated(len(emulator.connections) + 1)
    t_auth = await emulated.wait_hub_event("authenticated", authentications + 1)
    return conn, t_auth


def _record_replies(hub: Hub) -> list[tuple[float, dict]]:
    """Record when the Hub's frame reader handles each ReportZoneProperties."""
    replies: list[tuple[float, dict]] = []

    async def record(message: dict) -> None:
        replies.append((_now(), message))

    hub.on(hub.EVENT_REPORT_ZONE_PROPERTIES, record)
    return replies


def _hub_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == HUB_LOGGER and record.levelno >= logging.WARNING
    ]


# ---- F1: the refresh after a reconnection blocks the frame reader ----


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F1: the refresh waits for each reply inside the frame reader",
)
async def test_f1_refresh_replies_are_read_at_once(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a reconnection every refresh reply is read within seconds.

    a574b66: the last reply is read 3 x REFRESH_WAIT after authentication
    (one per-zone timeout per zone; the limit is one REFRESH_WAIT), and the
    "timeout refreshing state" warning is logged once per zone.
    """
    replies = _record_replies(emulated_setup.hub)
    _conn, t_auth = await _reconnect(emulated_setup)
    await emulated_setup.wait_until(lambda: len(replies) >= 3, SLOW)

    elapsed = replies[2][0] - t_auth
    assert elapsed < REFRESH_WAIT, f"3 replies read after {elapsed:.3f} s"
    assert sorted(message["ZID"] for _t, message in replies) == [0, 1, 2]
    assert REFRESH_TIMEOUT_LOG not in caplog.text


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F1: one missing reply delays every other reply of the refresh",
)
async def test_f1_one_slow_reply_does_not_delay_the_others(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Replies are handled as they arrive, even when one is late.

    a574b66: with the first zone's reply held back, the replies for zones 1
    and 2 are read only when the whole refresh has timed out
    (3 x REFRESH_WAIT).
    """
    emulator = emulated_setup.emulator
    replies = _record_replies(emulated_setup.hub)
    held = emulator.hold_replies(
        lambda _conn, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == 0
    )
    _conn, t_auth = await _reconnect(emulated_setup)
    await emulated_setup.wait_until(
        lambda: {message["ZID"] for _t, message in replies} >= {1, 2}, SLOW
    )
    read = max(t for t, message in replies if message["ZID"] in (1, 2))
    assert read - t_auth < REFRESH_WAIT, f"read after {read - t_auth:.3f} s"

    await emulator.release_replies(held)
    await emulated_setup.wait_until(
        lambda: any(message["ZID"] == 0 for _t, message in replies)
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F1: the hub's report is applied only after N per-zone timeouts",
)
async def test_f1_changed_zones_are_applied_promptly(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Zones switched at the wall during an outage show the hub's report.

    The hub did not reboot (its minute broadcast continues the counters), so
    the hub's report wins and is applied within seconds.

    a574b66: the states change only 3 x REFRESH_WAIT after authentication
    (limit: one REFRESH_WAIT).
    """
    emulator = emulated_setup.emulator
    await emulator.minute()
    _conn, t_auth = await _reconnect(emulated_setup, OUTAGE_CHANGES)
    await emulator.minute()
    done = await emulated_setup.wait_states(AFTER_OUTAGE, SLOW)
    assert done - t_auth < REFRESH_WAIT, f"applied after {done - t_auth:.3f} s"


@pytest.mark.xfail(
    strict=True,
    raises=HomeAssistantError,
    reason="F1: a light command during the refresh times out",
)
async def test_f1_command_during_refresh_succeeds(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A light command sent while the refresh runs is confirmed in time.

    a574b66: the hub's Success reply sits unread behind the refresh, so the
    service call raises HomeAssistantError (command_timeout) after
    COMMAND_TIMEOUT; the hub executed the command all the same.
    """
    emulator = emulated_setup.emulator
    conn, _t_auth = await _reconnect(emulated_setup)
    await emulator.wait_request("ReportZoneProperties", connection=conn.number)

    start = _now()
    await _call_light(hass, SERVICE_TURN_OFF, emulated_setup.entity_id(2))
    assert _now() - start < SCALED_COMMAND_TIMEOUT
    assert emulator.requests("SetZoneProperties", connection=conn.number, zid=2)
    await emulated_setup.wait_states({2: STATE_OFF})


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F1: wall-switch broadcasts are read only after the refresh",
)
async def test_f1_wall_switch_during_refresh_is_applied_promptly(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A ZonePropertiesChanged broadcast during the refresh wins at once.

    a574b66: the broadcast is read with the refresh replies, 3 x
    REFRESH_WAIT after authentication.
    """
    emulator = emulated_setup.emulator
    conn, _t_auth = await _reconnect(emulated_setup)
    await emulator.wait_request("ReportZoneProperties", connection=conn.number, zid=0)
    await emulator.wall_switch(0, False)
    start = _now()
    done = await emulated_setup.wait_states({0: STATE_OFF}, SLOW)
    assert done - start < REFRESH_WAIT, f"applied after {done - start:.3f} s"


async def test_f1_sensor_requests_are_sent_at_once_after_reconnect(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The sensor platform's requests go out right after re-authentication.

    Correction to the brief: _request_initial_data is registered on
    EVENT_AUTHENTICATED while the platforms are set up, before any light
    entity exists, so on a reconnection it runs before the light refresh,
    not last. Its replies are still read late on a574b66 (see
    test_f1_refresh_replies_are_read_at_once).
    """
    emulator = emulated_setup.emulator
    conn, t_auth = await _reconnect(emulated_setup)
    system = await emulator.wait_request(
        "ReportSystemProperties", connection=conn.number, timeout=SLOW
    )
    zones = await emulator.wait_request(
        "ListZones", connection=conn.number, timeout=SLOW
    )
    assert system.time - t_auth < REFRESH_WAIT
    assert zones.time - t_auth < REFRESH_WAIT


async def test_f1_first_connection_is_not_affected(
    hass: HomeAssistant,
    emulated: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """At HA start the zones load at once and commands work at once.

    The entities are created from the ListZones/ReportZoneProperties replies
    after EVENT_AUTHENTICATED was emitted, so no refresh handler exists yet
    and nothing blocks the frame reader. Passes on a574b66.
    """
    await emulated.async_setup(wait=False)
    t_auth = await emulated.wait_hub_event("authenticated", 1)
    done = await emulated.wait_states(CACHED)
    assert done - t_auth < REFRESH_WAIT, f"loaded after {done - t_auth:.3f} s"
    assert REFRESH_TIMEOUT_LOG not in caplog.text

    start = _now()
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(0))
    assert _now() - start < SCALED_COMMAND_TIMEOUT
    await emulated.wait_states({0: STATE_OFF})
