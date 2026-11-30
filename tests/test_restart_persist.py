"""Light states kept across a Home Assistant restart or an entry reload.

End to end on the real hub.py against LC7001Emulator. An HA restart is an
unload of the config entry and a new setup of the same entry: a new Hub and
a new Reconciler, with only the store (hass_storage) carried over. A power
cut is the same, with the store as the last debounced write left it.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_STATE_CHANGED,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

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
    EmulatedIntegration,
)
from .lc7001_emulator import DIMMER, SWITCH, EmulatedZone, ReplyRule

RECONCILE_LOGGER = "custom_components.legrand_rflc.reconcile"
SAVED_LOGGER = "custom_components.legrand_rflc.saved_state"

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
        f"127.0.0.1: the hub had restarted (tier R3, proof after the "
        f"{SHORT_RESTORED_CAP} s limit); nothing was re-asserted. Shown off at the "
        f"limit and maybe still on: {ids}",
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
async def test_baseline_never_synced_counters_decide(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """Saved before the hub ever synced: a tick before the cap decides (R4)."""
    emulated = emulated_setup
    emulator = emulated.emulator
    for _ in range(3):
        await emulator.minute()
    await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"] is not None
        and data["hub"]["malloc_count"]
        and data["zones"][str(SWITCH_ON)]["on"],
        "an unsynced baseline saved",
    )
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


async def test_a_lost_setup_report_does_not_block_the_session(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    emulated_setup: EmulatedIntegration,
    restarter: Restarter,
) -> None:
    """A zone report of the light platform never comes: still reconciled.

    The session waits for the platform's reports as long as a refresh waits
    for its own (twice REFRESH_RETRY), then settles: the new baseline is
    saved, so a later restart is not compared with the old boot.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    saved = await _saved_session(hass_storage, emulated)
    old_first_sync = saved["data"]["hub"]["first_system_time"]
    await restarter.stop(power_cut={"storage": hass_storage, "stored": saved})
    await emulator.reboot(internet=True)
    rule = emulator.drop_replies(
        lambda _c, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == SWITCH_OFF
    )
    assert await restarter.start(wait=False)
    await emulated.wait_states({SWITCH_ON: STATE_ON, DIMMER_ON: STATE_ON})
    assert emulated.state(SWITCH_OFF) is None or emulated.state(
        SWITCH_OFF
    ) in (STATE_UNAVAILABLE,)
    await emulator.minute()
    await _wait_reconciled(emulated, timeout=5.0)
    rule.active = False

    assert _set_zone_requests(emulated) == [
        (SWITCH_ON, {"Power": True}),
        (DIMMER_ON, {"Power": True, "PowerLevel": LEVEL}),
    ]
    data = await _wait_saved(
        hass_storage,
        emulated,
        lambda data: data["hub"]["first_system_time"] not in (None, old_first_sync),
        "the new boot saved",
    )
    assert data["hub"]["first_system_time"] == emulator.first_system_time
    # The zone without a light keeps what was saved for it.
    assert data["zones"][str(SWITCH_OFF)] == {"on": False, "level": None}
