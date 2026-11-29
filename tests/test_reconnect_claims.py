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
import contextlib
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

from custom_components.legrand_rflc.const import DOMAIN
from custom_components.legrand_rflc.hub import Hub

from .conftest import (
    EMULATED_HOST,
    HUB_LOOP_TIMEOUT,
    HUB_READ_TIMEOUT,
    MOCK_KEY_HEX,
    REFRESH_WAIT,
    SCALED_COMMAND_TIMEOUT,
    EmulatedIntegration,
    pending_reply_handlers,
)
from .lc7001_emulator import LC7001Emulator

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


# ---- F2: one-shot reply handlers and the ZID ----


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F2: a command while disconnected waits COMMAND_TIMEOUT",
)
async def test_f2_command_while_disconnected_fails_at_once(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A command that cannot be sent fails at once with a translated error.

    HA skips unavailable entities in service calls, so this calls the
    entity directly: it is the case of a call that passed the availability
    check (or waited for PARALLEL_UPDATES) just before the connection dropped.

    a574b66: _Sender.send() only logs a warning, then the command waits the
    whole COMMAND_TIMEOUT and raises command_timeout.
    """
    async with emulated_setup.emulator.offline():
        await emulated_setup.wait_states(UNAVAILABLE)
        entity = emulated_setup.entity(1)
        start = _now()
        with pytest.raises(HomeAssistantError) as error:
            await entity.async_turn_on()
        elapsed = _now() - start
    assert elapsed < SCALED_COMMAND_TIMEOUT / 2, f"failed after {elapsed:.3f} s"
    assert error.value.translation_domain == DOMAIN


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F2: handle_send while disconnected leaves a handler on the next ID",
)
async def test_f2_command_while_disconnected_leaves_no_reply_handler(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """No reply handler stays behind for a request that was never sent.

    a574b66: one handler is left on ID:<last ID + 1>; it would receive the
    reply to the next request sent after the reconnection.
    """
    hub = emulated_setup.hub
    async with emulated_setup.emulator.offline():
        await emulated_setup.wait_states(UNAVAILABLE)
        with pytest.raises(HomeAssistantError):
            await emulated_setup.entity(1).async_turn_on()
        assert pending_reply_handlers(hub) == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F2: a handler stacked while disconnected gets another zone's reply",
)
async def test_f2_reply_handler_receives_only_its_own_reply(
    lc7001: LC7001Emulator,
) -> None:
    """At Hub level: the reply for zone 1 never reaches zone 0's handler.

    a574b66: handle_send(report zone 0) while disconnected registers on
    ID:1 and sends nothing; after the reconnection report zone 1 is sent with
    ID 1, and both handlers receive zone 1's reply. In the integration this
    path is reachable only by a call that is not a refresh (see
    test_f2_command_while_disconnected_is_never_confirmed_by_another_reply).
    """
    hub = Hub(
        EMULATED_HOST,
        port=lc7001.port,
        read_timeout=HUB_READ_TIMEOUT,
        loop_timeout=HUB_LOOP_TIMEOUT,
    )
    authenticated = asyncio.Event()

    async def on_authenticated(*_args: object) -> None:
        authenticated.set()

    hub.on(hub.EVENT_AUTHENTICATED, on_authenticated)
    received: dict[int, list[dict]] = {0: [], 1: []}

    def handler(zid: int) -> Any:
        async def handle(message: dict) -> None:
            received[zid].append(message)

        return handle

    await lc7001.go_offline()
    task = asyncio.create_task(hub.loop())
    try:
        # A fix may refuse to queue a request while disconnected.
        with contextlib.suppress(Exception):
            await hub.handle_send(handler(0), hub.compose_report_zone_properties(0))
        await lc7001.go_online()
        await asyncio.wait_for(authenticated.wait(), 2.0)
        await hub.handle_send(handler(1), hub.compose_report_zone_properties(1))
        await lc7001.wait_for(lambda: received[1], what="reply for zone 1")
        assert [message.get("ZID") for message in received[0]] in ([], [0])
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_f2_command_while_disconnected_is_never_confirmed_by_another_reply(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A command is reported as done only if the hub received it.

    Guard for the fix. On a574b66 the stale handler of a command sent while
    disconnected sits on the ID of the first request after the
    reconnection (the sensor's ReportSystemProperties), but F1 keeps that
    reply unread until the command has timed out, so this passes. Once the
    refresh no longer blocks the reader, the stale handler would take that
    reply as the command's Success unless F2 is fixed too.
    """
    emulator = emulated_setup.emulator
    async with emulator.offline():
        await emulated_setup.wait_states(UNAVAILABLE)
        command = asyncio.create_task(emulated_setup.entity(2).async_turn_off())
        await asyncio.sleep(0)
    try:
        await command
    except HomeAssistantError:
        return
    assert emulator.requests("SetZoneProperties", zid=2), (
        "the command was confirmed but the hub never received it"
    )


async def test_f2_disconnect_during_refresh_applies_each_reply_to_its_zone(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A drop in the middle of the refresh mixes up no zones.

    The connection drops after the first refresh request (the other
    replies are held, so the refresh is incomplete) and the Hub reconnects.
    Every zone must end with its own zone's state. Passes on a574b66: the
    refresh handlers are only registered while connected, and the
    _emit_id catch-up flushes the handlers of the dead connection.
    """
    emulator = emulated_setup.emulator
    await emulator.minute()
    next_connection = len(emulator.connections) + 1
    held = emulator.hold_replies(
        lambda conn, request: conn == next_connection
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") != 0
    )
    conn, _t_auth = await _reconnect(emulated_setup, OUTAGE_CHANGES)
    assert conn.number == next_connection
    await emulator.wait_request("ReportZoneProperties", connection=conn.number)
    await emulator.drop(conn.number)
    held.active = False

    again = await emulator.wait_authenticated(conn.number + 1, timeout=SLOW)
    await emulator.wait_request(
        "ReportZoneProperties", connection=again.number, count=3, timeout=SLOW
    )
    await emulator.minute()
    await emulated_setup.wait_states(AFTER_OUTAGE, SLOW)


# ---- F3: availability before re-authentication ----


async def _held_reconnect(
    emulated: EmulatedIntegration, snapshot: Any
) -> tuple[Any, Any]:
    """Drop, hold the next greeting, return a snapshot taken while held.

    The snapshot is taken by an EVENT_CONNECTED handler registered after the
    entities' handlers, then again a little later while still held.
    """
    emulator = emulated.emulator
    hub = emulated.hub
    seen: list[Any] = []

    async def on_connected(*_args: object) -> None:
        seen.append(snapshot())

    hub.on(hub.EVENT_CONNECTED, on_connected)
    emulator.hold_greeting = True
    await emulator.drop()
    await emulated.wait_until(lambda: seen, 2.0, "EVENT_CONNECTED")
    await asyncio.sleep(0.05)
    later = snapshot()
    hub.off(hub.EVENT_CONNECTED, on_connected)
    return seen[0], later


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F3: _authenticated is not reset, lights are available before auth",
)
async def test_f3_lights_unavailable_until_reauthenticated(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Between the TCP connect and the re-authentication lights are unavailable.

    a574b66: EVENT_CONNECTED writes the entities' state with available =
    connected and the stale authenticated flag, so HA shows the cached
    on/off states before the hub has authenticated the connection.
    """
    emulator = emulated_setup.emulator
    at_connect, while_held = await _held_reconnect(
        emulated_setup, emulated_setup.states
    )
    emulator.release_greeting()
    await emulated_setup.wait_hub_event("authenticated", 2)
    assert at_connect == UNAVAILABLE
    assert while_held == UNAVAILABLE


async def test_f3_sensors_unavailable_until_reauthenticated(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The hub sensors are not shown available before re-authentication.

    Passes on a574b66: the sensors write their state on EVENT_DISCONNECTED
    only, so they stay unavailable through the window even though their
    available property is already True.
    """
    emulator = emulated_setup.emulator
    await emulator.minute()
    at_connect, while_held = await _held_reconnect(
        emulated_setup, emulated_setup.sensor_states
    )
    emulator.release_greeting()
    await emulated_setup.wait_hub_event("authenticated", 2)
    assert at_connect and set(at_connect.values()) == {STATE_UNAVAILABLE}
    assert set(while_held.values()) == {STATE_UNAVAILABLE}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F3: broadcast sensors stay unavailable after re-authentication",
)
async def test_f3_sensors_available_again_after_reauthentication(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Once re-authenticated, every hub sensor is available again.

    a574b66: the sensors fed by BroadcastMemory/BroadcastDiagnostics
    (free memory, connected clients, firmware version, password exempt)
    write no state on (re)authentication, so they stay unavailable until
    the hub's next minute broadcast, up to a minute later.
    """
    emulator = emulated_setup.emulator
    await emulator.minute()
    await emulated_setup.wait_until(
        lambda: "unknown" not in emulated_setup.sensor_states().values()
    )
    conn, _t_auth = await _reconnect(emulated_setup)
    # Let the slow refresh of a574b66 finish so only the sensors are judged.
    await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, count=3, timeout=SLOW
    )
    await emulated_setup.wait_until(
        lambda: emulated_setup.sensor_states()[
            "sensor.whole_house_lighting_controller_zone_count"
        ]
        != STATE_UNAVAILABLE,
        SLOW,
    )
    states = emulated_setup.sensor_states()
    unavailable = sorted(k for k, v in states.items() if v == STATE_UNAVAILABLE)
    assert unavailable == []


@pytest.mark.parametrize(
    "emulator_options", [{"key": bytes.fromhex(MOCK_KEY_HEX)}]
)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F3: a command before re-authentication is swallowed by the hub",
)
async def test_f3_no_request_reaches_hub_before_reauthentication(
    hass: HomeAssistant, emulated: EmulatedIntegration
) -> None:
    """With a password, nothing is sent before the challenge response.

    The LC7001 reads the challenge response with a sliding hex window
    (Socket_Task.c ~2915-2960) and drops anything else, and it answers only
    JSA_EVAL_WAIT_SEC (2 s) after the response, so the window is real.

    a574b66: the light looks available (F3), an automation's command is
    written before the challenge response, the hub swallows it and the
    command times out.
    """
    await emulated.async_setup(key_hex=MOCK_KEY_HEX)
    emulator = emulated.emulator
    hub = emulated.hub
    connected = asyncio.Event()

    async def on_connected(*_args: object) -> None:
        connected.set()

    hub.on(hub.EVENT_CONNECTED, on_connected)
    emulator.hold_greeting = True
    await emulator.drop()
    await asyncio.wait_for(connected.wait(), 2.0)
    conn = await emulator.wait_connection(3)

    call = asyncio.create_task(
        _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(2))
    )
    await asyncio.sleep(SCALED_COMMAND_TIMEOUT / 4)
    emulator.release_greeting()
    with contextlib.suppress(HomeAssistantError):
        await call
    await emulated.wait_hub_event("authenticated", 2, SLOW)

    swallowed = [
        frame.raw
        for frame in emulator.received
        if frame.connection == conn.number
        and frame.phase == "pre-auth"
        and b"{" in frame.raw
    ]
    assert swallowed == []


# ---- F4: the read timeout is logged as "OSError " ----


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F4: TimeoutError is caught by except OSError and logged as 'OSError '",
)
async def test_f4_read_timeout_is_logged_as_timeout(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hub that stops sending is logged as a read timeout.

    a574b66: the only warning is "OSError " (empty text), because
    TimeoutError is a subclass of OSError on Python >= 3.11 and the
    except OSError branch comes first.
    """
    emulator = emulated_setup.emulator
    emulator.silent = True
    await emulated_setup.wait_hub_event("disconnected", 1, SLOW)
    emulator.silent = False
    warnings = _hub_warnings(caplog)
    assert any("timeout" in message.lower() for message in warnings), warnings
    assert all(message.strip() != "OSError" for message in warnings), warnings
