"""Light states kept across a Home Assistant restart or an entry reload.

End to end on the real hub.py against LC7001Emulator. An HA restart is an
unload of the config entry and a new setup of the same entry: a new Hub and
a new Reconciler, with only the store (hass_storage) carried over. A power
cut is the same, with the store as the last debounced write left it.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import socket
import struct
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_HOMEASSISTANT_FINAL_WRITE,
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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util

from custom_components.legrand_rflc import light as light_module
from custom_components.legrand_rflc import reboot
from custom_components.legrand_rflc import reconcile as reconcile_module
from custom_components.legrand_rflc import saved_state as saved_state_module
from custom_components.legrand_rflc.const import DOMAIN
from custom_components.legrand_rflc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.legrand_rflc.hub import Hub
from custom_components.legrand_rflc.reconcile import Reconciler
from custom_components.legrand_rflc.saved_state import storage_key

from .conftest import (
    EMULATED_HOST,
    HUB_LOOP_TIMEOUT,
    HUB_READ_TIMEOUT,
    INIT_PATCH,
    TIME_SCALE,
    EmulatedIntegration,
)
from .lc7001_emulator import (
    ANNOUNCE_SYSTEM_RESTART,
    DIMMER,
    SWITCH,
    EmulatedZone,
    ReplyRule,
)

RECONCILE_LOGGER = "custom_components.legrand_rflc.reconcile"
SAVED_LOGGER = "custom_components.legrand_rflc.saved_state"

# The real store file I/O class (HA 2026.11 and later), taken before any test
# harness patches it.
_REAL_FILE_STORE_IO: Any = getattr(storage, "_FileStoreIO", None)

SWITCH_ON = 0
DIMMER_ON = 1
DIMMER_OFF = 2
SWITCH_OFF = 3
ON_ZONES = (SWITCH_ON, DIMMER_ON)
LEVEL = 40
# HA brightness of LEVEL: int(0.40 * 255).
BRIGHTNESS = 102
SHOWN = {
    SWITCH_ON: STATE_ON,
    DIMMER_ON: STATE_ON,
    DIMMER_OFF: STATE_OFF,
    SWITCH_OFF: STATE_OFF,
}
# Caps that the scaled asyncio turns into 0.3 s and 0.9 s.
SHORT_CAP = 10.0
SHORT_RESTORED_CAP = 30.0
SAVE_DELAY = 0.02
OTHER_MCUID = "11111111 22222222 33333333 44444444"
SINCE_SAVED = " since the state saved before the HA restart or entry reload"
VERDICT_CAP_DEFAULT = reconcile_module.VERDICT_CAP


@pytest.fixture
def emulated_zones() -> list[EmulatedZone]:
    """A switch on, a dimmer on at 40 %, a dimmer off, a switch off."""
    return [
        EmulatedZone(SWITCH_ON, "Hall", SWITCH, power=True),
        EmulatedZone(DIMMER_ON, "Lounge", DIMMER, power=True, power_level=LEVEL),
        EmulatedZone(DIMMER_OFF, "Porch", DIMMER, power=False, power_level=100),
        EmulatedZone(SWITCH_OFF, "Attic", SWITCH, power=False),
    ]


@pytest.fixture(autouse=True)
def short_save_delay() -> Any:
    """Debounce writes for SAVE_DELAY seconds instead of 3."""
    with patch.object(reconcile_module, "SAVE_DELAY", SAVE_DELAY):
        yield


# ---- helpers ----


def _reconciler(emulated: EmulatedIntegration) -> Reconciler:
    return emulated.entry.runtime_data.reconciler


def _key(emulated: EmulatedIntegration) -> str:
    return storage_key(emulated.entry.entry_id)


def _stored(hass_storage: dict[str, Any], emulated: EmulatedIntegration) -> Any:
    """The data part of the entry's store, or None."""
    stored = hass_storage.get(_key(emulated))
    return None if stored is None else stored["data"]


def _stored_zones(
    hass_storage: dict[str, Any], emulated: EmulatedIntegration
) -> dict[str, Any] | None:
    data = _stored(hass_storage, emulated)
    return None if data is None else data["zones"]


def _session_zones(emulated: EmulatedIntegration) -> dict[int, str] | None:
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
    """Every state written for the zones' lights, by zone, across reloads."""

    def __init__(self, hass: HomeAssistant, emulated: EmulatedIntegration) -> None:
        self._zids = {emulated.entity_id(zid): zid for zid in emulated.emulator.zones}
        self.changes: list[tuple[int, str, Any]] = []
        self.remove = hass.bus.async_listen(EVENT_STATE_CHANGED, self._record)

    @callback
    def _record(self, event: Event) -> None:
        zid = self._zids.get(event.data["entity_id"])
        new_state = event.data["new_state"]
        if zid is not None and new_state is not None:
            self.changes.append(
                (zid, new_state.state, new_state.attributes.get(ATTR_BRIGHTNESS))
            )

    def states(self, zid: int) -> list[str]:
        return [state for z, state, _b in self.changes if z == zid]

    def brightness(self, zid: int) -> list[Any]:
        return [b for z, state, b in self.changes if z == zid and state == STATE_ON]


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


async def _wait_saved(
    hass_storage: dict[str, Any],
    emulated: EmulatedIntegration,
    predicate: Callable[[Any], bool],
    what: str = "saved",
) -> Any:
    await emulated.wait_until(
        lambda: (data := _stored(hass_storage, emulated)) is not None
        and predicate(data),
        what=what,
    )
    return _stored(hass_storage, emulated)


def _saved_shown(data: Any) -> bool:
    """The store shows what the emulated zones start with, and a sync."""
    return (
        data["zones"]
        == {
            str(SWITCH_ON): {"on": True, "level": None},
            str(DIMMER_ON): {"on": True, "level": LEVEL},
            str(DIMMER_OFF): {"on": False, "level": 100},
            str(SWITCH_OFF): {"on": False, "level": None},
        }
        and data["hub"] is not None
        and bool(data["hub"]["first_system_time"])
    )


async def _saved_session(
    hass_storage: dict[str, Any], emulated: EmulatedIntegration
) -> dict[str, Any]:
    """The first session, synced, with every zone saved as shown.

    Return a copy of the stored entry (version, key, data), as a power cut
    leaves it.
    """
    await _first_session(emulated)
    await _wait_saved(hass_storage, emulated, _saved_shown, "first save")
    return copy.deepcopy(hass_storage[_key(emulated)])


class Restarter:
    """Unload the entry (HA stops or reloads) and set it up again."""

    def __init__(self, hass: HomeAssistant, emulated: EmulatedIntegration) -> None:
        self.hass = hass
        self.emulated = emulated

    def _make_hub(self, *args: Any, **kwargs: Any) -> Hub:
        emulated = self.emulated
        kwargs.setdefault("read_timeout", HUB_READ_TIMEOUT)
        kwargs.setdefault("loop_timeout", HUB_LOOP_TIMEOUT)
        hub = Hub(*args, **kwargs)
        emulated.hub = hub
        for event in (
            hub.EVENT_CONNECTED,
            hub.EVENT_AUTHENTICATED,
            hub.EVENT_DISCONNECTED,
        ):
            hub.on(event, emulated._recorder(event))  # noqa: SLF001
        return hub

    async def stop(self, *, power_cut: dict[str, Any] | None = None) -> None:
        """HA stops: the entry is unloaded.

        power_cut: the stored entry as the last debounced write left it, put
        back after the unload's own write (a power cut writes nothing).
        """
        hass = self.hass
        entry = self.emulated.entry
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        if power_cut is not None:
            hass_storage, stored = power_cut["storage"], power_cut["stored"]
            hass_storage[storage_key(entry.entry_id)] = copy.deepcopy(stored)

    async def start(self, *, wait: bool = True) -> bool:
        """HA starts: the same entry is set up again."""
        hass = self.hass
        entry = self.emulated.entry
        with patch(f"{INIT_PATCH}.Hub", self._make_hub):
            result = await hass.config_entries.async_setup(entry.entry_id)
        if wait and result:
            await self.emulated.wait_until(
                lambda: all(
                    self.emulated.state(zid) not in (None, STATE_UNAVAILABLE)
                    for zid in self.emulated.emulator.zones
                ),
                what="every zone loaded again",
            )
        await hass.async_block_till_done()
        return result

    async def retry(self, *, wait: bool = True) -> None:
        """HA's next setup retry, after the hub is back (setup_retry)."""
        hass = self.hass
        entry = self.emulated.entry
        assert entry.state is ConfigEntryState.SETUP_RETRY
        with patch(f"{INIT_PATCH}.Hub", self._make_hub):
            await hass.config_entries.async_reload(entry.entry_id)
        if wait:
            await self.emulated.wait_until(
                lambda: all(
                    self.emulated.state(zid) not in (None, STATE_UNAVAILABLE)
                    for zid in self.emulated.emulator.zones
                ),
                what="every zone loaded after the retry",
            )
        await hass.async_block_till_done()


@pytest.fixture
def restarter(hass: HomeAssistant, emulated_setup: EmulatedIntegration) -> Restarter:
    return Restarter(hass, emulated_setup)


def _skewed_clock(seconds: float) -> Any:
    """HA's wall clock off by seconds while the store is loaded."""
    real = saved_state_module._utcnow  # noqa: SLF001
    return patch.object(
        saved_state_module, "_utcnow", lambda: real() + timedelta(seconds=seconds)
    )


async def _wait_reconciled(emulated: EmulatedIntegration, timeout: float = 2.0) -> None:
    await emulated.wait_until(
        lambda: _session_zones(emulated) is None, timeout, "session reconciled"
    )


# ---- a joint restart: HA and the hub ----


@pytest.mark.parametrize(
    ("internet", "tier"),
    [(False, reboot.TIER_SEEDED_CLOCK), (True, reboot.TIER_FIRST_SYNC)],
    ids=["no-internet-R2", "internet-R3"],
)
@pytest.mark.parametrize("lamps", ["restore", "come-back-off"])
async def test_joint_restart_reasserts_the_saved_zones(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    internet: bool,
    tier: str,
    lamps: str,
) -> None:
    """HA and the hub restart: the lamps HA had on come back on, at 40 %.

    Whether a device restores its lamp when its power returns or comes back
    off, the re-assert leaves it on; the entities never show off.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)

    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=internet)
    if lamps == "come-back-off":
        for zone in emulator.zones.values():
            zone.lamp_on = False
    connections = len(emulator.connections)
    assert await restarter.start()
    if internet:
        await emulator.minute()
    await _wait_reconciled(emulated)

    connection = connections + 2  # the setup's test connection, then the hub's
    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)
    assert set(log.brightness(DIMMER_ON)) == {BRIGHTNESS}
    assert emulated.states() == SHOWN
    hall, lounge = emulator.zones[SWITCH_ON], emulator.zones[DIMMER_ON]
    assert hall.lamp_on and lounge.lamp_on and lounge.lamp_level == LEVEL
    for zid in (DIMMER_OFF, SWITCH_OFF):
        assert not emulator.zones[zid].power

    ids = [emulated.entity_id(zid) for zid in ON_ZONES]
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        f"127.0.0.1: reconnection verdict: rebooted (tier {tier}){SINCE_SAVED}"
    ]
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"127.0.0.1: the hub restarted (tier {tier}) and forgot the zone states; "
        "re-asserted from the state saved before the HA restart or entry "
        f"reload: {', '.join(ids)}; failed: none"
    ]
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier, info.from_saved_state) == (
        reboot.REBOOTED,
        tier,
        True,
    )
    assert info.reasserted_zones == ids

    # The hub believes them on again: an off really turns them off.
    for zid in ON_ZONES:
        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert not hall.lamp_on and not lounge.lamp_on


# ---- saving ----


async def test_a_change_is_saved_after_the_debounce(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
) -> None:
    """Written SAVE_DELAY after the change, not at once; zones and hub."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    data = _stored(hass_storage, emulated)
    assert data["hub"]["mcuid"] == emulator.mcuid
    assert data["hub"]["first_system_time"] == emulator.first_system_time
    assert data["hub"]["current_time_received"] is not None
    assert dt_util.parse_datetime(data["saved_at"]) is not None

    with patch.object(reconcile_module, "SAVE_DELAY", 0.5):
        await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
        await emulated.wait_states({SWITCH_ON: STATE_OFF})
        assert _stored_zones(hass_storage, emulated)[str(SWITCH_ON)]["on"] is True
        await _wait_saved(
            hass_storage,
            emulated,
            lambda data: data["zones"][str(SWITCH_ON)]["on"] is False,
            "the off saved",
        )


async def test_unavailable_is_not_saved_as_off(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
) -> None:
    """While the hub is unreachable the store keeps what HA showed."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    async with emulator.offline():
        await emulated.wait_states(dict.fromkeys(SHOWN, STATE_UNAVAILABLE))
        await asyncio.sleep(10 * SAVE_DELAY)
        assert _stored(hass_storage, emulated)["zones"] == saved["data"]["zones"]
        await emulated.async_teardown()
    assert _stored(hass_storage, emulated)["zones"] == saved["data"]["zones"]


@pytest.mark.parametrize("restart_ha", [False, True], ids=["reconnection", "ha-restart"])
async def test_held_zones_stay_saved_on(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    restart_ha: bool,
) -> None:
    """Boot-default reports during a pending verdict never save an off."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    if restart_ha:
        await restarter.stop()
        await emulator.reboot(internet=True)
        assert await restarter.start()
    else:
        await emulator.reboot(internet=True)
        await emulated.wait_until(
            lambda: (zones := _session_zones(emulated)) is not None
            and zones.get(SWITCH_ON) == "held"
            and zones.get(DIMMER_ON) == "held",
            what="held zones",
        )
    zones = _session_zones(emulated)
    assert zones[SWITCH_ON] == zones[DIMMER_ON] == "held"
    # Another change makes the store write while the zones are held.
    await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_OFF))
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_OFF)]["on"] is True,
        "the on saved",
    )
    assert data["zones"][str(SWITCH_ON)] == {"on": True, "level": None}
    assert data["zones"][str(DIMMER_ON)] == {"on": True, "level": LEVEL}
    # An unload in the middle of the hold also writes them on.
    await emulated.async_teardown()
    data = _stored(hass_storage, emulated)
    assert data["zones"][str(SWITCH_ON)] == {"on": True, "level": None}
    assert data["zones"][str(DIMMER_ON)] == {"on": True, "level": LEVEL}


# ---- an HA-only restart ----


async def test_ha_only_restart_the_hubs_off_wins(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hub did not restart; a wall switch turned a lamp off meanwhile.

    The zone saved on reports off: held until the first diagnostics prove
    the same boot (R3), then shown off. Nothing is re-asserted.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop()
    emulator.set_zone(SWITCH_ON, power=False)
    assert await restarter.start()

    assert _session_zones(emulated)[SWITCH_ON] == "held"
    assert emulated.state(SWITCH_ON) == STATE_ON
    await emulator.minute()
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated) == []
    assert emulated.states() == {**SHOWN, SWITCH_ON: STATE_OFF}
    assert log.states(DIMMER_ON)[-1] == STATE_ON
    assert STATE_OFF not in log.states(DIMMER_ON)
    assert _records(caplog, RECONCILE_LOGGER, logging.INFO) == [
        f"127.0.0.1: reconnection verdict: not_rebooted (tier R3){SINCE_SAVED}"
    ]
    assert _records(caplog, RECONCILE_LOGGER) == []
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.from_saved_state) == (reboot.NOT_REBOOTED, True)
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_ON)]["on"] is False,
        "the hub's off saved",
    )


async def test_ha_only_restart_commands_work_at_once(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Zones whose report matches the save take commands before any verdict.

    An off for a zone that was off is sent as it is: no on-then-off.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop()
    assert await restarter.start()
    session = _session_zones(emulated)
    assert session is not None and set(session.values()) == {"done"}
    assert _reconciler(emulated).restart_info.verdict is None
    rf_before = len(emulator.rf_log)

    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_OFF))
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(DIMMER_OFF))
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
    await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(SWITCH_ON))
    await _call_light(
        hass, SERVICE_TURN_ON, emulated.entity_id(DIMMER_OFF), brightness=BRIGHTNESS
    )
    await emulated.wait_states({SWITCH_ON: STATE_ON, DIMMER_OFF: STATE_ON})

    assert _set_zone_requests(emulated) == [
        (SWITCH_OFF, {"Power": False}),
        (DIMMER_OFF, {"Power": False}),
        (SWITCH_ON, {"Power": False}),
        (SWITCH_ON, {"Power": True}),
        (DIMMER_OFF, {"Power": True, "PowerLevel": LEVEL}),
    ]
    # No on-then-off: the zones that were off never got a Power true first.
    events = emulator.rf_log[rf_before:]
    assert [(e.zid, e.power) for e in events if e.zid in (SWITCH_OFF,)] == [
        (SWITCH_OFF, False)
    ]
    assert STATE_ON not in log.states(SWITCH_OFF)
    assert STATE_ON not in log.states(DIMMER_OFF)[:-1]
    assert _reconciler(emulated).restart_info.verdict is None


# ---- an off while the hub cannot be reached at startup ----


async def test_off_during_the_setup_retry_is_not_kept(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Documented limit: the lights do not exist while the setup retries.

    Home Assistant drops a light command for them with a WARNING, and the
    saved on is re-asserted once the hub is back.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    entity_id = emulated.entity_id(SWITCH_ON)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.go_offline()
    assert not await restarter.start(wait=False)
    assert emulated.entry.state is ConfigEntryState.SETUP_RETRY

    await _call_light(hass, SERVICE_TURN_OFF, entity_id)
    assert (
        f"Referenced entities {entity_id} are missing or not currently available"
        in caplog.text
    )

    await emulator.reboot(internet=False)
    await restarter.retry()
    await _wait_reconciled(emulated)
    assert (SWITCH_ON, {"Power": True}) in _set_zone_requests(emulated)
    assert emulated.state(SWITCH_ON) == STATE_ON
    assert emulator.zones[SWITCH_ON].lamp_on


async def test_off_while_the_hub_drops_again_is_not_kept(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Documented limit: a held zone, then the hub drops before the verdict.

    The light is unavailable, so Home Assistant drops the off with a
    WARNING (it does not call an unavailable entity). The next session
    finds the restart and re-asserts the saved on, as v1.2.0 does after a
    reconnection.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    assert await restarter.start()
    assert _session_zones(emulated)[SWITCH_ON] == "held"

    entity_id = emulated.entity_id(SWITCH_ON)
    async with emulator.offline():
        await emulated.wait_states({SWITCH_ON: STATE_UNAVAILABLE})
        await _call_light(hass, SERVICE_TURN_OFF, entity_id)
        assert (
            f"Referenced entities {entity_id} are missing or not currently "
            "available" in caplog.text
        )
    await emulated.wait_states({SWITCH_ON: STATE_ON})
    await emulator.minute()
    await _wait_reconciled(emulated)
    assert (SWITCH_ON, {"Power": True}) in _set_zone_requests(emulated)
    assert emulator.zones[SWITCH_ON].lamp_on


# ---- the hub late, and no internet ----


@pytest.mark.parametrize(
    "skew", [0.0, 7200.0, -3000.0], ids=["ha-clock-right", "2h-ahead", "50min-behind"]
)
async def test_hub_late_without_internet_decides_at_once(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    skew: float,
) -> None:
    """The hub comes after HA, with no internet: R2 decides at once.

    Its seeded clock in the ReportSystemProperties reply, against the
    synced clock saved before the cut. No minute broadcast is needed. HA's
    wall clock ahead only lengthens the time R2 allows; behind, R2 still
    allows up to reboot.SEEDED_SLACK.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.go_offline()
    assert not await restarter.start(wait=False)
    await emulator.reboot(internet=False)
    with _skewed_clock(skew):
        await restarter.retry()
    await _wait_reconciled(emulated)

    assert emulator.first_system_time == 0
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_SEEDED_CLOCK)
    assert [request for request in _set_zone_requests(emulated)] == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid)


@pytest.mark.parametrize("case", ["system-properties-lost", "ha-clock-2h-behind"])
async def test_without_internet_the_first_diagnostics_decide_late(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    """R2 cannot decide; the hub's first diagnostics come after VERDICT_CAP.

    The saved baseline has a firstSystemTime, so the zones stay held (shown
    on) past VERDICT_CAP, until the first BroadcastDiagnostics: its
    firstSystemTime 0 proves the restart (R3) and the saved zones are
    re-asserted. Never shown off.
    """
    caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    rule: ReplyRule | None = None
    if case == "system-properties-lost":
        rule = emulator.drop_replies(
            lambda _c, request: request.get("Service") == "ReportSystemProperties"
        )
    skew = -7200.0 if case == "ha-clock-2h-behind" else 0.0
    with (
        patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP),
        patch.object(reconcile_module, "RESTORED_VERDICT_CAP", SHORT_RESTORED_CAP),
        _skewed_clock(skew),
    ):
        assert await restarter.start()
        session = _session_zones(emulated)
        assert session[SWITCH_ON] == session[DIMMER_ON] == "held"
        await emulated.wait_until(
            lambda: any(
                "waiting for its first diagnostics" in message
                for message in _records(caplog, RECONCILE_LOGGER, logging.INFO)
            ),
            what="past VERDICT_CAP",
        )
        assert _session_zones(emulated)[SWITCH_ON] == "held"
        assert emulated.state(SWITCH_ON) == STATE_ON
        await emulator.minute()
        await _wait_reconciled(emulated)
    if rule is not None:
        rule.active = False

    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_FIRST_SYNC)
    assert _set_zone_requests(emulated) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid)
    assert emulated.states() == SHOWN


async def test_no_proof_until_the_restored_cap_the_hub_wins(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No diagnostics within RESTORED_VERDICT_CAP: the reports win, a WARNING.

    The saved on does not survive: the store follows what HA shows. A late
    proof only adds a WARNING.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportSystemProperties"
    )
    with (
        patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP),
        patch.object(reconcile_module, "RESTORED_VERDICT_CAP", SHORT_RESTORED_CAP),
    ):
        assert await restarter.start()
        await emulated.wait_states(
            {SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF}, timeout=5.0
        )
        await _wait_reconciled(emulated)
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict == reboot.REBOOTED,
            what="late verdict",
        )

    assert _set_zone_requests(emulated) == []
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"127.0.0.1: cannot tell whether the hub restarted{SINCE_SAVED} (no proof "
        f"within {SHORT_RESTORED_CAP} s); its report wins, nothing is re-asserted; "
        f"shown as reported: {ids}",
        f"127.0.0.1: the hub had restarted{SINCE_SAVED} (tier R3, proof after "
        f"the {SHORT_RESTORED_CAP} s limit); nothing was re-asserted. Shown off at "
        f"the limit and maybe still on: {ids}",
    ]
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: not data["zones"][str(SWITCH_ON)]["on"],
        "the hub's off saved",
    )


@pytest.mark.parametrize("emulator_options", [{"internet": False}], ids=["no-internet"])
async def test_baseline_never_synced_unknown_at_the_cap(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Saved before the hub ever synced: only R4 could decide, at a tick.

    No tick before VERDICT_CAP: "unknown", the reports win with a WARNING.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await emulator.minute()
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"] is not None
        and data["hub"]["first_system_time"] == 0
        and data["zones"][str(SWITCH_ON)]["on"],
        "an unsynced baseline saved",
    )
    await restarter.stop()
    await emulator.reboot(internet=False)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start()
        await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
        await _wait_reconciled(emulated)
    assert _set_zone_requests(emulated) == []
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"127.0.0.1: cannot tell whether the hub restarted{SINCE_SAVED} (no proof "
        f"within {SHORT_CAP} s); its report wins, nothing is re-asserted; "
        f"shown as reported: {ids}"
    ]


@pytest.mark.parametrize("emulator_options", [{"internet": False}], ids=["no-internet"])
async def test_baseline_never_synced_counters_decide_before_the_cap(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Saved before the hub ever synced: a tick before the cap decides (R4).

    A hub whose name lookups fail at once ticks every minute even without
    internet.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _unsynced_saved_session(hass_storage, emulated)
    await restarter.stop()
    await emulator.reboot(internet=False)
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated)
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.REBOOTED, reboot.TIER_COUNTERS)
    assert _set_zone_requests(emulated) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]


@pytest.mark.parametrize("emulator_options", [{"internet": False}], ids=["no-internet"])
async def test_baseline_never_synced_tick_after_the_cap_only_warns(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two power cuts without internet: the saved on does not survive.

    A hub whose name lookups get no answer sends its first minute
    broadcasts about 16 minutes after its boot, after the cap: "unknown",
    the reports win, and the late proof (R4) only logs. Only R4 could decide
    an unsynced baseline, and never "not rebooted", so the cap is not
    extended (README limit).
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _unsynced_saved_session(hass_storage, emulated)
    await restarter.stop()
    await emulator.reboot(internet=False)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start()
        await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
        await _wait_reconciled(emulated)
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict == reboot.REBOOTED,
            what="late verdict",
        )
    assert _set_zone_requests(emulated) == []
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        f"127.0.0.1: cannot tell whether the hub restarted{SINCE_SAVED} (no proof "
        f"within {SHORT_CAP} s); its report wins, nothing is re-asserted; "
        f"shown as reported: {ids}",
        f"127.0.0.1: the hub had restarted{SINCE_SAVED} (tier R4, proof after "
        f"the {SHORT_CAP} s limit); nothing was re-asserted. Shown off at the "
        f"limit and maybe still on: {ids}",
    ]


async def _unsynced_saved_session(
    hass_storage: dict[str, Any], emulated: EmulatedIntegration
) -> None:
    """A hub that never synced, with its counters saved after a while.

    It has run for a while: its jansson counters are high, so the first
    BroadcastMemory after a restart shows them lower (R4).
    """
    emulator = emulated.emulator
    emulator._allocate(1_000_000)  # noqa: SLF001
    for _ in range(3):
        await emulator.minute()
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"] is not None
        and data["hub"]["first_system_time"] == 0
        and data["hub"]["malloc_count"]
        and data["zones"][str(SWITCH_ON)]["on"],
        "an unsynced baseline saved",
    )


# ---- an entry reload ----


async def test_entry_reload_keeps_the_memory(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The house reloads the entry after 10 minutes offline: still re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await emulator.go_offline()
    await emulated.wait_states(dict.fromkeys(SHOWN, STATE_UNAVAILABLE))
    with patch(f"{INIT_PATCH}.Hub", restarter._make_hub):  # noqa: SLF001
        await hass.config_entries.async_reload(emulated.entry.entry_id)
    await hass.async_block_till_done()
    assert emulated.entry.state is ConfigEntryState.SETUP_RETRY
    await emulator.reboot(internet=False)
    await restarter.retry()
    await _wait_reconciled(emulated)

    assert _set_zone_requests(emulated) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid)
    assert _reconciler(emulated).restart_info.from_saved_state is True


# ---- edge cases ----


async def test_no_store_behaves_as_before(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Without a store the first session is trusted: the hub's report as is."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    del hass_storage[_key(emulated)]
    await emulator.reboot(internet=False)
    assert await restarter.start()
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert _session_zones(emulated) is None
    assert _reconciler(emulated)._trusted  # noqa: SLF001
    assert _set_zone_requests(emulated) == []


@pytest.mark.parametrize(
    "data",
    [
        {"zones": "nope", "hub": None},
        {"zones": {"0": {"on": "yes"}}, "hub": None},
        {"zones": {"0": {"on": True, "level": 101}}, "hub": None},
        {"zones": {}, "hub": {"first_system_time": "x"}},
        {"zones": {}, "hub": {"current_time_received": "not a time"}},
        ["not", "an", "object"],
    ],
    ids=["zones", "on", "level", "first-sync", "received", "list"],
)
async def test_unusable_store_behaves_as_before_with_a_warning(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    data: Any,
) -> None:
    """A store of the wrong shape: v1.2.0 behaviour and a WARNING."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    hass_storage[_key(emulated)]["data"] = data
    await emulator.reboot(internet=False)
    assert await restarter.start()
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert _session_zones(emulated) is None
    assert _set_zone_requests(emulated) == []
    warnings = _records(caplog, SAVED_LOGGER)
    assert len(warnings) == 1
    assert warnings[0].startswith(
        "127.0.0.1: the light states saved before the restart are not usable ("
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("current_time_received", "2026-11-30T15:00:00"),
        ("current_time_received", "2026-02-30T10:00:00+00:00"),
        ("saved_at", "2026-02-30T10:00:00+00:00"),
        ("effective_tz", 10**14),
    ],
    ids=["naive-time", "impossible-date", "impossible-saved-at", "huge-offset"],
)
async def test_a_store_value_out_of_range_behaves_as_before_with_a_warning(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    field: str,
    value: Any,
) -> None:
    """Valid JSON with a value this integration never writes: no setup error."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    data = hass_storage[_key(emulated)]["data"]
    if field == "saved_at":
        data["saved_at"] = value
    else:
        data["hub"][field] = value
    if field == "effective_tz":
        data["hub"]["current_time"] = reboot.SEEDED_TIME + 60
    await emulator.reboot(internet=False)
    assert await restarter.start()
    assert emulated.entry.state is ConfigEntryState.LOADED
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert _session_zones(emulated) is None
    warnings = _records(caplog, SAVED_LOGGER)
    assert len(warnings) == 1
    assert warnings[0].startswith(
        "127.0.0.1: the light states saved before the restart are not usable ("
    )


async def test_a_store_that_cannot_be_read_behaves_as_before_with_a_warning(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The load raises (a disk error): v1.2.0 behaviour and a WARNING."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    await emulator.reboot(internet=False)

    class FailingStore(storage.Store):
        async def async_load(self) -> Any:
            raise OSError("disk error")

    with patch.object(saved_state_module, "Store", FailingStore):
        assert await restarter.start()
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert _session_zones(emulated) is None
    assert _set_zone_requests(emulated) == []
    assert _records(caplog, SAVED_LOGGER) == [
        "127.0.0.1: cannot read the light states saved before the restart "
        "(disk error); the hub's report is used as it is"
    ]


async def test_a_corrupt_store_file_behaves_as_before(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Any,
) -> None:
    """A store file that is not JSON: HA moves it aside with its own ERROR.

    The load returns nothing, so the integration behaves as without a
    store (v1.2.0). The real file path, not the test's in-memory storage.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    del hass_storage[_key(emulated)]
    await emulator.reboot(internet=False)
    (tmp_path / ".storage").mkdir()
    (tmp_path / ".storage" / _key(emulated)).write_text('{"version": 1, "da')

    class FileStore(storage.Store):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            if _REAL_FILE_STORE_IO is not None:
                # From HA 2026.11 the test harness mocks the file I/O
                # instead of _async_load: put the real I/O back.
                mocked = self._io
                self._io = _REAL_FILE_STORE_IO(
                    self.hass,
                    self.key,
                    self.path,
                    mocked._private,
                    mocked._atomic_writes,
                )

        async def _async_load(self) -> Any:
            try:
                return await self._async_load_data()
            finally:
                self._load_task = None

    config_dir = hass.config.config_dir
    hass.config.config_dir = str(tmp_path)
    try:
        with patch.object(saved_state_module, "Store", FileStore):
            assert await restarter.start()
    finally:
        hass.config.config_dir = config_dir
    await emulated.wait_states({SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF})
    assert _session_zones(emulated) is None
    assert _set_zone_requests(emulated) == []
    assert any(
        record.levelno == logging.ERROR
        and "Unrecoverable error decoding storage" in record.getMessage()
        for record in caplog.records
    )
    assert _records(caplog, SAVED_LOGGER) == []
    assert not (tmp_path / ".storage" / _key(emulated)).exists()


async def test_zones_the_hub_no_longer_has_are_ignored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """A saved zone the hub dropped gets no light and leaves the store."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    await restarter.stop()
    stored = hass_storage[_key(emulated)]["data"]
    stored["zones"]["9"] = {"on": True, "level": 70}
    del emulator.zones[SWITCH_OFF]
    await emulator.reboot(internet=False)
    assert await restarter.start()
    await _wait_reconciled(emulated)

    assert sorted(zid for zid, _p in _set_zone_requests(emulated)) == [
        SWITCH_ON,
        DIMMER_ON,
    ]
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: set(data["zones"]) == {str(SWITCH_ON), str(DIMMER_ON), str(DIMMER_OFF)},
        "pruned",
    )
    assert "9" not in data["zones"]


async def test_removing_the_entry_deletes_the_store(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
) -> None:
    emulated = emulated_setup
    await _saved_session(hass_storage, emulated)
    key = _key(emulated)
    await hass.config_entries.async_remove(emulated.entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_disabled_light_holds_nothing(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """HA does not add a disabled light: its zone is not held or re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    registry = er.async_get(hass)
    registry.async_update_entity(
        emulated.entity_id(SWITCH_ON), disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    with patch(f"{INIT_PATCH}.Hub", restarter._make_hub):  # noqa: SLF001
        assert await hass.config_entries.async_setup(emulated.entry.entry_id)
    await emulated.wait_states({DIMMER_ON: STATE_ON})
    await _wait_reconciled(emulated)
    assert _set_zone_requests(emulated) == [
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL})
    ]


# ---- visibility ----


async def test_diagnostics_show_the_store(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Zones, boot identity and save time, as loaded and as last saved."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    diag = await async_get_config_entry_diagnostics(hass, emulated.entry)
    state = diag["saved_state"]
    assert state["loaded_at_setup"] is None
    assert state["last_saved"]["zones"] == saved["data"]["zones"]
    assert state["last_saved"]["hub"]["first_system_time"] == emulator.first_system_time
    assert state["last_saved"]["saved_at"] == saved["data"]["saved_at"]

    await restarter.stop()
    assert await restarter.start()
    diag = await async_get_config_entry_diagnostics(hass, emulated.entry)
    loaded = diag["saved_state"]["loaded_at_setup"]
    assert loaded["zones"] == saved["data"]["zones"]
    assert loaded["hub"]["mcuid"] == emulator.mcuid
    assert diag["saved_state"]["to_save"]["zones"] == saved["data"]["zones"]
    assert diag["restart"]["from_saved_state"] is None


async def test_last_restart_sensor_says_the_saved_state_was_used(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    assert await restarter.start()
    await _wait_reconciled(emulated)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{EMULATED_HOST}:sensor:last_restart"
    )
    assert entity_id is not None
    attributes = hass.states.get(entity_id).attributes
    assert attributes["from_saved_state"] is True
    assert attributes["verdict"] == reboot.REBOOTED
    assert attributes["reasserted_zones"] == [
        emulated.entity_id(zid) for zid in ON_ZONES
    ]


@pytest.mark.parametrize(
    ("lost", "cap"),
    [(DIMMER_OFF, None), (SWITCH_OFF, SHORT_CAP), (SWITCH_ON, None)],
    ids=["middle", "last", "saved-on"],
)
async def test_a_lost_setup_report_does_not_block_the_session(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    lost: int,
    cap: float | None,
) -> None:
    """A zone report of the light platform never comes: still reconciled.

    The hub answers in request order, so the reply to the platform's last
    request ends the wait for a lost one before it. The last reply itself
    lost: VERDICT_CAP without a reply for the platform ends it, with a
    WARNING. Either way the new baseline is saved, so a later restart is
    not compared with the old boot. A lost zone gets no light (as in
    v1.2.0) and keeps what was saved for it.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    old_first_sync = saved["data"]["hub"]["first_system_time"]
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == lost
    )
    with patch.object(reconcile_module, "VERDICT_CAP", cap or VERDICT_CAP_DEFAULT):
        assert await restarter.start(wait=False)
        on_zones = [zid for zid in ON_ZONES if zid != lost]
        await emulated.wait_states(dict.fromkeys(on_zones, STATE_ON))
        assert emulated.state(lost) in (None, STATE_UNAVAILABLE)
        await emulator.minute()
        await _wait_reconciled(emulated, timeout=5.0)
    rule.active = False

    assert _set_zone_requests(emulated) == [
        (zid, {"Power": True, "PowerLevel": LEVEL} if zid == DIMMER_ON else {"Power": True})
        for zid in on_zones
    ]
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"]["first_system_time"] not in (None, old_first_sync),
        "the new boot saved",
    )
    assert data["hub"]["first_system_time"] == emulator.first_system_time
    expected = dict(saved["data"]["zones"][str(lost)])
    if lost == SWITCH_ON:
        # Saved on, forgotten at the restart, never re-asserted: next time.
        expected["reassert"] = True
    assert data["zones"][str(lost)] == expected
    warnings = _records(caplog, RECONCILE_LOGGER)
    missing = [
        message for message in warnings if message.startswith("127.0.0.1: no report")
    ]
    if lost == SWITCH_OFF:
        assert missing == [
            f"127.0.0.1: no report from the hub for zones [{lost}] within "
            f"{SHORT_CAP} s; their lights are created only if it comes"
        ]
    else:
        assert missing == []


async def test_a_lost_zone_list_does_not_block_the_session(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The zone list never comes: no light (as in v1.2.0), still reconciled."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ListZones"
    )
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start(wait=False)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        await emulated.wait_until(
            lambda: not _reconciler(emulated)._creating,  # noqa: SLF001
            what="the light platform done",
        )
        assert _session_zones(emulated) == {}
        await emulator.minute()
        await _wait_reconciled(emulated, timeout=5.0)
    rule.active = False
    assert all(
        emulated.state(zid) in (None, STATE_UNAVAILABLE) for zid in emulator.zones
    )
    assert _set_zone_requests(emulated) == []
    assert (
        f"127.0.0.1: no zone list from the hub within {SHORT_CAP} s; the lights "
        "are created only if it comes"
    ) in _records(caplog, RECONCILE_LOGGER)
    # What HA showed stays saved; the zones saved on are marked, to be
    # re-asserted at the next start.
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"]["first_system_time"] == emulator.first_system_time,
        "the new boot saved",
    )
    assert data["zones"] == {
        key: {**zone, "reassert": True} if zone["on"] else zone
        for key, zone in saved["data"]["zones"].items()
    }


# ---- the hub's first connections after the setup ----


class _HeldGreetingRestarter(Restarter):
    """Hold the greeting of the Hub's connections (not the test connection).

    The Hub is built in async_setup_entry only after the setup's test
    connection has authenticated and returned, so only its own connections
    are held.
    """

    hold = False

    def _make_hub(self, *args: Any, **kwargs: Any) -> Hub:
        if self.hold:
            self.emulated.emulator.hold_greeting = True
        return super()._make_hub(*args, **kwargs)


@pytest.mark.parametrize("how", ["eof", "rst", "auth-timeout"])
async def test_a_drop_before_the_first_authentication_keeps_the_saved_state(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    how: str,
) -> None:
    """The Hub's first connection ends before it authenticates.

    The light platform has not asked for anything yet: the saved zones wait
    for the next connection, which re-asserts them.
    eof: the hub closes it; rst: the firmware's abort when no JSON socket
    slot is free (Sources/Socket_Task.c:2183-2237); auth-timeout: no
    greeting before the Hub's read timeout.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    restarter = _HeldGreetingRestarter(hass, emulated)
    saved = await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    connections = len(emulator.connections)
    disconnected = emulated.event_count(Hub.EVENT_DISCONNECTED)
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)

    restarter.hold = True
    assert await restarter.start(wait=False)
    held = await emulator.wait_connection(connections + 2)
    if how == "rst":
        sock = held.writer.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    if how in ("eof", "rst"):
        await emulator.drop(connections + 2)
    await emulated.wait_hub_event(Hub.EVENT_DISCONNECTED, disconnected + 1)
    assert emulated.event_count(Hub.EVENT_AUTHENTICATED) == authenticated
    reconciler = _reconciler(emulated)
    assert reconciler._creating  # noqa: SLF001
    assert sorted(reconciler._restored_zones) == sorted(emulator.zones)  # noqa: SLF001
    emulator.release_greeting()

    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
    await emulated.wait_states(SHOWN, timeout=3.0)
    await _wait_reconciled(emulated, timeout=3.0)
    requests = [
        request
        for connection in range(connections + 1, len(emulator.connections) + 1)
        for request in _set_zone_requests(emulated, connection)
    ]
    assert requests == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)
        assert emulator.zones[zid].power and emulator.zones[zid].lamp_on
    await asyncio.sleep(10 * SAVE_DELAY)
    stored = _stored_zones(hass_storage, emulated)
    assert stored[str(SWITCH_ON)]["on"] is True
    assert stored[str(DIMMER_ON)] == {"on": True, "level": LEVEL}


# ---- a late light platform ----


@pytest.mark.parametrize(
    ("late", "seconds"),
    [("hub-replies", 50.0), ("platform-setup", 50.0), ("platform-setup", 220.0)],
    ids=["hub-replies-50", "platform-setup-50", "platform-setup-220"],
)
async def test_late_setup_reports_keep_the_saved_on_zones(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    late: str,
    seconds: float,
) -> None:
    """The light platform's zone reports come late: still re-asserted.

    R2 decides "rebooted" at once (no internet), long before the reports.
    hub-replies: the hub holds the replies to ReportZoneProperties.
    platform-setup: the light platform's setup starts late (a busy HA
    start), past VERDICT_CAP for 220 s: the session waits for the platform,
    not for a timer started at the authentication.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    log = StateLog(hass, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    connections = len(emulator.connections)
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    disconnected = emulated.event_count(Hub.EVENT_DISCONNECTED)
    rule: ReplyRule | None = None
    delay: Any = contextlib.nullcontext()
    if late == "hub-replies":
        rule = emulator.hold_replies(
            lambda _c, request: request.get("Service") == "ReportZoneProperties"
        )
    else:
        original = light_module.async_setup_entry

        async def slow_setup(*args: Any) -> None:
            await asyncio.sleep(seconds * TIME_SCALE)  # the real asyncio
            await original(*args)

        delay = patch.object(light_module, "async_setup_entry", slow_setup)

    with delay:
        assert await restarter.start(wait=False)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        await asyncio.sleep(seconds * TIME_SCALE)
        if rule is not None:
            assert _reconciler(emulated).restart_info.verdict == reboot.REBOOTED
            assert len(rule.held) == len(emulator.zones)
            await emulator.release_replies(rule)
        await emulated.wait_states(SHOWN, timeout=3.0)
        await _wait_reconciled(emulated, timeout=3.0)

    connection = connections + 2
    assert len(emulator.connections) == connection
    assert emulated.event_count(Hub.EVENT_DISCONNECTED) == disconnected
    assert _set_zone_requests(emulated, connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    for zid in ON_ZONES:
        assert STATE_OFF not in log.states(zid), log.states(zid)
        assert emulator.zones[zid].power and emulator.zones[zid].lamp_on
    await asyncio.sleep(10 * SAVE_DELAY)
    stored = _stored_zones(hass_storage, emulated)
    assert stored[str(SWITCH_ON)]["on"] is True
    assert stored[str(DIMMER_ON)] == {"on": True, "level": LEVEL}


# ---- HA's own stop, the reception time, bursts ----


async def test_ha_stop_writes_the_last_change_at_the_final_write(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
) -> None:
    """HA's stop does not unload the entry: the Store's final write saves.

    A restart announced in a session not reconciled yet is carried into
    the saved baseline, as at a disconnect.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    await emulator.drop()
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
    await emulated.wait_until(
        lambda: _session_zones(emulated) is not None, what="a new session"
    )
    with patch.object(reconcile_module, "SAVE_DELAY", 600.0):
        await emulator.wall_switch(SWITCH_OFF, True)
        await emulated.wait_states({SWITCH_OFF: STATE_ON})
        await emulator.announce_restart(ANNOUNCE_SYSTEM_RESTART)
        await emulated.wait_until(
            lambda: _reconciler(emulated)._candidate.announced_restart,  # noqa: SLF001
            what="the announcement",
        )
        assert not _stored_zones(hass_storage, emulated)[str(SWITCH_OFF)]["on"]
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
    data = _stored(hass_storage, emulated)
    assert data["zones"][str(SWITCH_OFF)] == {"on": True, "level": None}
    assert data["hub"]["announced_restart"] is True


async def test_the_saved_reception_time_survives_a_clock_change(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """HA's clock is corrected after the load: the saved baseline keeps its time.

    Saved again before the session is reconciled, the baseline is written
    with the reception time it was loaded with, not one moved by the jump.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    received = saved["data"]["hub"]["current_time_received"]
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    with _skewed_clock(-3000):
        assert await restarter.start()
    assert _session_zones(emulated) is not None
    await emulator.wall_switch(SWITCH_OFF, True)
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_OFF)]["on"],
        "the change saved",
    )
    assert _session_zones(emulated) is not None
    assert data["hub"]["current_time_received"] == received


async def test_a_burst_of_changes_is_saved_as_it_goes(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
) -> None:
    """Changes closer than SAVE_DELAY do not postpone the write past the max."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _saved_session(hass_storage, emulated)
    before = _stored(hass_storage, emulated)["saved_at"]
    with (
        patch.object(reconcile_module, "SAVE_DELAY", 0.3),
        patch.object(reconcile_module, "SAVE_MAX_DELAY", 0.6),
    ):
        power = False
        for _ in range(15):
            power = not power
            await emulator.wall_switch(SWITCH_OFF, power)
            await emulated.wait_states({SWITCH_OFF: STATE_ON if power else STATE_OFF})
            await asyncio.sleep(0.1)
        # 1.5 s of changes 0.1 s apart: written during the burst.
        assert _stored(hass_storage, emulated)["saved_at"] != before


async def test_the_late_warning_names_the_zones_of_both_caps(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A restored session drops; in the next, a judge and the baseline wait.

    The zone settled in the dropped session is decided at VERDICT_CAP
    (logged then), the held saved zones at RESTORED_VERDICT_CAP; a later
    proof names all of them as maybe still on.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    assert await restarter.start()
    assert _session_zones(emulated) is not None
    # Settled in this session, which then drops: the hub restarts again.
    await emulator.wall_switch(SWITCH_OFF, True)
    await emulated.wait_states({SWITCH_OFF: STATE_ON})
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    with (
        patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP),
        patch.object(reconcile_module, "RESTORED_VERDICT_CAP", SHORT_RESTORED_CAP),
    ):
        await emulator.reboot(internet=True)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        await emulated.wait_states(
            {SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF, SWITCH_OFF: STATE_OFF},
            timeout=5.0,
        )
        await _wait_reconciled(emulated)
        await emulator.minute()
        await emulated.wait_until(
            lambda: _reconciler(emulated).restart_info.verdict == reboot.REBOOTED,
            what="late verdict",
        )
    attic = emulated.entity_id(SWITCH_OFF)
    ids = ", ".join(emulated.entity_id(zid) for zid in ON_ZONES)
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: cannot tell whether the hub restarted since the connection "
        f"that last showed these zones (no proof within {SHORT_CAP} s); its "
        f"report wins, nothing is re-asserted; shown as reported: {attic}",
        f"127.0.0.1: cannot tell whether the hub restarted{SINCE_SAVED} (no proof "
        f"within {SHORT_RESTORED_CAP} s); its report wins, nothing is "
        f"re-asserted; shown as reported: {ids}",
        f"127.0.0.1: the hub had restarted{SINCE_SAVED} (tier R3, proof after "
        f"the {SHORT_RESTORED_CAP} s limit); nothing was re-asserted. Shown off "
        f"at the limit and maybe still on: {attic}, {ids}",
    ]


# ---- a zone saved on that the restored session did not create ----


async def _restart_without_some_lights(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated: EmulatedIntegration,
    restarter: Restarter,
    path: str,
    *,
    internet: bool = True,
) -> list[int]:
    """A joint restart (the hub reboots, lamps stay on) in which saved-on
    zones get no light. Return those zones.

    lost-report: the reply for zone 0 is lost (the last reply ends the
    wait). lost-last-report: the replies for zones 1-3 are lost (the
    watchdog ends it). lost-list: the zone list is lost. drop-after-auth:
    the connection ends before the zone list comes.
    """
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=internet)
    for zid in ON_ZONES:
        assert emulator.zones[zid].lamp_on and not emulator.zones[zid].power
    hub_connection = len(emulator.connections) + 2
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    rule: ReplyRule | None = None
    cap = VERDICT_CAP_DEFAULT
    unadopted = list(ON_ZONES)
    if path == "lost-report":
        rule = emulator.drop_replies(
            lambda _c, request: request.get("Service") == "ReportZoneProperties"
            and request.get("ZID") == SWITCH_ON
        )
        unadopted = [SWITCH_ON]
    elif path == "lost-last-report":
        rule = emulator.drop_replies(
            lambda _c, request: request.get("Service") == "ReportZoneProperties"
            and request.get("ZID") != SWITCH_ON
        )
        unadopted = [DIMMER_ON]
        cap = SHORT_CAP
    elif path == "lost-list":
        rule = emulator.drop_replies(
            lambda _c, request: request.get("Service") == "ListZones"
        )
        cap = SHORT_CAP
    elif path == "drop-after-auth":
        rule = emulator.hold_replies(
            lambda c, request: c == hub_connection
            and request.get("Service") == "ListZones"
        )
    with patch.object(reconcile_module, "VERDICT_CAP", cap):
        assert await restarter.start(wait=False)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        if path == "drop-after-auth":
            await emulator.wait_request("ListZones", connection=hub_connection)
            await emulated.wait_until(
                lambda: _reconciler(emulated)._creation_task is not None,  # noqa: SLF001
                what="platforms forwarded",
            )
            assert rule is not None
            rule.active = False
            await emulator.drop(hub_connection)
            await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 2)
        else:
            await emulated.wait_until(
                lambda: not _reconciler(emulated)._creating,  # noqa: SLF001
                timeout=3.0,
                what="the light platform done",
            )
        await emulator.minute()
        await _wait_reconciled(emulated, timeout=5.0)
    if rule is not None:
        rule.active = False
    return unadopted


@pytest.mark.parametrize(
    "path", ["lost-report", "lost-last-report", "lost-list", "drop-after-auth"]
)
async def test_a_saved_on_zone_without_light_is_reasserted_at_the_next_start(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
    path: str,
) -> None:
    """Its light was not created when the restart was found: marked.

    The next start (only HA restarts, the hub keeps its boot) creates it as
    saved and re-asserts it on "not_rebooted": the hub still believes it
    off since the restart that forgot it. Once: a third start sends nothing.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    unadopted = await _restart_without_some_lights(
        hass, hass_storage, emulated, restarter, path
    )
    names = [emulated.entity_id(zid) for zid in unadopted]
    warnings = _records(caplog, RECONCILE_LOGGER)
    assert any(
        message.endswith(
            f"; not created, re-asserted at the next start: {', '.join(names)}"
        )
        for message in warnings
    ), warnings
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: all(data["zones"][str(zid)].get("reassert") for zid in unadopted),
        "the marks saved",
    )
    assert data["hub"]["first_system_time"] == emulator.first_system_time
    for zid in unadopted:
        assert not emulator.zones[zid].power and emulator.zones[zid].lamp_on

    # An HA restart: the hub keeps its boot.
    await restarter.stop()
    caplog.clear()
    log = StateLog(hass, emulated)
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    expected = [
        (zid, {"Power": True, "PowerLevel": LEVEL} if zid == DIMMER_ON else {"Power": True})
        for zid in unadopted
    ]
    assert _set_zone_requests(emulated, connection) == expected
    for zid in unadopted:
        assert STATE_OFF not in log.states(zid), log.states(zid)
        assert emulated.state(zid) == STATE_ON
        assert emulator.zones[zid].power and emulator.zones[zid].lamp_on
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.NOT_REBOOTED, reboot.TIER_FIRST_SYNC)
    assert info.reasserted_zones == names
    assert info.from_saved_state is True
    assert _records(caplog, RECONCILE_LOGGER) == [
        "127.0.0.1: re-asserted from the state saved before the HA restart or "
        "entry reload, for lights the hub forgot at an earlier restart: "
        f"{', '.join(names)}; failed: none"
    ]
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: not any(
            data["zones"][str(zid)].get("reassert") for zid in unadopted
        ),
        "the marks dropped",
    )
    # The hub believes them on again: an off from HA really turns them off.
    zid = unadopted[0]
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(zid))
    await emulated.wait_states({zid: STATE_OFF})
    assert emulator.rf(zid)[-1].transmitted is True
    assert not emulator.zones[zid].lamp_on

    # A third start sends nothing more.
    await _call_light(hass, SERVICE_TURN_ON, emulated.entity_id(zid))
    await emulated.wait_states({zid: STATE_ON})
    await restarter.stop()
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == []


@pytest.mark.parametrize("newer", ["wall-switch", "all-off", "other-hub"])
async def test_a_marked_zone_is_not_reasserted_after_newer_news(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    newer: str,
) -> None:
    """Something newer than the restart that forgot the zone: nothing sent.

    wall-switch: the zone (without a light) is switched off at the wall
    while HA is up. all-off: All Off is called while HA is up. other-hub:
    at the next start the hub has another MCUID (R0, "unknown").
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _restart_without_some_lights(
        hass, hass_storage, emulated, restarter, "lost-report"
    )
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_ON)].get("reassert"),
        "the mark saved",
    )
    if newer == "wall-switch":
        await emulator.wall_switch(SWITCH_ON, False)
        data = await _wait_saved(
            hass_storage,
            emulated,
            lambda data: data["zones"][str(SWITCH_ON)] == {"on": False, "level": None},
            "the wall switch saved",
        )
    elif newer == "all-off":
        await hass.services.async_call(DOMAIN, "all_off", blocking=True)
        data = await _wait_saved(
            hass_storage,
            emulated,
            lambda data: not data["zones"][str(SWITCH_ON)].get("reassert"),
            "the mark dropped",
        )
    await restarter.stop()
    if newer == "other-hub":
        emulator.mcuid = OTHER_MCUID
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == []
    assert emulated.state(SWITCH_ON) == STATE_OFF
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_ON)] == {"on": False, "level": None},
        "the hub's report saved, without a mark",
    )


async def test_a_disabled_light_is_not_marked(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """The zone list is lost: the disabled light among the saved-on ones is
    not marked (HA would never add it)."""
    emulated = emulated_setup
    registry = er.async_get(hass)
    registry.async_update_entity(
        emulated.entity_id(SWITCH_ON), disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await _restart_without_some_lights(
        hass, hass_storage, emulated, restarter, "lost-list"
    )
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(DIMMER_ON)].get("reassert"),
        "the mark saved",
    )
    assert "reassert" not in data["zones"][str(SWITCH_ON)]


@pytest.mark.parametrize("emulator_options", [{"internet": False}], ids=["no-internet"])
async def test_a_saved_on_zone_without_light_after_unknown_is_not_marked(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """"unknown" at the cap: the reports win, so nothing is marked (README).

    An unsynced saved baseline and no minute tick before the cap.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    await _unsynced_saved_session(hass_storage, emulated)
    await restarter.stop()
    await emulator.reboot(internet=False)
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start(wait=False)
        await emulated.wait_states({DIMMER_ON: STATE_OFF}, timeout=5.0)
        await _wait_reconciled(emulated)
    rule.active = False
    assert _reconciler(emulated).restart_info.verdict == reboot.UNKNOWN
    await asyncio.sleep(10 * SAVE_DELAY)
    zones = _stored_zones(hass_storage, emulated)
    assert zones[str(SWITCH_ON)] == {"on": True, "level": None}
    assert _set_zone_requests(emulated) == []


async def _marked_switch(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Zone 0 (saved on) left without a light by a restart: marked."""
    await _restart_without_some_lights(
        hass, hass_storage, emulated, restarter, "lost-report"
    )
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_ON)].get("reassert"),
        "the mark saved",
    )


async def test_news_before_the_verdict_keeps_a_zone_from_being_marked(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Power broadcast after the light platform gave up, before "rebooted".

    The hub shows the zone: it is not forgotten, so it is not marked, and a
    later off at the wall while HA is down is not reversed.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    assert await restarter.start(wait=False)
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
    await emulated.wait_until(
        lambda: not _reconciler(emulated)._creating,  # noqa: SLF001
        timeout=3.0,
        what="the light platform done",
    )
    rule.active = False
    await emulator.wall_switch(SWITCH_ON, True)
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _reconciler(emulated)._reassert == set()  # noqa: SLF001
    assert not any("not created" in message for message in _records(caplog, RECONCILE_LOGGER))
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["zones"][str(SWITCH_ON)] == {"on": True, "level": None}
        and data["hub"]["first_system_time"] == emulator.first_system_time,
        "saved without a mark",
    )
    await restarter.stop()
    emulator.set_zone(SWITCH_ON, power=False)  # at the wall, HA down
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == []
    assert not emulator.zones[SWITCH_ON].lamp_on


async def test_all_off_that_does_not_reach_the_hub_keeps_the_mark(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """All Off while this hub is unreachable sends it nothing: still marked."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _marked_switch(hass, hass_storage, emulated, restarter)
    async with emulator.offline():
        await emulated.wait_until(lambda: not emulated.hub.authenticated)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "all_off", blocking=True)
        assert _reconciler(emulated)._reassert == {SWITCH_ON}  # noqa: SLF001
        await restarter.stop()
    assert emulator.requests("TriggerRampAllCommand") == []
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == [(SWITCH_ON, {"Power": True})]
    assert emulated.state(SWITCH_ON) == STATE_ON
    assert emulator.zones[SWITCH_ON].power and emulator.zones[SWITCH_ON].lamp_on


async def test_another_hub_while_ha_is_up_drops_the_marks(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """A reconnection finds another MCUID (R0): its zone is not re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _marked_switch(hass, hass_storage, emulated, restarter)
    emulator.mcuid = OTHER_MCUID
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    await emulator.drop()
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.UNKNOWN, reboot.TIER_MCUID)
    assert _reconciler(emulated)._reassert == set()  # noqa: SLF001
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: "reassert" not in data["zones"][str(SWITCH_ON)],
        "the mark dropped",
    )
    await restarter.stop()
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == []


async def test_another_hub_at_the_next_start_drops_the_marks(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """The restored session finds another MCUID while the zone is again
    without a light: the mark is dropped, not carried to that hub."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _marked_switch(hass, hass_storage, emulated, restarter)
    await restarter.stop()
    emulator.mcuid = OTHER_MCUID
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    assert await restarter.start(wait=False)
    await emulated.wait_states({DIMMER_ON: STATE_ON})
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    rule.active = False
    info = _reconciler(emulated).restart_info
    assert (info.verdict, info.tier) == (reboot.UNKNOWN, reboot.TIER_MCUID)
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: "reassert" not in data["zones"][str(SWITCH_ON)],
        "the mark dropped",
    )
    await restarter.stop()
    connection = len(emulator.connections) + 2
    assert await restarter.start()
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    assert _set_zone_requests(emulated, connection) == []


async def test_a_marked_zone_not_reported_in_a_later_session_is_in_doubt(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Next start: the marked zone is held, the connection drops; in the next
    session it has not reported when "not_rebooted" comes. An off from HA is
    sent as on, then off, so that the hub transmits it."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _marked_switch(hass, hass_storage, emulated, restarter)
    await restarter.stop()
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    assert await restarter.start()
    reconciler = _reconciler(emulated)
    assert emulated.state(SWITCH_ON) == STATE_ON
    hub_connection = len(emulator.connections) + 1
    rule = emulator.hold_replies(
        lambda c, request: c == hub_connection
        and request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_ON
    )
    await emulator.drop()
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 2)
    await emulator.wait_request("ReportZoneProperties", connection=hub_connection)
    await emulator.minute()
    await emulated.wait_until(
        lambda: reconciler._session is not None  # noqa: SLF001
        and reconciler._session.verdict == reboot.NOT_REBOOTED,  # noqa: SLF001
        what="not_rebooted",
    )
    await _call_light(hass, SERVICE_TURN_OFF, emulated.entity_id(SWITCH_ON))
    await emulator.release_replies(rule)
    await _wait_reconciled(emulated, timeout=5.0)
    await emulated.wait_states({SWITCH_ON: STATE_OFF})
    assert _set_zone_requests(emulated, hub_connection) == [
        (SWITCH_ON, {"Power": True}),
        (SWITCH_ON, {"Power": False}),
    ]
    assert not emulator.zones[SWITCH_ON].lamp_on


async def test_a_marked_reassert_joins_the_next_restart_report(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A marked zone re-asserted in a session that dropped before it was
    reconciled; the hub then restarts. One WARNING and one list for both."""
    emulated = emulated_setup
    emulator = emulated.emulator
    await _marked_switch(hass, hass_storage, emulated, restarter)
    await restarter.stop()
    caplog.clear()
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_OFF
    )
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    assert await restarter.start(wait=False)
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
    await emulated.wait_states({SWITCH_ON: STATE_ON, DIMMER_ON: STATE_ON})
    await emulator.minute()
    reconciler = _reconciler(emulated)
    await emulated.wait_until(
        lambda: reconciler._reasserted_marked[0],  # noqa: SLF001
        what="the marked re-assert",
    )
    rule.active = False
    await emulator.reboot(internet=True)
    await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 2)
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    names = [emulated.entity_id(zid) for zid in ON_ZONES]
    assert reconciler.restart_info.reasserted_zones == names
    warnings = [
        message
        for message in _records(caplog, RECONCILE_LOGGER)
        if "re-asserted" in message
    ]
    assert warnings == [
        "127.0.0.1: the hub restarted (tier R3) and forgot the zone states; "
        "re-asserted from the state saved before the HA restart or entry "
        f"reload: {', '.join(names)}; failed: none"
    ]


async def test_a_light_created_after_the_watchdog_is_not_marked(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The replies come after the watchdog gave up: the lights exist, so
    they are re-asserted as usual and not named or marked."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    hub_connection = len(emulator.connections) + 2
    rule = emulator.hold_replies(
        lambda c, request: c == hub_connection
        and request.get("Service") == "ReportZoneProperties"
    )
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start(wait=False)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        await emulated.wait_until(
            lambda: not _reconciler(emulated)._creating,  # noqa: SLF001
            timeout=3.0,
            what="the watchdog",
        )
        await emulator.release_replies(rule)
        await emulated.wait_states(SHOWN)
        await emulator.minute()
        await _wait_reconciled(emulated, timeout=5.0)
    assert _reconciler(emulated)._reassert == set()  # noqa: SLF001
    assert _set_zone_requests(emulated, hub_connection) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    assert not any(
        "not created" in message for message in _records(caplog, RECONCILE_LOGGER)
    )


async def test_a_reply_after_the_watchdog_and_the_verdict_is_shown_as_reported(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Limit (README): no internet, so R2 decides at once; the light
    platform's replies come only after VERDICT_CAP without any reply, on a
    connection that stays up. The session is reconciled by then: the lights
    are created as the hub reports them (off), and nothing is re-asserted."""
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=False)
    hub_connection = len(emulator.connections) + 2
    rule = emulator.hold_replies(
        lambda c, request: c == hub_connection
        and request.get("Service") == "ReportZoneProperties"
    )
    authenticated = emulated.event_count(Hub.EVENT_AUTHENTICATED)
    with patch.object(reconcile_module, "VERDICT_CAP", SHORT_CAP):
        assert await restarter.start(wait=False)
        await emulated.wait_hub_event(Hub.EVENT_AUTHENTICATED, authenticated + 1)
        await _wait_reconciled(emulated, timeout=3.0)
        assert _reconciler(emulated).restart_info.verdict == reboot.REBOOTED
        await emulator.release_replies(rule)
        await emulated.wait_states(
            {SWITCH_ON: STATE_OFF, DIMMER_ON: STATE_OFF}, timeout=3.0
        )
    assert _set_zone_requests(emulated, hub_connection) == []
    assert emulator.zones[SWITCH_ON].lamp_on
