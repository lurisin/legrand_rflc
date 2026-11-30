"""Shared test fixtures for the Legrand RFLC integration."""

from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from typing import Any, Final
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_AUTHENTICATION,
    CONF_HOST,
    CONF_MAC,
    CONF_PORT,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.legrand_rflc import diagnostics as diagnostics_module
from custom_components.legrand_rflc import light as light_module
from custom_components.legrand_rflc import reconcile as reconcile_module
from custom_components.legrand_rflc import services as services_module
from custom_components.legrand_rflc.const import (
    COMMAND_TIMEOUT,
    DOMAIN,
    LegrandRFLCData,
)
from custom_components.legrand_rflc.hub import (
    Authenticator,
    Composer,
    Connector,
    Hub,
    NotConnectedError,
    Receiver,
)

from .lc7001_emulator import (
    DIMMER,
    HOST as EMULATED_HOST,
    SWITCH,
    EmulatedZone,
    EmulatorTimeout,
    LC7001Emulator,
)

INIT_PATCH: Final = "custom_components.legrand_rflc"

# Give a MockHub response attribute this value to make the hub never reply.
NO_REPLY: Final = object()

MOCK_HOST: Final = "192.168.1.100"
MOCK_MAC: Final = "001122334455"
MOCK_KEY_HEX: Final = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the custom integration in every test."""


class MockHub:
    """Mock Hub with real event emitting for testing.

    It keeps the contract of the real Hub (hub.py) that the integration
    relies on:

    * handle_send() and send() raise NotConnectedError when not connected;
      handle_send() registers nothing then, and otherwise returns cancel();
    * replies are firmware shaped (ID, Service, Status, fields) and go
      through receive(): first the reply handler of their ID, then
      "Service:<service>" and, when they carry a ZID, "Service:<service>:<zid>";
    * disconnect() drops the pending reply handlers, without calling them,
      before EVENT_DISCONNECTED.

    Unlike the real Hub, a reply is received before handle_send() returns.
    """

    # Mirror real event constants.
    EVENT_CONNECTED: Final = Connector.EVENT_CONNECTED
    EVENT_DISCONNECTED: Final = Connector.EVENT_DISCONNECTED
    EVENT_AUTHENTICATED: Final = Authenticator.EVENT_AUTHENTICATED
    EVENT_UNAUTHENTICATED: Final = Authenticator.EVENT_UNAUTHENTICATED
    EVENT_ZONE_ADDED: Final = f"{Receiver.SERVICE}:ZoneAdded"
    EVENT_ZONE_DELETED: Final = f"{Receiver.SERVICE}:ZoneDeleted"
    EVENT_ZONE_PROPERTIES_CHANGED: Final = (
        f"{Receiver.SERVICE}:ZonePropertiesChanged"
    )

    # Mirror composer key constants.
    SERVICE: Final = Composer.SERVICE
    ZID: Final = Composer.ZID
    ZONE_LIST: Final = Composer.ZONE_LIST
    PROPERTY_LIST: Final = Composer.PROPERTY_LIST
    NAME: Final = Composer.NAME
    POWER: Final = Composer.POWER
    POWER_LEVEL: Final = Composer.POWER_LEVEL
    RAMP_RATE: Final = Composer.RAMP_RATE
    DEVICE_TYPE: Final = Composer.DEVICE_TYPE
    DIMMER: Final = Composer.DIMMER
    SWITCH: Final = Composer.SWITCH

    StatusError = Receiver.StatusError

    def __init__(
        self,
        host: str = MOCK_HOST,
        zones: list[dict[str, Any]] | None = None,
    ) -> None:
        self._host = host
        self._connected = True
        self._authenticated = True
        # Copied: the mock changes zone properties like the real hub does.
        self._zones: list[dict[str, Any]] = copy.deepcopy(zones or [])
        self._handlers: dict[str, list[Any]] = {}
        self._set_zone_response: Any = None
        self._ramp_all_response: Any = None
        # ID of the last message sent, and the reply handlers by ID.
        self._last_id = 0
        self._reply_handlers: dict[int, Any] = {}
        # Every message passed to handle_send, in order.
        self.sent: list[dict[str, Any]] = []
        # Every message passed to send, in order.
        self.sent_plain: list[dict[str, Any]] = []
        # Set once loop() has emitted its events and their handlers are done.
        self.ready = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        """Mirror any other constant of the real Hub."""
        if name.isupper():
            return getattr(Hub, name)
        raise AttributeError(name)

    def host(self) -> str:
        return self._host

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = value

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    @authenticated.setter
    def authenticated(self, value: bool) -> None:
        self._authenticated = value

    # --- Event emitter ---

    def on(self, name: str, handler: Any) -> MockHub:
        self._handlers.setdefault(name, []).append(handler)
        return self

    def off(self, name: str, handler: Any) -> MockHub:
        if name not in self._handlers:
            raise ValueError(name)
        self._handlers[name].remove(handler)
        if not self._handlers[name]:
            del self._handlers[name]
        return self

    def once(self, name: str, handler: Any) -> MockHub:
        async def wrapper(*args: Any) -> None:
            self.off(name, wrapper)
            await handler(*args)

        self.on(name, wrapper)
        return self

    async def emit(self, name: str, *event: Any) -> None:
        if name in self._handlers:
            for handler in list(self._handlers[name]):
                await handler(*event)

    # --- Hub lifecycle ---

    async def cancel(self) -> None:
        pass

    async def disconnect(self) -> None:
        """What Connector.loop does when a session ends."""
        self._connected = False
        self._authenticated = False
        self._reply_handlers.clear()
        await self.emit(self.EVENT_DISCONNECTED)

    async def loop(self) -> str:
        # A real hub needs network round trips before it authenticates, so the
        # config entry is loaded by then. Home Assistant starts tasks eagerly:
        # yield once to get the same order of events here.
        await asyncio.sleep(0)
        self._connected = True
        self._authenticated = True
        await self.emit(self.EVENT_CONNECTED)
        await self.emit(self.EVENT_AUTHENTICATED, self._host)
        self.ready.set()
        return self._host

    # --- Compose helpers ---

    def compose_list_zones(self) -> dict[str, Any]:
        return {self.SERVICE: "ListZones"}

    def compose_report_zone_properties(self, zid: int) -> dict[str, Any]:
        return {self.SERVICE: "ReportZoneProperties", self.ZID: zid}

    def compose_set_zone_properties(
        self, zid: int, **kwargs: Any
    ) -> dict[str, Any]:
        return {self.SERVICE: "SetZoneProperties", self.ZID: zid, **kwargs}

    def compose_report_system_properties(self) -> dict[str, Any]:
        return {self.SERVICE: "ReportSystemProperties"}

    def compose_trigger_ramp_all(self, power_level: int) -> dict[str, Any]:
        return {
            self.SERVICE: "TriggerRampAllCommand",
            self.POWER_LEVEL: power_level,
        }

    async def _ramp_all(self, level: int) -> None:
        """Do what the LC7001 firmware does in HandleTargetValueAll().

        Update every zone, then broadcast one ZonePropertiesChanged per zone.
        """
        for zone in self._zones:
            properties = zone["properties"]
            if properties[self.DEVICE_TYPE] == self.SWITCH:
                # A switch is on when the level is above 49.
                properties[self.POWER] = level > 49
            else:
                properties[self.POWER] = level > 0
                # A dimmer keeps its stored level unless the level is 100.
                if level == 100:
                    properties[self.POWER_LEVEL] = level
            changed = {self.POWER: properties[self.POWER]}
            if self.POWER_LEVEL in properties:
                changed[self.POWER_LEVEL] = properties[self.POWER_LEVEL]
            await self.emit(
                f"{self.EVENT_ZONE_PROPERTIES_CHANGED}:{zone['zid']}",
                {
                    "ID": 0,
                    self.SERVICE: "ZonePropertiesChanged",
                    self.ZID: zone["zid"],
                    self.PROPERTY_LIST: changed,
                    "Status": "Success",
                },
            )

    # --- Simulated request/response ---

    def pending_replies(self) -> list[int]:
        """IDs whose reply handler is still registered."""
        return sorted(self._reply_handlers)

    async def receive(self, message: dict[str, Any]) -> None:
        """Do what Emitter.receive does with a message from the hub."""
        handler = self._reply_handlers.pop(message.get("ID", 0), None)
        if handler is not None:
            await handler(message)
        service = message.get(self.SERVICE)
        if service is not None:
            await self.emit(f"{self.SERVICE}:{service}", message)
            if self.ZID in message:
                await self.emit(
                    f"{self.SERVICE}:{service}:{message[self.ZID]}", message
                )

    def _next_id(self) -> int:
        if not self._connected:
            raise NotConnectedError("not connected to the hub")
        self._last_id += 1
        return self._last_id

    async def handle_send(
        self, handler: Any, message: dict[str, Any]
    ) -> Callable[[], None]:
        _id = self._next_id()
        self._reply_handlers[_id] = handler
        self.sent.append(message)

        def cancel() -> None:
            self._reply_handlers.pop(_id, None)

        await self._respond(_id, message)
        return cancel

    async def send(self, message: dict[str, Any]) -> None:
        _id = self._next_id()
        self.sent_plain.append(message)
        await self._respond(_id, message)

    async def _respond(self, _id: int, message: dict[str, Any]) -> None:
        """Reply to message as the hub does, unless told not to."""
        service = message.get(self.SERVICE, "")
        reply: dict[str, Any] = {"ID": _id, self.SERVICE: service}

        if service == "ListZones":
            reply[self.ZONE_LIST] = [{self.ZID: z["zid"]} for z in self._zones]
            reply["Status"] = "Success"
        elif service == "ReportZoneProperties":
            zid = message[self.ZID]
            zone = next((z for z in self._zones if z["zid"] == zid), None)
            if zone is not None:
                reply[self.ZID] = zid
                reply[self.PROPERTY_LIST] = dict(zone["properties"])
                reply["Status"] = "Success"
            else:
                # The firmware's error replies carry no ZID.
                reply.update(
                    {"Status": "Error", "ErrorCode": "1", "ErrorText": "Zone not found"}
                )
        elif service == "SetZoneProperties":
            if self._set_zone_response is NO_REPLY:
                return
            reply.update(self._set_zone_response or {"Status": "Success"})
        elif service == "TriggerRampAllCommand":
            if self._ramp_all_response is NO_REPLY:
                return
            if self._ramp_all_response is not None:
                reply.update(self._ramp_all_response)
            else:
                await self._ramp_all(message[self.POWER_LEVEL])
                reply["Status"] = "Success"
        else:
            reply["Status"] = "Success"
        await self.receive(reply)


def make_zone(
    zid: int,
    name: str = "Test Zone",
    device_type: str = "Dimmer",
    power: bool = True,
    power_level: int = 50,
) -> dict[str, Any]:
    """Create a zone dict for MockHub."""
    props: dict[str, Any] = {
        Composer.NAME: name,
        Composer.DEVICE_TYPE: device_type,
        Composer.POWER: power,
    }
    if device_type == "Dimmer":
        props[Composer.POWER_LEVEL] = power_level
    return {"zid": zid, "properties": props}


# ---- Fixtures ----

DEFAULT_ZONES: Final = [
    make_zone(0, "Living Room", "Dimmer", True, 75),
    make_zone(1, "Kitchen", "Switch", False),
]


@pytest.fixture
def mock_hub() -> MockHub:
    """Return a MockHub with two default zones."""
    return MockHub(zones=list(DEFAULT_ZONES))


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return a bare config entry (no auth)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_HOST,
        data={CONF_HOST: MOCK_HOST, CONF_MAC: MOCK_MAC},
        unique_id=MOCK_HOST,
    )


@pytest.fixture
def mock_config_entry_with_auth() -> MockConfigEntry:
    """Return a config entry with authentication."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_HOST,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_MAC: MOCK_MAC,
            CONF_AUTHENTICATION: MOCK_KEY_HEX,
        },
        unique_id=MOCK_HOST,
    )


async def async_setup_with_hub(
    hass: HomeAssistant, entry: MockConfigEntry, hub: MockHub
) -> None:
    """Set up a config entry on a MockHub, with its platforms."""
    entry.add_to_hass(hass)

    with (
        patch(f"{INIT_PATCH}.Connector") as mock_conn_cls,
        patch(f"{INIT_PATCH}.Hub", return_value=hub),
    ):
        mock_conn_cls.return_value.loop = AsyncMock(return_value=MOCK_MAC)
        await hass.config_entries.async_setup(entry.entry_id)
        # The integration starts hub.loop() as a plain asyncio task, which
        # async_block_till_done() does not track: wait for it explicitly.
        await asyncio.wait_for(hub.ready.wait(), 5)
        await hass.async_block_till_done()


@pytest.fixture
async def setup_integration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_hub: MockHub,
) -> MockHub:
    """Set up the integration on a MockHub.

    Returns the MockHub instance so tests can emit events on it.
    """
    await async_setup_with_hub(hass, mock_config_entry, mock_hub)
    return mock_hub


# ---- LC7001 emulator harness ----
#
# These fixtures run the real hub.py Hub and the real integration against
# LC7001Emulator (tests/lc7001_emulator.py) over a TCP socket on 127.0.0.1.
# The HA test plugin blocks sockets unless a test asks for socket_enabled;
# it then still allows connections to 127.0.0.1 only.

# Every timeout of the integration modules is scaled by TIME_SCALE, so a 5 s
# wait takes 0.15 s and the ratios between the waits stay as in production.
TIME_SCALE: Final = 0.03
# a574b66's light.py _Switch._on_authenticated waited 5.0 s for each zone's
# reply inside the frame reader; the claim tests use one such wait as the
# limit for a whole refresh.
REFRESH_WAIT: Final = 5.0 * TIME_SCALE
SCALED_COMMAND_TIMEOUT: Final = COMMAND_TIMEOUT * TIME_SCALE
# Hub read timeout (20 s in production) and reconnect backoff cap.
HUB_READ_TIMEOUT: Final = Receiver.READ_TIMEOUT * TIME_SCALE
HUB_LOOP_TIMEOUT: Final = 0.05

# Modules whose asyncio name is replaced by _ScaledAsyncio.
_SCALED_MODULES: Final = (
    light_module,
    reconcile_module,
    services_module,
    diagnostics_module,
)


class _ScaledAsyncio:
    """Stand-in for the asyncio module inside one integration module.

    Only the delays of wait_for, timeout and sleep are scaled; everything
    else is the real asyncio. asyncio.wait_for itself is never patched.
    """

    def __init__(self, scale: float) -> None:
        self._scale = scale

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def _scaled(self, delay: float | None) -> float | None:
        return None if delay is None else delay * self._scale

    def wait_for(self, aw: Any, timeout: float | None) -> Any:
        return asyncio.wait_for(aw, self._scaled(timeout))

    def timeout(self, delay: float | None) -> Any:
        return asyncio.timeout(self._scaled(delay))

    def sleep(self, delay: float, result: Any = None) -> Any:
        return asyncio.sleep(self._scaled(delay), result)


@pytest.fixture
def scaled_timeouts() -> Generator[None]:
    """Scale the waits of the integration modules by TIME_SCALE."""
    with contextlib.ExitStack() as stack:
        for module in _SCALED_MODULES:
            if hasattr(module, "asyncio"):
                stack.enter_context(
                    patch.object(module, "asyncio", _ScaledAsyncio(TIME_SCALE))
                )
        yield


def default_emulated_zones() -> list[EmulatedZone]:
    """A dimmer that is on, a switch that is off, a switch that is on."""
    return [
        EmulatedZone(0, "Living Room", DIMMER, power=True, power_level=75),
        EmulatedZone(1, "Kitchen", SWITCH, power=False),
        EmulatedZone(2, "Porch", SWITCH, power=True),
    ]


@pytest.fixture
def emulated_zones() -> list[EmulatedZone]:
    """Zones of the emulated hub; override in a test module if needed."""
    return default_emulated_zones()


@pytest.fixture
def emulator_options() -> dict[str, Any]:
    """Keyword arguments for LC7001Emulator; override to change them."""
    return {}


@pytest.fixture
async def lc7001(
    socket_enabled: None,
    emulated_zones: list[EmulatedZone],
    emulator_options: dict[str, Any],
) -> AsyncGenerator[LC7001Emulator]:
    """A started LC7001Emulator, stopped (with all its tasks) at teardown."""
    emulator = LC7001Emulator(emulated_zones, **emulator_options)
    await emulator.start()
    try:
        yield emulator
    finally:
        await emulator.stop()


class EmulatedIntegration:
    """The integration, with the real Hub, set up against an emulator."""

    def __init__(self, hass: HomeAssistant, emulator: LC7001Emulator) -> None:
        self.hass = hass
        self.emulator = emulator
        self.entry: MockConfigEntry | None = None
        self.hub: Hub | None = None
        # (event name, loop time) for the Hub's connection events.
        self.hub_events: list[tuple[str, float]] = []

    # -- setup / teardown --

    async def async_setup(
        self,
        *,
        key_hex: str | None = None,
        read_timeout: float = HUB_READ_TIMEOUT,
        loop_timeout: float = HUB_LOOP_TIMEOUT,
        wait: bool = True,
    ) -> MockConfigEntry:
        """Set up a config entry for the emulator; wait for every zone."""
        data: dict[str, Any] = {
            CONF_HOST: EMULATED_HOST,
            CONF_PORT: self.emulator.port,
            CONF_MAC: self.emulator.mac,
        }
        if key_hex is not None:
            data[CONF_AUTHENTICATION] = key_hex
        self.entry = MockConfigEntry(
            domain=DOMAIN, title=EMULATED_HOST, data=data, unique_id=EMULATED_HOST
        )
        self.entry.add_to_hass(self.hass)

        def make_hub(*args: Any, **kwargs: Any) -> Hub:
            # READ_TIMEOUT and LOOP_TIMEOUT are bound as default arguments,
            # so they can only be changed by passing them.
            kwargs.setdefault("read_timeout", read_timeout)
            kwargs.setdefault("loop_timeout", loop_timeout)
            hub = Hub(*args, **kwargs)
            self.hub = hub
            for event in (
                hub.EVENT_CONNECTED,
                hub.EVENT_AUTHENTICATED,
                hub.EVENT_DISCONNECTED,
            ):
                hub.on(event, self._recorder(event))
            return hub

        with patch(f"{INIT_PATCH}.Hub", make_hub):
            await self.hass.config_entries.async_setup(self.entry.entry_id)
        if wait:
            await self.wait_zones_loaded()
        await self.hass.async_block_till_done()
        return self.entry

    def _recorder(self, event: str) -> Callable[..., Any]:
        async def record(*_args: Any) -> None:
            self.hub_events.append((event, asyncio.get_running_loop().time()))

        return record

    async def async_teardown(self) -> None:
        """Unload the entry: this cancels the hub loop task."""
        if self.entry is not None and self.entry.state is ConfigEntryState.LOADED:
            await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()

    # -- lookups --

    def _find_entity_id(self, zid: int) -> str | None:
        return er.async_get(self.hass).async_get_entity_id(
            "light", DOMAIN, f"{EMULATED_HOST}:{zid}"
        )

    def entity_id(self, zid: int) -> str:
        entity_id = self._find_entity_id(zid)
        if entity_id is None:
            raise EmulatorTimeout(f"no light entity for zone {zid}")
        return entity_id

    def entity(self, zid: int) -> Any:
        """The light entity object of a zone."""
        return self.hass.data["light"].get_entity(self.entity_id(zid))

    def state(self, zid: int) -> str | None:
        """State of a zone's light; None while the entity does not exist."""
        entity_id = self._find_entity_id(zid)
        state = entity_id and self.hass.states.get(entity_id)
        return state.state if state else None

    def sensor_states(self) -> dict[str, str]:
        return {
            state.entity_id: state.state
            for state in self.hass.states.async_all("sensor")
            if state.entity_id.startswith("sensor.whole_house_lighting_controller")
        }

    def states(self) -> dict[int, str | None]:
        return {zid: self.state(zid) for zid in self.emulator.zones}

    def last_event_time(self, event: str) -> float:
        return max(t for name, t in self.hub_events if name == event)

    def event_count(self, event: str) -> int:
        return sum(1 for name, _t in self.hub_events if name == event)

    # -- waits (raise EmulatorTimeout, never AssertionError) --

    async def wait_until(
        self, predicate: Callable[[], Any], timeout: float = 2.0, what: str = ""
    ) -> float:
        """Poll predicate; return the loop time at which it became true."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if predicate():
                return loop.time()
            if loop.time() >= deadline:
                raise EmulatorTimeout(what or repr(predicate))
            await asyncio.sleep(0.002)

    async def wait_zones_loaded(self, timeout: float = 2.0) -> float:
        """Wait until every zone has an available light; return when."""
        return await self.wait_until(
            lambda: all(
                self.state(zid) not in (None, STATE_UNAVAILABLE)
                for zid in self.emulator.zones
            ),
            timeout,
            "every zone loaded",
        )

    async def wait_states(
        self, expected: Mapping[int, str], timeout: float = 2.0
    ) -> float:
        """Wait until the zones show these states; return when."""
        return await self.wait_until(
            lambda: all(self.state(zid) == value for zid, value in expected.items()),
            timeout,
            f"states {dict(expected)}",
        )

    async def wait_hub_event(
        self, event: str, count: int, timeout: float = 2.0
    ) -> float:
        """Wait until the Hub emitted event count times; return when."""
        await self.wait_until(
            lambda: self.event_count(event) >= count, timeout, f"{count} x {event}"
        )
        return [t for name, t in self.hub_events if name == event][count - 1]


@pytest.fixture
async def emulated(
    hass: HomeAssistant,
    lc7001: LC7001Emulator,
    scaled_timeouts: None,
) -> AsyncGenerator[EmulatedIntegration]:
    """The integration for lc7001, not set up yet; unloaded at teardown."""
    integration = EmulatedIntegration(hass, lc7001)
    try:
        yield integration
    finally:
        await integration.async_teardown()


@pytest.fixture
async def emulated_setup(emulated: EmulatedIntegration) -> EmulatedIntegration:
    """The integration set up against lc7001, every zone loaded."""
    await emulated.async_setup()
    return emulated


def pending_reply_handlers(hub: Hub) -> list[str]:
    """One-shot reply handlers waiting on an ID that was never sent.

    Emitter.handle_send() registers once("ID:<n>") with n = hub._id + 1 and
    then sends, which takes that ID. A handler left on a future ID would
    receive the reply to whatever request is sent next. On a574b66 that
    happened for every handle_send() made while disconnected; now
    handle_send() raises NotConnectedError before registering anything, so
    this must stay empty. Keep the definition here, in one place.
    """
    return sorted(
        name
        for name in hub._handlers  # noqa: SLF001
        if name.startswith("ID:") and name != hub.EVENT_BROADCAST
        and int(name[3:]) > hub._id  # noqa: SLF001
    )
