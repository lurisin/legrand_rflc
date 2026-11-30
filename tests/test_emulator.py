"""The LC7001 emulator and the real hub.py, end to end.

These tests check the emulator itself and give a passing control for each
scenario that tests/test_reconnect_claims.py uses: if one of them fails, the
harness is broken, not the integration.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from typing import Any

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant

from custom_components.legrand_rflc.hub import Hub, hash_password

from .conftest import (
    MOCK_KEY_HEX,
    SCALED_COMMAND_TIMEOUT,
    EmulatedIntegration,
)
from .lc7001_emulator import (
    ANNOUNCE_FIRMWARE_INSTALL,
    ANNOUNCE_FORCED_RESTART,
    ANNOUNCE_SYSTEM_RESTART,
    ANNOUNCE_WATCHDOG,
    AUTH_CHALLENGE,
    AUTH_INVALID,
    AUTH_OK,
    DEFAULT_SYSTEM_TIME,
    GREETING,
    HOST,
    TASK_ELIOT_REST,
    VALID_TIME_MIN,
    LC7001Emulator,
)


async def _call_light(
    hass: HomeAssistant, service: str, entity_id: str, **data: object
) -> None:
    await hass.services.async_call(
        "light", service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )


class RawClient:
    """A bare JSON client of the emulator (no password), reading the wire.

    Every frame read is kept in order in ``frames``; pings are left out of
    ``messages()``.
    """

    def __init__(self, emulator: LC7001Emulator) -> None:
        self.emulator = emulator
        self.frames: list[dict[str, Any]] = []
        self._next_id = 100
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._changed = asyncio.Event()

    async def __aenter__(self) -> RawClient:
        self._reader, self._writer = await asyncio.open_connection(
            HOST, self.emulator.port
        )
        self._task = asyncio.create_task(self._read())
        # The MAC greeting arrives with the first ping: the hub then sends
        # this client broadcasts.
        await self.wait(lambda: self.frames, "first frame")
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._task is not None and self._writer is not None
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._writer.close()
        with contextlib.suppress(ConnectionError):
            await self._writer.wait_closed()

    async def _read(self) -> None:
        assert self._reader is not None
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                raw = (await self._reader.readuntil(b"\x00"))[:-1]
                if raw.startswith(b'{"MAC":'):  # sent with no NUL of its own
                    raw = raw[raw.index(b"}") + 1 :]
                self.frames.append(json.loads(raw))
                self._changed.set()

    async def wait(
        self, predicate: Callable[[], Any], what: str = "", timeout: float = 2.0
    ) -> Any:
        async with asyncio.timeout(timeout):
            while not (value := predicate()):
                self._changed.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), 0.05)
            return value

    def messages(self, service: str | None = None) -> list[dict[str, Any]]:
        """Frames read, without pings; only those of service if given."""
        return [
            frame
            for frame in self.frames
            if frame.get("Service") != "ping"
            and (service is None or frame.get("Service") == service)
        ]

    async def send(self, message: dict[str, Any]) -> int:
        """Send a request with the next ID; return the ID."""
        assert self._writer is not None
        self._next_id += 1
        self._writer.write(
            json.dumps({"ID": self._next_id, **message}).encode() + b"\x00"
        )
        await self._writer.drain()
        return self._next_id

    async def request(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a request and return the hub's reply to it."""
        request_id = await self.send(message)
        return await self.wait(
            lambda: next((f for f in self.frames if f.get("ID") == request_id), None),
            f"reply to {message}",
        )

    async def next_ping(self) -> dict[str, Any]:
        """The first ping read from now on."""
        count = len(self.frames)
        return await self.wait(
            lambda: next(
                (f for f in self.frames[count:] if f.get("Service") == "ping"), None
            ),
            "ping",
        )


async def _current_times(client: RawClient) -> list[int]:
    """CurrentTime of a ReportSystemProperties reply and of a ping."""
    reply = await client.request({"Service": "ReportSystemProperties"})
    ping = await client.next_ping()
    return [reply["PropertyList"]["CurrentTime"], ping["CurrentTime"]]


# ---- Setup ----


async def test_setup_loads_every_zone(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Entities come from ListZones/ReportZoneProperties over TCP."""
    emulator = emulated_setup.emulator
    assert emulated_setup.states() == {0: STATE_ON, 1: STATE_OFF, 2: STATE_ON}
    state = hass.states.get(emulated_setup.entity_id(0))
    assert state is not None
    assert state.attributes[ATTR_BRIGHTNESS] == int(75 / 100 * 255)

    # The config entry probes with a Connector first, then the Hub connects.
    assert len(emulator.connections) == 2
    assert not emulator.connections[0].open
    hub_connection = emulator.connections[1].number
    services = [f.message["Service"] for f in emulator.requests(connection=hub_connection)]
    assert services.count("ListZones") == 2  # light and sensor platforms
    assert services.count("ReportZoneProperties") == 3
    assert "ReportSystemProperties" in services
    assert emulated_setup.hub is not None
    assert emulated_setup.hub.connected and emulated_setup.hub.authenticated


@pytest.mark.parametrize(
    "emulator_options", [{"key": bytes.fromhex(MOCK_KEY_HEX)}]
)
async def test_setup_with_password(
    hass: HomeAssistant, emulated: EmulatedIntegration
) -> None:
    """The Hello V1 challenge, the response and [OK] work with a key."""
    emulator = emulated.emulator
    assert emulator.auth == AUTH_CHALLENGE
    await emulated.async_setup(key_hex=MOCK_KEY_HEX)
    assert emulated.states() == {0: STATE_ON, 1: STATE_OFF, 2: STATE_ON}
    sent = [frame.raw for frame in emulator.sent if frame.connection == 2]
    assert sent[0] == GREETING
    assert AUTH_OK in sent
    pre_auth = [f.raw for f in emulator.received if f.phase == "pre-auth"]
    assert len(pre_auth) == 2  # one challenge response per connection
    assert all(len(raw) == 32 for raw in pre_auth)


@pytest.mark.parametrize(
    "emulator_options",
    [{"key": hash_password(b"other"), "auth_timeout": 0.05}],
)
async def test_wrong_password_is_rejected(lc7001: LC7001Emulator) -> None:
    """A wrong key gets [INVALID]; Connector.loop raises Authenticator.Error."""
    connector = Hub(
        "127.0.0.1",
        port=lc7001.port,
        key=bytes.fromhex(MOCK_KEY_HEX),
        loop_timeout=-1,
        read_timeout=1.0,
    )
    with pytest.raises(Hub.Error):
        await connector.loop()
    assert AUTH_INVALID in [frame.raw for frame in lc7001.sent]


# ---- Commands, broadcasts and the firmware's same-state rule ----


async def test_command_switches_lamp_and_broadcasts(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """SetZoneProperties: Success reply, RF sent, ZonePropertiesChanged."""
    emulator = emulated_setup.emulator
    start = asyncio.get_running_loop().time()
    await _call_light(hass, SERVICE_TURN_ON, emulated_setup.entity_id(1))
    assert asyncio.get_running_loop().time() - start < SCALED_COMMAND_TIMEOUT
    await emulated_setup.wait_states({1: STATE_ON})
    assert emulator.zones[1].power and emulator.zones[1].lamp_on
    assert emulator.rf(1, transmitted=True, power=True)

    # The reply has no ZID and no PropertyList; the change is broadcast.
    request = emulator.requests("SetZoneProperties", zid=1)[-1].message
    reply = next(
        f.message
        for f in emulator.sent
        if isinstance(f.message, dict) and f.message.get("ID") == request["ID"]
    )
    assert reply == {"ID": request["ID"], "Service": "SetZoneProperties", "Status": "Success"}
    broadcast = [
        f.message
        for f in emulator.sent
        if isinstance(f.message, dict)
        and f.message.get("Service") == "ZonePropertiesChanged"
    ]
    assert broadcast[-1]["ZID"] == 1
    assert broadcast[-1]["PropertyList"] == {"PowerLevel": 100, "Power": True}


async def test_same_state_command_is_dropped(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Off for a zone the hub believes off: Success, but no RF and no broadcast."""
    emulator = emulated_setup.emulator
    broadcasts_before = len(emulator.sent)
    await _call_light(hass, SERVICE_TURN_OFF, emulated_setup.entity_id(1))
    assert emulator.rf(1) == [emulator.rf_log[-1]]
    assert not emulator.rf_log[-1].transmitted
    assert not any(
        isinstance(f.message, dict) and f.message.get("Service") == "ZonePropertiesChanged"
        for f in emulator.sent[broadcasts_before:]
    )
    assert emulated_setup.state(1) == STATE_OFF


async def test_dimmer_level_command(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A brightness change on a dimmer that is on is transmitted."""
    emulator = emulated_setup.emulator
    await _call_light(
        hass, SERVICE_TURN_ON, emulated_setup.entity_id(0), brightness=255
    )
    await emulated_setup.wait_until(lambda: emulator.zones[0].power_level == 100)
    assert emulator.zones[0].lamp_level == 100
    assert emulator.rf(0, transmitted=True, power_level=100)


async def test_wall_switch_broadcast(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A ZonePropertiesChanged broadcast updates the entity."""
    await emulated_setup.emulator.wall_switch(2, False)
    await emulated_setup.wait_states({2: STATE_OFF})


async def test_diagnostic_broadcasts_reach_sensors(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """BroadcastMemory and BroadcastDiagnostics feed the hub sensors."""
    emulator = emulated_setup.emulator
    await emulator.minute()
    free = "sensor.whole_house_lighting_controller_free_memory"
    clients = "sensor.whole_house_lighting_controller_connected_clients"
    firmware = "sensor.whole_house_lighting_controller_firmware_version"
    await emulated_setup.wait_until(
        lambda: all(
            (state := hass.states.get(entity_id)) is not None
            and state.state not in (STATE_UNAVAILABLE, "unknown")
            for entity_id in (free, clients, firmware)
        )
    )
    assert hass.states.get(free).state == str(emulator.free_memory)
    assert hass.states.get(clients).state == "1"
    assert hass.states.get(firmware).state == emulator.firmware_version


async def test_debug_broadcast_shape(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """broadcastDebug has no Service: the Hub emits it only as ID:0."""
    hub = emulated_setup.hub
    assert hub is not None
    received: list[dict] = []

    async def on_broadcast(message: dict) -> None:
        if "Context" in message:
            received.append(message)

    hub.on(hub.EVENT_BROADCAST, on_broadcast)
    sent = await emulated_setup.emulator.broadcast_debug(3)
    await emulated_setup.wait_until(lambda: received)
    assert received == [sent]
    assert received[0]["Context"] == "000000Debug Watchdog:"
    assert received[0]["DebugStr"] == "Task has stalled - REBOOT"
    assert "Service" not in received[0]
    hub.off(hub.EVENT_BROADCAST, on_broadcast)


# ---- Connection controls (passing controls for the claim tests) ----


async def test_drop_and_reconnect_recovers(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """After a drop the Hub reconnects at once and refreshes every zone."""
    emulator = emulated_setup.emulator
    await emulator.drop()
    conn = await emulator.wait_authenticated(3)
    await emulated_setup.wait_hub_event("authenticated", 2)
    # Slow on a574b66 (F1): wait for the whole refresh.
    await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, count=3, timeout=5.0
    )
    await emulated_setup.wait_states({0: STATE_ON, 1: STATE_OFF, 2: STATE_ON})
    assert emulated_setup.hub.connected


async def test_offline_then_online(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Offline refuses connections (backoff); entities are unavailable."""
    emulator = emulated_setup.emulator
    async with emulator.offline():
        await emulated_setup.wait_hub_event("disconnected", 1)
        await emulated_setup.wait_states(
            {0: STATE_UNAVAILABLE, 1: STATE_UNAVAILABLE, 2: STATE_UNAVAILABLE}
        )
        assert not emulated_setup.hub.connected
        await asyncio.sleep(0.15)  # several refused attempts
    assert len(emulator.connections) == 2  # refused attempts are not accepted
    conn = await emulator.wait_authenticated(3)
    await emulated_setup.wait_hub_event("authenticated", 2)
    await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, count=3, timeout=5.0
    )
    await emulated_setup.wait_states({0: STATE_ON, 1: STATE_OFF, 2: STATE_ON})


async def test_reboot_resets_hub_table_not_lamps(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A reboot: every zone off at 100 for the hub, lamps unchanged."""
    emulator = emulated_setup.emulator
    await emulator.minute()
    assert emulator.msg_seqno == 2  # memory and diagnostics share Seqno
    first_time = emulator.first_system_time
    assert first_time > 0
    boot = emulator.boot_count

    await emulator.reboot()

    assert emulator.boot_count == boot + 1
    assert emulator.msg_seqno == 0
    assert all(
        not zone.power and zone.power_level == 100
        for zone in emulator.zones.values()
    )
    assert emulator.zones[0].lamp_on and emulator.zones[0].lamp_level == 75
    assert emulator.zones[2].lamp_on
    assert emulator.first_system_time > first_time
    assert emulator.memory_message()["Seqno"] == 1
    assert emulator.diagnostics_message()["Seqno"] == 2

    # After the reconnection the hub reports every zone off.
    conn = await emulator.wait_authenticated(3)
    await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, count=3, timeout=5.0
    )
    reports = [
        frame.message
        for frame in emulator.sent
        if frame.connection == conn.number
        and isinstance(frame.message, dict)
        and frame.message.get("Service") == "ReportZoneProperties"
    ]
    assert [r["PropertyList"]["Power"] for r in reports] == [False, False, False]
    assert [r["PropertyList"]["PowerLevel"] for r in reports] == [100, 100, 100]


@pytest.mark.parametrize("emulator_options", [{"internet": False}])
async def test_reboot_without_internet_keeps_first_system_time_zero(
    lc7001: LC7001Emulator,
) -> None:
    """firstSystemTime stays 0 until a time sync (Sources/Event_Task.c:1047-1051)."""
    assert lc7001.diagnostics_message()["firstSystemTime"] == 0
    await lc7001.reboot(internet=True)
    assert lc7001.diagnostics_message()["firstSystemTime"] > 0


async def test_silent_hub_triggers_read_timeout(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """With no pings the Hub gives up after its read timeout and reconnects.

    The Hub reconnects at once, while the hub is still silent: that
    connection gets its greeting when the hub talks again.
    """
    emulator = emulated_setup.emulator
    emulator.silent = True
    await emulated_setup.wait_hub_event("disconnected", 1, timeout=3.0)
    await emulator.wait_connection(3)
    await asyncio.sleep(0.05)
    assert emulated_setup.event_count("authenticated") == 1
    emulator.silent = False
    await emulated_setup.wait_hub_event("authenticated", 2, timeout=3.0)
    await emulated_setup.wait_states({0: STATE_ON, 1: STATE_OFF, 2: STATE_ON})


async def test_frames_are_null_terminated_json(lc7001: LC7001Emulator) -> None:
    """Raw socket check of the greeting and a reply."""
    reader, writer = await asyncio.open_connection("127.0.0.1", lc7001.port)
    try:
        greeting = await asyncio.wait_for(reader.readuntil(b"\x00"), 1.0)
        # The MAC JSON has no NUL: it arrives glued to the first ping.
        assert greeting.startswith(b'{"MAC":"001122334455"}{')
        writer.write(json.dumps({"ID": 7, "Service": "ListZones"}).encode() + b"\x00")
        await writer.drain()
        while True:
            frame = json.loads((await asyncio.wait_for(reader.readuntil(b"\x00"), 1.0))[:-1])
            if frame.get("ID") == 7:
                break
        assert frame == {
            "ID": 7,
            "Service": "ListZones",
            "ZoneList": [{"ZID": 0}, {"ZID": 1}, {"ZID": 2}],
            "Status": "Success",
        }
    finally:
        writer.close()
        await writer.wait_closed()


# ---- Clock, time sync and firstSystemTime ----

# West of UTC: a sign error in the clock model shows as 3 hours.
TZ = -3 * 3600


@pytest.mark.parametrize(
    "emulator_options", [{"internet": False, "effective_time_zone": TZ}]
)
async def test_clock_is_seeded_at_every_boot(lc7001: LC7001Emulator) -> None:
    """Unsynced: CurrentTime = 1429810320 + uptime - EffectiveTimeZone."""
    base = DEFAULT_SYSTEM_TIME - TZ
    async with RawClient(lc7001) as client:
        reply = await client.request({"Service": "ReportSystemProperties"})
        assert reply["PropertyList"]["EffectiveTimeZone"] == TZ
        lc7001.advance(1000)
        times = await _current_times(client)
    uptime = int(lc7001.uptime())
    assert uptime >= 1000
    assert all(base + 1000 <= value <= base + uptime for value in times), times
    assert all(value < VALID_TIME_MIN for value in times)

    # The boot is when the hub comes back; EffectiveTimeZone is in flash.
    await lc7001.reboot(downtime=0.2)
    assert lc7001.uptime() < 0.2
    async with RawClient(lc7001) as client:
        reply = await client.request({"Service": "ReportSystemProperties"})
        assert reply["PropertyList"]["EffectiveTimeZone"] == TZ
        times = await _current_times(client)
    assert all(base <= value <= base + 2 for value in times), times


@pytest.mark.parametrize("emulator_options", [{"effective_time_zone": TZ}])
async def test_boot_sync_with_internet_gives_utc(lc7001: LC7001Emulator) -> None:
    """With internet the boot sync sets the clock: every CurrentTime is UTC."""
    async with RawClient(lc7001) as client:
        times = await _current_times(client)
        await lc7001.broadcast_diagnostics()
        diagnostics = await client.wait(
            lambda: client.messages("BroadcastDiagnostics")
        )
    now = time.time()
    for value in [*times, diagnostics[0]["CurrentTime"]]:
        assert now - 2 <= value <= now + 1, value
    # UTC seconds of the boot sync, not local time.
    assert now - 5 <= diagnostics[0]["firstSystemTime"] <= now + 1


@pytest.mark.parametrize(
    "emulator_options", [{"internet": False, "effective_time_zone": TZ}]
)
async def test_minute_syncs_once_the_internet_is_back(
    lc7001: LC7001Emulator,
) -> None:
    """Without internet the clock stays seeded; the next tick after it syncs."""
    async with RawClient(lc7001) as client:
        await lc7001.minute()
        diagnostics = await client.wait(
            lambda: client.messages("BroadcastDiagnostics")
        )
        assert diagnostics[-1]["firstSystemTime"] == 0
        assert diagnostics[-1]["CurrentTime"] < VALID_TIME_MIN

        lc7001.internet = True
        await lc7001.minute()
        diagnostics = await client.wait(
            lambda: (found := client.messages("BroadcastDiagnostics"))[1:] and found
        )
        now = time.time()
        assert now - 2 <= diagnostics[-1]["CurrentTime"] <= now + 1
        assert now - 2 <= diagnostics[-1]["firstSystemTime"] <= now + 1
        times = await _current_times(client)
    assert all(now - 2 <= value <= now + 2 for value in times), times


@pytest.mark.parametrize("emulator_options", [{"effective_time_zone": TZ}])
async def test_first_system_time_is_set_once_per_boot(
    lc7001: LC7001Emulator,
) -> None:
    """Set by the first sync of a boot only; 0 again after a reboot."""

    async def first_system_time(client: RawClient) -> int:
        count = len(client.messages("BroadcastDiagnostics"))
        await lc7001.broadcast_diagnostics()
        frames = await client.wait(
            lambda: (found := client.messages("BroadcastDiagnostics"))[count:]
            and found
        )
        return frames[-1]["firstSystemTime"]

    async with RawClient(lc7001) as client:
        first = await first_system_time(client)
        assert first > 0
        # A later sync (the daily one, or after an outage) changes nothing.
        lc7001.advance(3600)
        assert lc7001.sync()
        assert await first_system_time(client) == first

    # Each boot's value is later, even for reboots in the same second.
    seen = [first]
    for _ in range(2):
        await lc7001.reboot()
        async with RawClient(lc7001) as client:
            seen.append(await first_system_time(client))
        assert seen[-1] > seen[-2]

    # A synced boot, then a boot without internet: the clock is seeded again.
    async with RawClient(lc7001) as client:
        assert all(value >= VALID_TIME_MIN for value in await _current_times(client))
    await lc7001.reboot(internet=False)
    async with RawClient(lc7001) as client:
        assert all(value < VALID_TIME_MIN for value in await _current_times(client))
        assert await first_system_time(client) == 0
        lc7001.internet = True
        assert lc7001.sync()
        later = await first_system_time(client)
    assert later > seen[-1]


# ---- Memory counters and the shared Seqno ----


async def _broadcast_and_read(
    client: RawClient, broadcast: Callable[[], Any], service: str | None
) -> dict[str, Any]:
    """Run one broadcast of the emulator; return the frame the client read."""
    count = len(client.frames)
    sent = await broadcast()
    return await client.wait(
        lambda: next((f for f in client.frames[count:] if f == sent), None),
        f"{service} frame",
    )


async def test_memory_counters_grow_and_restart_at_boot(
    lc7001: LC7001Emulator,
) -> None:
    """Malloc_Count:/Free_Count: only grow within a boot; 0 again at boot."""
    async with RawClient(lc7001) as client:
        first = await _broadcast_and_read(
            client, lc7001.broadcast_memory, "BroadcastMemory"
        )
        await client.request({"Service": "ListZones"})
        second = await _broadcast_and_read(
            client, lc7001.broadcast_memory, "BroadcastMemory"
        )
    for key in ("Malloc_Count:", "Free_Count:"):
        assert second[key] > first[key] > 0

    # A long uptime, then a reboot: both start again from 0.
    lc7001.malloc_count = lc7001.free_count = 10**9
    await lc7001.reboot()
    async with RawClient(lc7001) as client:
        after = await _broadcast_and_read(
            client, lc7001.broadcast_memory, "BroadcastMemory"
        )
    for key in ("Malloc_Count:", "Free_Count:"):
        assert 0 < after[key] < 10_000


async def test_memory_counters_are_32_bit(lc7001: LC7001Emulator) -> None:
    """The counters are unsigned 32-bit: past 2**32 - 1 they wrap to 0."""
    lc7001.malloc_count = lc7001.free_count = 2**32 - 1
    async with RawClient(lc7001) as client:
        frame = await _broadcast_and_read(
            client, lc7001.broadcast_memory, "BroadcastMemory"
        )
    for key in ("Malloc_Count:", "Free_Count:"):
        assert 0 <= frame[key] < 10_000


async def test_seqno_is_one_global_wrapping_counter(lc7001: LC7001Emulator) -> None:
    """Debug, memory and diagnostics frames share one uint16 Seqno.

    It advances without a client too, and 65535 is followed by 0.
    """
    lc7001.msg_seqno = 0xFFFF - 1
    async with RawClient(lc7001) as client:
        frames = [
            await _broadcast_and_read(client, lc7001.broadcast_memory, "memory"),
            await _broadcast_and_read(
                client, lc7001.broadcast_diagnostics, "diagnostics"
            ),
            await _broadcast_and_read(
                client, lambda: lc7001.broadcast_debug(3), "debug"
            ),
        ]
        assert [frame["Seqno"] for frame in frames] == [0xFFFF, 0, 1]
        pings = [f for f in client.frames if f.get("Service") == "ping"]
        assert pings and all("Seqno" not in ping for ping in pings)
    await lc7001.wait_for(lambda: lc7001.current is None, what="client closed")
    await lc7001.minute()  # nobody connected: two numbers are used anyway
    async with RawClient(lc7001) as client:
        frame = await _broadcast_and_read(client, lc7001.broadcast_memory, "memory")
    assert frame["Seqno"] == 4


# ---- The minute tick ----


async def test_minute_sends_time_memory_then_diagnostics(
    lc7001: LC7001Emulator,
) -> None:
    """SystemPropertiesChanged, BroadcastMemory, BroadcastDiagnostics.

    Nothing but pings reaches a client before the minute tick.
    """
    async with RawClient(lc7001) as client:
        await client.next_ping()
        await client.next_ping()
        assert client.messages() == []
        await lc7001.minute()
        frames = await client.wait(
            lambda: len(found := client.messages()) >= 3 and found
        )
    assert [frame["Service"] for frame in frames] == [
        "SystemPropertiesChanged",
        "BroadcastMemory",
        "BroadcastDiagnostics",
    ]
    time_change = frames[0]
    assert set(time_change) == {"ID", "Service", "PropertyList", "Status"}
    assert list(time_change["PropertyList"]) == ["CurrentTime"]
    assert "Seqno" not in time_change
    assert frames[2]["Seqno"] == frames[1]["Seqno"] + 1
    assert abs(time_change["PropertyList"]["CurrentTime"] - time.time()) <= 2


# ---- Zone reports, boot defaults and same-state commands ----


async def _set_zone(
    client: RawClient, zid: int, **properties: Any
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """SetZoneProperties: its reply and the other frames it caused.

    A ListZones request after it is the barrier: the hub handles one
    request at a time per connection, so whatever the command broadcasts
    is sent before the barrier's reply.
    """
    start = len(client.frames)
    request_id = await client.send(
        {"Service": "SetZoneProperties", "ZID": zid, "PropertyList": properties}
    )
    barrier = await client.request({"Service": "ListZones"})
    frames = [
        frame
        for frame in client.frames[start:]
        if frame.get("Service") != "ping" and frame is not barrier
    ]
    reply = next(frame for frame in frames if frame.get("ID") == request_id)
    return reply, [frame for frame in frames if frame is not reply]


def _zone_changed(zid: int, power: bool, power_level: int) -> dict[str, Any]:
    """The RF task's ZonePropertiesChanged (Sources/RFM100_Tasks.c:2766-2780)."""
    return {
        "ZID": zid,
        "PropertyList": {"PowerLevel": power_level, "Power": power},
        "ID": 0,
        "Service": "ZonePropertiesChanged",
        "Status": "Success",
    }


async def test_zone_report_keys_and_error_reply(lc7001: LC7001Emulator) -> None:
    """Name, DeviceType, PowerLevel, Power (no RampRate); errors have no ZID."""
    async with RawClient(lc7001) as client:
        reply = await client.request({"Service": "ReportZoneProperties", "ZID": 0})
        error = await client.request({"Service": "ReportZoneProperties", "ZID": 9})
    assert reply == {
        "ID": reply["ID"],
        "Service": "ReportZoneProperties",
        "ZID": 0,
        "PropertyList": {
            "Name": "Living Room",
            "DeviceType": "Dimmer",
            "PowerLevel": 75,
            "Power": True,
        },
        "Status": "Success",
    }
    assert list(reply["PropertyList"]) == [
        "Name",
        "DeviceType",
        "PowerLevel",
        "Power",
    ]
    assert error["Status"] == "Error"
    assert error["Service"] == "ReportZoneProperties"
    assert set(error) == {"ID", "Service", "Status", "ErrorText", "ErrorCode"}


async def test_boot_defaults_every_zone_off_at_100(lc7001: LC7001Emulator) -> None:
    """After a boot every zone reports Power false, PowerLevel 100.

    The lamps stay as they are; RampRate is in flash and survives.
    """
    async with RawClient(lc7001) as client:
        await _set_zone(client, 0, RampRate=20)
    assert lc7001.zones[0].ramp_rate == 20
    await lc7001.reboot()
    async with RawClient(lc7001) as client:
        reports = [
            await client.request({"Service": "ReportZoneProperties", "ZID": zid})
            for zid in sorted(lc7001.zones)
        ]
    states = [
        (report["PropertyList"]["Power"], report["PropertyList"]["PowerLevel"])
        for report in reports
    ]
    assert states == [(False, 100)] * 3
    assert [(z.lamp_on, z.lamp_level) for z in lc7001.zones.values()] == [
        (True, 75),
        (False, 100),
        (True, 100),
    ]
    assert lc7001.zones[0].ramp_rate == 20


async def test_same_state_command_after_reboot_leaves_the_lamp_on(
    lc7001: LC7001Emulator,
) -> None:
    """W2: off to a zone the hub believes off is dropped, yet Success.

    No RF and no broadcast; the lamp stays on. On transmits and makes the
    hub believe on; a later off really turns the lamp off.
    """
    await lc7001.reboot()
    porch = lc7001.zones[2]
    async with RawClient(lc7001) as client:
        reply, frames = await _set_zone(client, 2, Power=False)
        assert reply == {
            "ID": reply["ID"],
            "Service": "SetZoneProperties",
            "Status": "Success",
        }
        assert frames == []
        assert not lc7001.rf_log[-1].transmitted
        assert porch.lamp_on and not porch.power

        reply, frames = await _set_zone(client, 2, Power=True)
        assert reply["Status"] == "Success"
        assert frames == [_zone_changed(2, True, 100)]
        assert lc7001.rf_log[-1].transmitted
        assert porch.lamp_on and porch.power

        reply, frames = await _set_zone(client, 2, Power=False)
        assert frames == [_zone_changed(2, False, 100)]
        assert not porch.lamp_on and not porch.power


async def test_same_state_rules_of_a_dimmer(lc7001: LC7001Emulator) -> None:
    """Both on at the same level: dropped. Both off at another level: stored.

    Sources/RFM100_Tasks.c:2712-2749: on at the same level sends no RF and no
    broadcast; off with a new level sends no RF but stores the level and
    broadcasts it with Power false.
    """
    living = lc7001.zones[0]
    async with RawClient(lc7001) as client:
        reply, frames = await _set_zone(client, 0, Power=True, PowerLevel=75)
        assert reply["Status"] == "Success"
        assert frames == []
        assert not lc7001.rf_log[-1].transmitted

        _reply, frames = await _set_zone(client, 0, Power=False)
        assert frames == [_zone_changed(0, False, 75)]
        assert not living.lamp_on

        _reply, frames = await _set_zone(client, 0, PowerLevel=40)
        assert frames == [_zone_changed(0, False, 40)]
        assert not lc7001.rf_log[-1].transmitted
        assert not living.lamp_on and living.lamp_level == 75
        report = await client.request({"Service": "ReportZoneProperties", "ZID": 0})
    assert report["PropertyList"]["PowerLevel"] == 40
    assert report["PropertyList"]["Power"] is False


# ---- Debug frames ----

DEBUG_KEYS = ["ID", "Context", "DebugStr", "CurrentTime", "uSec", "Seqno", "Number"]


def _debug_frames(client: RawClient) -> list[dict[str, Any]]:
    return [frame for frame in client.frames if "Context" in frame]


async def test_debug_frames_of_the_watchdog_and_restarts(
    lc7001: LC7001Emulator,
) -> None:
    """broadcastDebug frames: ID 0, Context, DebugStr, ... Number; no Service."""
    async with RawClient(lc7001) as client:
        sent = [
            await lc7001.broadcast_watchdog_reboot(TASK_ELIOT_REST),
            await lc7001.broadcast_task_counters_normal(),
            await lc7001.broadcast_system_restart(400),
            await lc7001.broadcast_forced_restart(),
        ]
        frames = await client.wait(
            lambda: len(found := _debug_frames(client)) == 4 and found
        )
    assert frames == sent
    assert all(list(frame) == DEBUG_KEYS for frame in frames)
    assert [(f["Context"], f["DebugStr"], f["Number"]) for f in frames] == [
        ("000000Debug Watchdog:", "Task has stalled - REBOOT", 16),
        ("000001Debug Watchdog:", "All task counters are normal", 0),
        ("000002Debug Socket_Task", "SYSTEM RESTART", 400),
        (
            "000003Debug restartSystemTimer failed - Forcing restart...",
            "null-string",
            0,
        ),
    ]
    now = time.time()
    assert all(now - 2 <= frame["CurrentTime"] <= now + 1 for frame in frames)


@pytest.mark.parametrize(
    ("kind", "texts"),
    [
        (ANNOUNCE_WATCHDOG, ["Task has stalled - REBOOT"]),
        (ANNOUNCE_SYSTEM_RESTART, ["SYSTEM RESTART"] * 3),
        (
            ANNOUNCE_FIRMWARE_INSTALL,
            [
                "Entering InstallFirmwareToFlash()",
                "InstallFirmwareToFlash() returned code",
                *["SYSTEM RESTART"] * 3,
            ],
        ),
        (
            ANNOUNCE_FORCED_RESTART,
            [
                "Entering InstallFirmwareToFlash()",
                "InstallFirmwareToFlash() returned code",
                "null-string",
            ],
        ),
    ],
)
async def test_reboot_announces_the_restart(
    lc7001: LC7001Emulator, kind: str, texts: list[str]
) -> None:
    """The frames come before the connection ends; the count restarts at boot."""
    async with RawClient(lc7001) as client:
        await lc7001.reboot(announce=kind)
        frames = await client.wait(
            lambda: len(found := _debug_frames(client)) >= len(texts) and found
        )
        assert [frame["DebugStr"] for frame in frames] == texts
        assert frames[0]["Context"].startswith("000000Debug")
    async with RawClient(lc7001) as client:
        frame = await _broadcast_and_read(
            client, lc7001.broadcast_task_counters_normal, "debug"
        )
    assert frame["Context"] == "000000Debug Watchdog:"


# ---- TriggerRampAllCommand ----


async def _ramp_all(
    client: RawClient, level: Any
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """TriggerRampAllCommand: its reply and the frames read before it."""
    start = len(client.frames)
    request_id = await client.send(
        {"Service": "TriggerRampAllCommand", "PowerLevel": level}
    )
    reply = await client.wait(
        lambda: next(
            (f for f in client.frames[start:] if f.get("ID") == request_id), None
        )
    )
    index = client.frames.index(reply)
    before = [f for f in client.frames[start:index] if f.get("Service") != "ping"]
    return reply, before


def _ramp_all_frame(zid: int, power: bool, power_level: int) -> dict[str, Any]:
    """HandleTargetValueAll()'s frame, in its key order."""
    return {
        "ID": 0,
        "Service": "ZonePropertiesChanged",
        "ZID": zid,
        "PropertyList": {"PowerLevel": power_level, "Power": power},
        "Status": "Success",
    }


async def test_ramp_all_broadcasts_every_zone_before_its_reply(
    lc7001: LC7001Emulator,
) -> None:
    """One frame per zone with Power and PowerLevel, then the reply.

    A switch is on above 49; a dimmer is on above 0 and keeps its level
    unless the level is 100. Every lamp follows the multicast.
    """
    steps = [
        (0, [(0, False, 75), (1, False, 100), (2, False, 100)]),
        (30, [(0, True, 75), (1, False, 100), (2, False, 100)]),
        (50, [(0, True, 75), (1, True, 100), (2, True, 100)]),
        (100, [(0, True, 100), (1, True, 100), (2, True, 100)]),
    ]
    async with RawClient(lc7001) as client:
        for level, expected in steps:
            reply, before = await _ramp_all(client, level)
            assert reply["Status"] == "Success"
            assert before == [_ramp_all_frame(*zone) for zone in expected], level
            keys = list(_ramp_all_frame(0, True, 1))
            assert all(list(frame) == keys for frame in before)
            lamps = [(z.zid, z.lamp_on, z.lamp_level) for z in lc7001.zones.values()]
            assert lamps == expected
        reply, before = await _ramp_all(client, 101)
    assert reply["Status"] == "Error"
    assert before == []


# ---- Broadcast and reply order ----


@pytest.mark.parametrize(
    ("emulator_options", "rf_delay", "expected"),
    [
        ({}, 0.0, ["rf", "reply", "echo"]),
        ({"broadcast_before_reply": False}, 0.0, ["reply", "echo", "rf"]),
        ({}, 0.05, ["reply", "echo", "rf"]),
    ],
)
async def test_rf_broadcast_and_reply_order(
    lc7001: LC7001Emulator, rf_delay: float, expected: list[str]
) -> None:
    """By default the RF task's broadcast precedes the reply.

    The handler's echo (here for RampRate, without Power) always follows
    the reply. With the option off, or the RF task busy, the reply is
    first.
    """
    lc7001.rf_broadcast_delay = rf_delay
    async with RawClient(lc7001) as client:
        reply, frames = await _set_zone(client, 0, Power=False, RampRate=30)
        index = client.frames.index(reply)
        order = sorted(
            [("reply", index)]
            + [
                (
                    "rf" if "Power" in frame["PropertyList"] else "echo",
                    client.frames.index(frame),
                )
                for frame in frames
            ],
            key=lambda item: item[1],
        )
    assert [name for name, _index in order] == expected
    echo = next(frame for frame in frames if "Power" not in frame["PropertyList"])
    assert echo == {
        "ID": 0,
        "Service": "ZonePropertiesChanged",
        "ZID": 0,
        "PropertyList": {"RampRate": 30},
        "Status": "Success",
    }
    assert _zone_changed(0, False, 75) in frames


# ---- BroadcastDiagnostics fields ----

OTHER_MCUID = "0012ABCD 00000001 00000002 00000003"


@pytest.mark.parametrize("emulator_options", [{"mcuid": OTHER_MCUID}])
async def test_diagnostics_fields(lc7001: LC7001Emulator) -> None:
    """MCUID, and error counters only when nonzero, before the heartbeat."""
    lc7001.diagnostic_counters = {"no_json_msg_slot:": 2, "rfm100MsgAllocErr:": 5}
    async with RawClient(lc7001) as client:
        frame = await _broadcast_and_read(
            client, lc7001.broadcast_diagnostics, "diagnostics"
        )
    assert frame["MCUID"] == OTHER_MCUID
    assert list(frame) == [
        "ID",
        "Service",
        "FirmwareVersion",
        "firstSystemTime",
        "MACAddress",
        "MCUID",
        "connectionSequenceNum",
        "FirstTimeRecorded",
        "AuthExempt",
        "rfm100MsgAllocErr:",
        "no_json_msg_slot:",
        "task_heartbeat_bitmask:",
        "CurrentTime",
        "uSec",
        "Seqno",
        "Status",
    ]
    assert frame["rfm100MsgAllocErr:"] == 5
    assert "socketMonMsgAllocErr:" not in frame  # 0: absent

    await lc7001.reboot()
    async with RawClient(lc7001) as client:
        frame = await _broadcast_and_read(
            client, lc7001.broadcast_diagnostics, "diagnostics"
        )
    assert frame["MCUID"] == OTHER_MCUID
    assert "rfm100MsgAllocErr:" not in frame and "no_json_msg_slot:" not in frame
