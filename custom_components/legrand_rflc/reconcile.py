"""Bring the light entities up to date after each (re)authentication.

One Reconciler per config entry. It is created before hub.loop() starts and
lives as long as the entry; the light entities register with it.

Sessions and markers
--------------------
Every frame that tells something about the hub's boot (reboot.update: the
ReportSystemProperties reply, pings, the minute broadcasts, debug frames) is
read into a reboot.Marker.

* The first session after HA start or an entry reload has no baseline: the
  hub's reports are used as they are, the session is trusted at once, and
  its frames update the baseline live.
* From a disconnect on, frames go into a candidate marker instead. A later
  session is unreconciled: the verdict reboot.decide(baseline, candidate) is
  evaluated at authentication and after every marker frame, until it
  decides or VERDICT_CAP turns it into "unknown".
* The candidate replaces the baseline only when the session is reconciled:
  verdict final, refresh finished, and no zone held or being re-asserted.
  A session that drops before that leaves the baseline untouched, so the
  next one is compared with the last trusted session; a restart announced
  in the dropped session is carried into the baseline (the reset after it
  is unconditional). Once reconciled, the session is trusted and its frames
  update the baseline live (a sync within the boot is an update).
* A zone that such a dropped session settled (a report applied, a
  ZonePropertiesChanged with Power, an HA command that wrote a message, an
  all_on/all_off called, a re-assert confirmed) is judged in the next
  session against that session instead, with one _Judge per such session:
  a restart before it says nothing about what the hub knows of the zone
  since. "not_rebooted" (and R0) against the baseline holds for these too;
  an undecided judge at the cap lets the report win.
* A restart is logged once, when a session is reconciled, with the
  re-asserts of every session that judged it (_Report): a session that
  finds it again against the same baseline after a drop adds to it.
* After an "unknown" at the cap, decide() keeps running against the old
  baseline: a late proof of a restart sends nothing and logs one WARNING.

Holds
-----
"rebooted" is the only verdict that transmits (but see "Zones the hub
forgot before an HA restart" below). In an unreconciled session,
a zone HA shows on whose report is the boot default (Power false, and
PowerLevel 100 for a dimmer, Sources/Zones.c:31-35) is held: the report is
not written and HA keeps showing it on. Every other report is applied at
once (zones HA shows off; reports on at any level; a dimmer off at another
level, which needs a command since the boot, Sources/Socket_Task.c:
10236-10247, though maybe one that sent no RF, Sources/RFM100_Tasks.c:
2730-2749). Once both the verdict and the zone's report are known:
rebooted queues a re-assert, not_rebooted and unknown apply the report.
Newer information ends a hold or a queued re-assert and wins: HA's own
all_on/all_off when it is called (EVENT_CALL_SERVICE is fired before the
service handler writes TriggerRampAllCommand), an HA command for the
zone, or a ZonePropertiesChanged for the zone that carries Power (a wall
switch, another client).

A zone that HA showed on, whose verdict was "rebooted" and that never
reported in that session (its replies lost) is in doubt once the session
is reconciled: the hub may believe it off since the boot. Nothing is sent
for it on its own, but an off from HA stays on-then-off until a hub frame
shows the zone (a ZonePropertiesChanged with Power, or a report other than
the boot default).

While a zone's hub state is in doubt, an on from HA waits until the hub
shows the zone on, and an off meanwhile waits for the same Power true: an
on and an off queued together in the hub's RF task transmit neither
(Sources/RFM100_Tasks.c:2065-2089, 2712-2735). After a "not_rebooted"
verdict a zone that has not reported yet is not in doubt.

The hub answers in request order (Sources/Socket_Task.c:3258-3303), so a
refresh report asked for before an HA command shows the hub before that
command and arrives before its broadcast. If the command changes the
Power the hub believes, or is an on-then-off, that broadcast follows: the
report (every one asked for before the command, if the refresh asked
again) is kept back rather than shown for a moment, and applied only if
the command fails or if it shows the Power the command set.

Re-asserts run one zone at a time in one worker: SetZoneProperties Power
true (and the remembered PowerLevel for a dimmer), never RampRate, never
TriggerRampAllCommand, one attempt. The firmware drops an off for a zone it
believes off (Sources/RFM100_Tasks.c:2730-2735), so without the re-assert
a later off would leave the lamp on.

Tasks
-----
The refresh, the cap and the re-assert worker are background tasks of the
config entry, created with eager_start=False. The hub event handlers run in
the Hub's frame reader: they only update state and schedule tasks, never
wait. EVENT_DISCONNECTED cancels every task and schedules nothing, so the
disconnect that hub.cancel() causes at unload starts no work. HA's stop
shuts the Reconciler down as an unload does, since the hub connection
outlives the tasks HA cancels. Every wait goes through the module-level
asyncio name, so the tests can scale it.

Restart info (for a sensor and diagnostics): restart_info and
async_add_listener().

Saved state (saved_state.py)
----------------------------
What HA shows of each zone and the trusted baseline are written to a Store
(debounced by SAVE_DELAY, at most SAVE_MAX_DELAY late; at an unload; a
pending write at HA's stop), so that they survive an HA restart or an
entry reload. A change is saved when what HA shows changes
(held zones are shown on), and the baseline when its boot identity changes
(MCUID, firstSystemTime, announced restart, clock synced or not) or a
session is reconciled; the counters and clock ride along. A baseline saved
with older counters or an older CurrentTime than the hub has now can only
make R4 decide less, and R2 allow a longer time since it.

When the entry is set up with a saved baseline, the first session is not
trusted at once: it is compared with that baseline like a reconnection.
The light platform creates the entities in that session, from their
reports: adopt() is called before each entity is added. A zone saved on
whose report is the boot default is created as saved (on, at the saved
level) and held; once its entity is registered, the verdict decides it as
above ("rebooted" re-asserts it, any other verdict applies the report).
Every other zone is created as the hub reports it.

The session is not reconciled before the platform has handled its zone
reports (zones_created), however late they come: a zone adopted after
that would be created as reported. (A reply that comes after the
watchdog below, while the session is still waiting for its verdict, is
still adopted as saved.) The hub answers in request order, so
the reply to the platform's last request ends it; when that reply (or
the zone list) is lost, nothing more comes, and VERDICT_CAP without a
reply for the platform ends it (_async_watch_creation, from the time the
platforms are set up). A disconnect after an authentication ends it too
(the platform's missing replies will not come); one before the first
authentication does not (the platform has not asked yet).

Zones the hub forgot before an HA restart: a zone saved on that the
restored session found "rebooted" but never created (its report or the
zone list lost, or the connection dropped first) was never re-asserted,
and the new baseline is the boot that forgot it. It is saved with
"reassert" (self._reassert). At the next setup it is created as saved and
held; "rebooted" or "not_rebooted" re-asserts it (the hub still believes
it off since that restart), "unknown" (another hub, or no proof) lets the
report win. Anything newer about the zone drops the mark: a report other
than the boot default, a ZonePropertiesChanged with Power (also without a
light: what HA would show is saved), an HA command, all_on/all_off sent
while this hub is connected, the re-assert attempt itself; also a
session found "unknown" by R0 (another hub). Newer news of the same kind
between the end of the creation and the verdict keeps the zone from being
marked. A disabled light or a zone the hub no longer lists is not marked.
While HA stays up, a marked zone with a light is in doubt like a zone
judged "rebooted" (see command()).

R0, R3 and R4 compare per-boot values of the hub and hold across an HA
restart. R1 holds as a saved flag (the reset after an announcement is
unconditional). R2 compares the hub's seeded uptime with the time since
the baseline's CurrentTime, which across a restart is measured with HA's
wall clock (saved_state.marker_from_dict). While the baseline is the saved
one and has a firstSystemTime, the cap is RESTORED_VERDICT_CAP instead of
VERDICT_CAP: R3 decides at the hub's first BroadcastDiagnostics, which a
hub without internet sends late. A saved baseline that never synced
(firstSystemTime 0) has the normal cap: only R4 could decide it, and only
"rebooted", so a longer wait would hold the zones as long after every
HA-only restart while the hub has no time sync; "unknown" then lets the
reports win, as after a reconnection, and a later proof only logs.

The hub's debug frames are logged: a restart announcement (reboot.
restart_kind) at WARNING, once per kind and connection, every other one
at DEBUG.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections import deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Protocol

from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    EVENT_CALL_SERVICE,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import reboot
from .const import (
    COMMAND_TIMEOUT,
    DOMAIN,
    REASSERT_CONFIRM,
    REFRESH_RETRY,
    RESTORED_VERDICT_CAP,
    SAVE_DELAY,
    SAVE_MAX_DELAY,
    VERDICT_CAP,
)
from .hub import Hub
from .saved_state import SavedState, SavedZone, StateStore, snapshot
from .services import SERVICE_ALL_OFF, SERVICE_ALL_ON

if TYPE_CHECKING:
    from .const import LegrandRFLCConfigEntry

_LOGGER: Final = logging.getLogger(__name__)

# BroadcastDiagnostics error counters kept in the restart info; a counter
# is sent only when nonzero (Sources/Event_Task.c:412-414, 418-420, 476-478).
DIAGNOSTIC_ERRORS: Final = (
    "rfm100MsgAllocErr:",
    "socketMonMsgAllocErr:",
    "no_json_msg_slot:",
)
_BROADCAST_DIAGNOSTICS: Final = "BroadcastDiagnostics"

# The tasks a watchdog frame can name: only the two cloud tasks feed the
# watchdog (Includes/typedefs.h:44-60, Sources/Eliot_MQTT_Task.c:1473,
# Sources/Eliot_REST_Task.c:2730).
_WATCHDOG_TASKS: Final = {15: "cloud MQTT task", 16: "cloud REST task"}

# Log suffix of a verdict against the baseline saved before an HA restart or
# an entry reload.
_SINCE_SAVED: Final = " since the state saved before the HA restart or entry reload"

# Per-session state of a zone.
_NEW: Final = "new"  # no report yet in this session
_HELD: Final = "held"  # boot-default report kept back until the verdict
_QUEUED: Final = "queued"  # re-assert queued
_REASSERTING: Final = "reasserting"  # re-assert in flight
_DONE: Final = "done"  # decided: later reports are applied as they come
_PENDING: Final = frozenset({_HELD, _QUEUED, _REASSERTING})


class ZoneEntity(Protocol):
    """What the Reconciler needs from a light entity."""

    entity_id: str

    @property
    def is_on(self) -> bool | None:
        """What HA shows."""

    def is_boot_default(self, properties: Mapping[str, Any]) -> bool:
        """True for the PropertyList every zone has after a hub boot."""

    def apply_report(self, message: Mapping[str, Any]) -> None:
        """Apply a zone report and write the state."""

    def set_properties(self, message: Mapping[str, Any]) -> None:
        """Apply a zone report or broadcast without writing the state.

        For an entity that is not added yet: its first write follows.
        """

    def restore(self, saved: SavedZone) -> None:
        """Show what was saved, without writing the state (not added yet)."""

    def reassert_message(self) -> dict[str, Any]:
        """SetZoneProperties Power true (and the remembered level)."""

    def expect_power_on(self) -> asyncio.Future[bool]:
        """A future set to True when the hub next shows the zone on."""

    def forget_power_on(self, future: asyncio.Future[bool]) -> None:
        """Stop resolving future; set it to False if still pending."""

    def resolve_power_on(self, message: Mapping[str, Any]) -> None:
        """Resolve the expect_power_on() futures if message shows it on."""


@dataclass(slots=True)
class OnThenOff:
    """An off that must be sent as on-then-off (see light.py).

    confirmation is the future of a Power true already on its way, to
    wait for instead of sending step 1 again: the in-flight re-assert's,
    or that of an HA command for the zone that waits for it (a ConfirmOn,
    or another off's step 1). None: send step 1.
    """

    confirmation: asyncio.Future[bool] | None = None


@dataclass(slots=True)
class ConfirmOn:
    """An on for a zone the hub may believe off (see light.py).

    The command waits until the hub shows the zone on, and an off for the
    zone meanwhile waits for the same Power true: queued in the hub's RF
    task behind the on, the off would cancel it, because a queued message
    carries no target (Sources/RFM100_Tasks.c:2065-2089, 2712-2735).
    """


@dataclass(slots=True)
class RestartInfo:
    """What the integration knows about the hub's restarts."""

    # Estimated start of the hub's current boot (reboot.boot_estimate).
    boot_estimate: datetime | None = None
    # Last verdict (reboot.REBOOTED, NOT_REBOOTED, UNKNOWN) and its tier
    # (None for "unknown" at the cap), and when it was reached.
    verdict: str | None = None
    tier: str | None = None
    detected_at: datetime | None = None
    # Entity ids re-asserted after the last detected restart, and those
    # whose re-assert failed or was not confirmed.
    reasserted_zones: list[str] = field(default_factory=list)
    failed_reasserts: list[str] = field(default_factory=list)
    # True if the last verdict compared the hub with the state saved before
    # an HA restart or an entry reload (and so its re-asserts used that
    # state), False if with the state kept while HA stayed up; None before
    # any verdict.
    from_saved_state: bool | None = None
    # When the last "All task counters are normal" frame arrived.
    watchdog_normal_at: datetime | None = None
    # DIAGNOSTIC_ERRORS of the last BroadcastDiagnostics (absent = 0);
    # None until one arrives.
    diagnostic_errors: dict[str, int] | None = None


@dataclass(slots=True)
class _Judge:
    """The verdict for zones settled in a session that dropped.

    Such a zone is judged with decide(marker, candidate), marker being the
    candidate of the session that last settled it: whether the hub
    restarted since then, not since the baseline.
    """

    marker: reboot.Marker
    # The number of that session (_Session.number).
    number: int
    verdict: str | None = None
    tier: str | None = None


@dataclass(slots=True)
class _Report:
    """A restart found since the last trusted session, not yet reported.

    It outlives a session that drops before its re-asserts are done, so
    the next session that judges the same restart adds to it: one WARNING
    per restart, with every zone re-asserted for it.
    """

    tier: str | None
    # The number of the session that found it (_Session.number).
    number: int
    # Found against the baseline saved before an HA restart or entry reload.
    saved: bool = False
    reasserted: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Session:
    """Reconciliation state of one unreconciled session."""

    candidate: reboot.Marker
    zones: dict[int, str]
    # Counts the authentications of this Reconciler: later sessions have
    # higher numbers.
    number: int
    # The verdict against the baseline.
    verdict: str | None = None
    tier: str | None = None
    # The zones settled in a session that dropped, and their judges; every
    # other zone is judged against the baseline.
    judges: dict[int, _Judge] = field(default_factory=dict)
    others: list[_Judge] = field(default_factory=list)
    refresh_done: bool = False
    # Held reports by zone ID.
    held: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    queue: deque[int] = field(default_factory=deque)
    in_flight: int | None = None
    confirmation: asyncio.Future[bool] | None = None
    # Refresh requests written per zone and not answered by a report yet.
    outstanding: dict[int, int] = field(default_factory=dict)
    # Compared with the baseline saved before an HA restart or entry reload.
    restored: bool = False
    # The light platform is still creating the entities of this session
    # (see Reconciler.adopt): not reconciled before it is done.
    creating: bool = False
    # The Power of an all_on/all_off called in this session: a zone whose
    # entity is created after it is created as the hub reports it.
    ramp_all: bool | None = None


@dataclass(slots=True)
class _Superseded:
    """An HA command sent while the zone's refresh report was on the way.

    The hub answers in request order (Sources/Socket_Task.c:3258-3303), so
    that report shows the hub before the command.
    """

    # The command's plan was on-then-off, and the Power it sets.
    on_then_off: bool
    power: bool
    # How many of the zone's refresh reports were still on the way when
    # the command was sent: those show the hub before it.
    older: int = 1
    # The last of them, once it arrived and was kept back.
    kept: Mapping[str, Any] | None = None


def _verdict(session: _Session, zid: int) -> str | None:
    """The verdict that judges zone zid: its judge's, else the baseline's."""
    judge = session.judges.get(zid)
    return session.verdict if judge is None else judge.verdict


def _in_doubt_plan(off: bool) -> OnThenOff | ConfirmOn:
    """The plan of an HA command for a zone whose hub state is in doubt."""
    return OnThenOff() if off else ConfirmOn()


def _shown_on(future: asyncio.Future[bool]) -> bool:
    """True if future (from expect_power_on) says the hub showed the zone on."""
    return (
        future.done()
        and not future.cancelled()
        and future.exception() is None
        and future.result()
    )


def _identity(marker: reboot.Marker) -> tuple[Any, ...]:
    """What, when it changes in the baseline, is worth a save at once.

    The counters and CurrentTime change every minute; saved older, they
    only make R4 and R2 more cautious (see the module docstring).
    """
    return (
        marker.mcuid,
        marker.first_system_time,
        marker.announced_restart,
        marker.effective_tz,
        marker.current_time is not None
        and marker.current_time >= reboot.VALID_TIME_MIN,
    )


@callback
def _is_ramp_all(data: Mapping[str, Any]) -> bool:
    """EVENT_CALL_SERVICE filter: this integration's all_on or all_off."""
    return data.get(ATTR_DOMAIN) == DOMAIN and data.get(ATTR_SERVICE) in (
        SERVICE_ALL_ON,
        SERVICE_ALL_OFF,
    )


class Reconciler:
    """Refresh the light zones after authentication; handle hub restarts."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LegrandRFLCConfigEntry,
        hub: Hub,
        *,
        saved: SavedState | None = None,
        store: StateStore | None = None,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._hub = hub
        self._store = store
        # The state loaded at setup (None: no store, or not usable).
        self._loaded = saved
        # What HA shows of each zone, kept for the store; starts with what
        # was saved, so that a zone whose light is not created (yet) keeps
        # its saved state.
        self._shown: dict[int, SavedZone] = {} if saved is None else dict(saved.zones)
        # The saved zones that the first session can still adopt.
        self._restored_zones: dict[int, SavedZone] = {}
        # True while the baseline is the one loaded from the store.
        self._baseline_saved = False
        # The boot identity of the baseline last saved (see _identity).
        self._saved_identity: tuple[Any, ...] | None = None
        # The light platform creates the entities in the first session;
        # set once it is done (or will not be).
        self._creating = True
        # Ends the creation if the hub stops answering the platform (see
        # platforms_forwarded); set at each of its replies.
        self._creation_task: asyncio.Task[None] | None = None
        self._creation_progress = asyncio.Event()
        # The zones the hub listed, and those whose reply the platform got.
        self._listed: list[int] | None = None
        self._handled: set[int] = set()
        # Zones saved on that the hub forgot at a restart and that were
        # never re-asserted (see the module docstring); saved.
        self._reassert: set[int] = set()
        # Saved-on zones the light platform did not create in the restored
        # session (set when the creation ends).
        self._unadopted: set[int] = set()
        # Marked zones re-asserted when no restart is being reported: their
        # entity ids, re-asserted and failed, for one WARNING.
        self._reasserted_marked: tuple[list[str], list[str]] = ([], [])
        # True from the first authentication on: the platforms are set up
        # then, so a disconnect before it ends no creation.
        self._authenticated_once = False
        # Entities adopted (adopt()) and not registered yet.
        self._adopting: dict[int, ZoneEntity] = {}
        # Light entities by zone ID.
        self._entities: dict[int, ZoneEntity] = {}
        # Zones of the running refresh whose report has not arrived yet.
        self._waiting: set[int] = set()
        self._all_reported = asyncio.Event()
        self._refresh_task: asyncio.Task[None] | None = None
        self._cap_task: asyncio.Task[None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._shut_down = False
        # Marker of the last trusted session; None before the first one.
        self._baseline: reboot.Marker | None = None
        # True while frames update the baseline live.
        self._trusted = False
        # Marker of the session that is not trusted (yet).
        self._candidate = reboot.Marker()
        self._session: _Session | None = None
        # Zone ID -> candidate of the last unreconciled session in which
        # HA settled the zone (a report applied, a Power broadcast, an HA
        # command that wrote a message, an all_on/all_off called, a
        # re-assert confirmed); cleared once a session is reconciled.
        self._settled: dict[int, tuple[reboot.Marker, int]] = {}
        self._report: _Report | None = None
        self._sessions = 0
        # After "unknown" at the cap: (old baseline, entity ids whose
        # report was applied at the cap, the cap, whether the baseline was
        # the saved one) for a late proof.
        self._late: tuple[reboot.Marker, list[str], float, bool] | None = None
        self._restart = RestartInfo()
        self._listeners: list[Callable[[], None]] = []
        # Restart announcements (reboot.restart_kind) logged on this
        # connection: the hub repeats some until it resets.
        self._announced: set[str] = set()
        # Commands sent while the zone's report was on the way, by zone ID,
        # until a newer frame or the command's end (see zone_report).
        self._superseded: dict[int, _Superseded] = {}
        # Zones in doubt after a restart (see command()): HA showed them on,
        # their verdict was "rebooted", and they had not reported when that
        # session was reconciled. Kept across sessions until a hub frame
        # shows the zone.
        self._in_doubt: set[int] = set()
        # Zone ID -> the Power true that an HA command for the zone waits
        # for (a ConfirmOn, or step 1 of an on-then-off), while it waits.
        self._pending_on: dict[int, asyncio.Future[bool]] = {}
        if saved is not None and saved.marker is not None:
            # Compared with the next session like a reconnection.
            self._baseline = saved.marker
            self._baseline_saved = True
            self._saved_identity = _identity(saved.marker)
            self._restored_zones = dict(saved.zones)
            self._reassert = set(saved.reassert)
            self._refine_boot_estimate(saved.marker)
        hub.on(hub.EVENT_AUTHENTICATED, self._on_authenticated)
        hub.on(hub.EVENT_DISCONNECTED, self._on_disconnected)
        hub.on(hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report)
        hub.on(hub.EVENT_ZONE_PROPERTIES_CHANGED, self._on_zone_changed)
        # ID:0 carries every frame the hub sends unasked (pings, the minute
        # broadcasts, debug frames, which have no Service); the
        # ReportSystemProperties reply carries the request's ID.
        hub.on(hub.EVENT_BROADCAST, self._on_marker_frame)
        hub.on(hub.EVENT_REPORT_SYSTEM_PROPERTIES, self._on_marker_frame)
        # HA fires it before it runs the service, so before the
        # TriggerRampAllCommand is written.
        entry.async_on_unload(
            hass.bus.async_listen(EVENT_CALL_SERVICE, self._on_ramp_all, _is_ramp_all)
        )
        # HA cancels the entry's background tasks just before it fires
        # this, but the hub connection lives on: a later frame must not
        # start a re-assert.
        entry.async_on_unload(
            hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_stop)
        )

    # ---- restart info ----

    @property
    def restart_info(self) -> RestartInfo:
        """A copy of the restart info."""
        return dataclasses.replace(
            self._restart,
            reasserted_zones=list(self._restart.reasserted_zones),
            failed_reasserts=list(self._restart.failed_reasserts),
            diagnostic_errors=(
                None
                if self._restart.diagnostic_errors is None
                else dict(self._restart.diagnostic_errors)
            ),
        )

    @callback
    def async_add_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Call listener (in the event loop) whenever restart_info changes.

        Return a callable that removes it.
        """
        self._listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return remove

    def _set_restart(self, **changes: Any) -> None:
        restart = self._restart
        if all(getattr(restart, key) == value for key, value in changes.items()):
            return
        for key, value in changes.items():
            setattr(self._restart, key, value)
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("restart info listener failed")

    def _boot_estimate(self, marker: reboot.Marker) -> datetime | None:
        return reboot.boot_estimate(marker, dt_util.utcnow(), time.monotonic())

    def _refine_boot_estimate(self, marker: reboot.Marker) -> None:
        """Record the first estimate of the current boot.

        A seeded-clock estimate is the boot itself (within the DST hour);
        a later firstSystemTime is only the first sync, which can be long
        after a boot without internet. So the first estimate is kept.
        """
        if (
            self._restart.boot_estimate is None
            and (estimate := self._boot_estimate(marker)) is not None
        ):
            self._set_restart(boot_estimate=estimate)

    # ---- light entities ----

    def _entity(self, zid: int) -> ZoneEntity | None:
        """The entity of zone zid: registered, or adopted and not yet."""
        entity = self._entities.get(zid)
        return entity if entity is not None else self._adopting.get(zid)

    def _registry_entry(self, zid: int) -> er.RegistryEntry | None:
        registry = er.async_get(self._hass)
        entity_id = registry.async_get_entity_id(
            "light", DOMAIN, f"{self._hub.host()}:{zid}"
        )
        return None if entity_id is None else registry.async_get(entity_id)

    def _name(self, zid: int) -> str:
        """The entity id of zone zid's light, also when it is not created."""
        entity = self._entity(zid)
        if entity is not None and entity.entity_id:
            return entity.entity_id
        entry = self._registry_entry(zid)
        return entry.entity_id if entry is not None else f"zone {zid}"

    def _unmark(self, zid: int) -> None:
        """Newer information about zone zid: no re-assert for an old restart."""
        if zid in self._reassert:
            self._reassert.discard(zid)
            self._schedule_save()

    @callback
    def adopt(self, entity: ZoneEntity, zid: int, message: Mapping) -> None:
        """The light platform creates entity for zone zid from its report.

        Called before the entity is added, so nothing is written here. In a
        session compared with the baseline saved before an HA restart or
        entry reload, a zone saved on whose report is the boot default is
        created as saved and held, unless the verdict already lets the
        report win (not_rebooted, unknown); the verdict then decides it as
        any held zone. A zone marked "reassert" is held the same way, and
        "not_rebooted" re-asserts it too. Every other zone is created as
        reported.

        Until it registers, the entity is reached through _entity(), and the
        Reconciler passes it what the hub broadcasts for its zone (it does
        not listen yet): ZonePropertiesChanged and the Power true that
        confirms a re-assert.
        """
        saved = self._restored_zones.pop(zid, None)
        # Created, however late: not one to mark.
        self._unadopted.discard(zid)
        # Until it listens itself, the Reconciler passes it its broadcasts.
        self._adopting[zid] = entity
        properties = message.get(self._hub.PROPERTY_LIST)
        boot_default = isinstance(properties, Mapping) and entity.is_boot_default(
            properties
        )
        session = self._session
        if (
            session is None
            or not session.restored
            or session.ramp_all is not None
            or saved is None
            or not saved.on
            or not boot_default
        ):
            # Newer than the mark, if any.
            self._unmark(zid)
            if session is not None:
                # As the hub reports it: settled in this session.
                session.zones[zid] = _DONE
                self._settle(zid)
            return
        verdict = _verdict(session, zid)
        marked = zid in self._reassert
        if verdict == reboot.UNKNOWN or (
            verdict == reboot.NOT_REBOOTED and not marked
        ):
            # The report wins.
            self._unmark(zid)
            session.zones[zid] = _DONE
            self._settle(zid)
            if verdict == reboot.UNKNOWN and (late := self._late) is not None:
                # Created after "unknown" at the cap: named as the zones
                # shown as reported then.
                name = self._name(zid)
                late[1].append(name)
                _LOGGER.warning(
                    "%s: cannot tell whether the hub restarted%s (no proof "
                    "within %s s); its report wins, nothing is re-asserted; "
                    "shown as reported: %s",
                    self._hub.host(),
                    _SINCE_SAVED if late[3] else "",
                    late[2],
                    name,
                )
            return
        entity.restore(saved)
        if verdict is not None:
            # rebooted, or not_rebooted for a marked zone.
            session.zones[zid] = _QUEUED
            session.queue.append(zid)
            self._start_worker()
            return
        session.zones[zid] = _HELD
        session.held[zid] = message

    @callback
    def zones_listed(self, zids: list[int]) -> None:
        """The hub's zone list: forget the saved zones it no longer has."""
        self._listed = list(zids)
        self._creation_progress.set()
        listed = set(zids)
        for zid in list(self._restored_zones):
            if zid not in listed:
                del self._restored_zones[zid]
        self._reassert &= listed
        gone = [zid for zid in self._shown if zid not in listed]
        for zid in gone:
            del self._shown[zid]
        if gone:
            self._schedule_save()

    @callback
    def zone_handled(self, zid: int) -> None:
        """The light platform got the reply to its request for zone zid."""
        self._handled.add(zid)
        self._creation_progress.set()

    @callback
    def zones_created(self) -> None:
        """The light platform has handled the zone reports of its setup.

        After every reply, or after the reply to its last request: the hub
        answers in request order, so a reply still missing then is lost.
        """
        if not self._creating:
            return
        self._end_creation()
        if (session := self._session) is not None and session.creating:
            session.creating = False
            self._maybe_reconciled()

    def _end_creation(self) -> None:
        self._creating = False
        # The saved-on zones without a light: a disabled light is not one.
        self._unadopted = {
            zid
            for zid, zone in self._restored_zones.items()
            if zone.on and not self._disabled(zid)
        }
        for zid in [zid for zid in self._reassert if self._disabled(zid)]:
            self._unmark(zid)
        # Kept until the session is reconciled: a reply that comes after
        # the watchdog still creates its light as saved.
        if self._creation_task is not None:
            if self._creation_task is not asyncio.current_task():
                self._creation_task.cancel()
            self._creation_task = None

    def _disabled(self, zid: int) -> bool:
        entry = self._registry_entry(zid)
        return entry is not None and entry.disabled

    @callback
    def platforms_forwarded(self) -> None:
        """The platforms are set up (or failed to): watch the light platform.

        A session compared with the saved baseline is not reconciled before
        the platform has handled its zone reports. If the hub stops
        answering it (the zone list or the last reply lost, or a platform
        that never asks), nothing would end that: after VERDICT_CAP without
        a reply for the platform, it is done.
        """
        if (
            self._creating
            and self._baseline_saved
            and not self._shut_down
            and self._creation_task is None
        ):
            self._creation_task = self._create_task(
                self._async_watch_creation(), "light setup"
            )

    async def _async_watch_creation(self) -> None:
        while True:
            self._creation_progress.clear()
            try:
                await asyncio.wait_for(self._creation_progress.wait(), VERDICT_CAP)
            except TimeoutError:
                break
        self._creation_task = None
        if self._listed is None:
            _LOGGER.warning(
                "%s: no zone list from the hub within %s s; the lights are "
                "created only if it comes",
                self._hub.host(),
                VERDICT_CAP,
            )
        else:
            missing = [zid for zid in self._listed if zid not in self._handled]
            _LOGGER.warning(
                "%s: no report from the hub for zones %s within %s s; their "
                "lights are created only if it comes",
                self._hub.host(),
                missing,
                VERDICT_CAP,
            )
        self.zones_created()

    @callback
    def zone_shown(self, zid: int, zone: SavedZone) -> None:
        """What HA shows of zone zid was written; save it if it changed."""
        if self._shut_down or self._shown.get(zid) == zone:
            return
        self._shown[zid] = zone
        self._schedule_save()

    @callback
    def register(self, zid: int, entity: ZoneEntity) -> None:
        """Refresh zone zid, shown by entity, after every authentication.

        An entity added again during a session (HA does so when its entity
        id changes) takes up the zone's state in that session, and so does
        an adopted one (adopt()).
        """
        self._entities[zid] = entity
        self._adopting.pop(zid, None)
        if (session := self._session) is not None and zid not in session.zones:
            # Created from a report of this session: nothing to hold.
            session.zones[zid] = _DONE
            self._settle(zid)

    @callback
    def unregister(self, zid: int) -> None:
        """Stop refreshing zone zid.

        The zone keeps its state in the session (a hold, a queued
        re-assert, what settled it, a doubt), for an entity added again:
        the verdict or the cap still decides it, and a re-assert is sent
        only to a registered entity.
        """
        self._entities.pop(zid, None)
        self._superseded.pop(zid, None)
        self._pending_on.pop(zid, None)
        self._waiting.discard(zid)
        if not self._waiting:
            self._all_reported.set()

    @callback
    def zone_report(self, entity: ZoneEntity, zid: int, message: Mapping) -> bool:
        """Decide what to do with a successful report of zone zid.

        Return True if the entity should apply it now. Runs in the frame
        reader.
        """
        properties = message.get(self._hub.PROPERTY_LIST)
        if (session := self._session) is not None and session.outstanding.get(zid):
            session.outstanding[zid] -= 1
        if self._kept_back(zid, message):
            return False
        if not (
            isinstance(properties, Mapping) and entity.is_boot_default(properties)
        ):
            # The hub has learned the zone since the restart. A late boot
            # default report says nothing new.
            self._in_doubt.discard(zid)
            self._unmark(zid)
        session = self._session
        if session is None:
            return True
        state = session.zones.get(zid)
        if state is None:
            return True
        if state == _DONE:
            self._settle(zid)
            return True
        if state == _REASSERTING:
            # The re-assert's own outcome decides; a Power true report is
            # its confirmation (light.py resolves it).
            return False
        if (
            not entity.is_on
            or not isinstance(properties, Mapping)
            or not entity.is_boot_default(properties)
        ):
            # HA shows it off, or the report proves activity since a boot.
            self._release(session, zid)
            self._settle(zid)
            self._maybe_reconciled()
            return True
        verdict = _verdict(session, zid)
        if verdict is None:
            session.held[zid] = message
            session.zones[zid] = _HELD
            return False
        if self._reasserts(zid, verdict):
            if state != _QUEUED:
                session.zones[zid] = _QUEUED
                session.queue.append(zid)
                self._start_worker()
            return False
        # not_rebooted, or unknown: the hub's report wins.
        self._unmark(zid)
        session.zones[zid] = _DONE
        self._settle(zid)
        self._maybe_reconciled()
        return True

    def _reasserts(self, zid: int, verdict: str) -> bool:
        """True if verdict re-asserts zone zid (held or with a boot default).

        "rebooted"; and "not_rebooted" for a zone marked "reassert": the hub
        still believes it off since the restart that forgot it.
        """
        return verdict == reboot.REBOOTED or (
            verdict == reboot.NOT_REBOOTED and zid in self._reassert
        )

    def _kept_back(self, zid: int, message: Mapping) -> bool:
        """True if zid's report is older than an HA command and kept back."""
        superseded = self._superseded.get(zid)
        if superseded is None:
            return False
        if superseded.older <= 0:
            # Asked for after the command: newer than it.
            del self._superseded[zid]
            return False
        superseded.older -= 1
        properties = message.get(self._hub.PROPERTY_LIST)
        if superseded.on_then_off or (
            not isinstance(properties, Mapping)
            or properties.get(self._hub.POWER) is not superseded.power
        ):
            # Older than the command, which changes the Power the hub
            # believes, so its broadcast follows: writing this report would
            # flap the state. Kept in case the command fails.
            superseded.kept = message
            return True
        # The command may change nothing the hub believes (no broadcast
        # then): this report is the hub's word.
        superseded.kept = None
        if superseded.older <= 0:
            del self._superseded[zid]
        return False

    @callback
    def zone_changed(self, zid: int, message: Mapping) -> None:
        """A ZonePropertiesChanged of zone zid; runs in the frame reader.

        One that carries Power is newer than any report: it ends a hold or
        a queued re-assert. RampRate-only or level-only echoes do not.
        """
        session = self._session
        properties = message.get(self._hub.PROPERTY_LIST)
        if not isinstance(properties, Mapping) or self._hub.POWER not in properties:
            return
        # Newer than a report kept back by zone_report().
        self._superseded.pop(zid, None)
        self._in_doubt.discard(zid)
        self._unmark(zid)
        if session is None:
            return
        self._settle(zid)
        if session.zones.get(zid) in (_NEW, _HELD, _QUEUED):
            self._release(session, zid)
            self._maybe_reconciled()

    @callback
    def _on_ramp_all(self, event: Event) -> None:
        """HA's all_on or all_off is about to be written: it ends every hold.

        Its multicast is unconditional (Sources/Socket_Task.c:10976-10985),
        so every lamp follows it and the hub believes it. The zones are
        released now rather than when its per-zone broadcasts are read: a
        re-assert popped, or a verdict or a report read, before those would
        be sent after it, and the hub handles requests in order
        (Sources/Socket_Task.c:3258-3303). Every zone is settled now too:
        near a connection loss HA cannot tell whether the hub handled it,
        and a re-assert after an All Off it did handle would turn a lamp
        back on.
        """
        power = event.data.get(ATTR_SERVICE) == SERVICE_ALL_ON
        if self._hub.connected and self._hub.authenticated:
            # Sent to this hub (services.py sends to every hub ready for
            # commands), and every lamp follows it: no re-assert for an old
            # restart.
            for zid in list(self._reassert):
                self._unmark(zid)
            self._unadopted = set()
        if (session := self._session) is None:
            return
        # Zones whose entity is created after it are created as reported.
        session.ramp_all = power
        for zid, state in list(session.zones.items()):
            self._settle(zid)
            if state == _NEW and (older := session.outstanding.get(zid)):
                # Its reports on the way show the hub before this command;
                # the command's broadcast follows them.
                self._superseded[zid] = _Superseded(False, power, older)
            if state in (_NEW, _HELD, _QUEUED):
                self._release(session, zid)
        self._maybe_reconciled()

    @callback
    def pending_on(self, zid: int, future: asyncio.Future[bool]) -> None:
        """An HA command for zid waits for future (the hub showing it on)."""
        self._pending_on[zid] = future

    @callback
    def pending_on_done(self, zid: int, future: asyncio.Future[bool]) -> None:
        """The HA command for zid no longer waits for future."""
        if self._pending_on.get(zid) is future:
            del self._pending_on[zid]

    @callback
    def command(self, zid: int, *, off: bool) -> OnThenOff | ConfirmOn | None:
        """An HA command for zone zid is about to be sent; it ends a hold.

        The zone's hub state is in doubt when it is held, its re-assert is
        queued or in flight, HA shows it on and it has not reported yet in
        this unreconciled session (unless its verdict is "not_rebooted":
        the hub knows it), or it is in doubt after a restart (HA
        showed it on and it did not report in the session whose verdict
        for it was "rebooted", until a hub frame shows it). Return
        OnThenOff for an off in these states, and ConfirmOn for an on
        (except during a re-assert, whose confirmation an off reuses).
        While an HA command waits for the hub to show the zone on, an off
        reuses that wait and an on is sent as it is. Call
        command_sending() just before each of its messages is written, and
        command_done() when the command ends.
        """
        superseded = self._superseded.get(zid)
        if superseded is not None and superseded.kept is not None:
            # Kept back for an earlier command: older than this one.
            del self._superseded[zid]
        # A marked zone: the hub believes it off since an earlier restart.
        marked = zid in self._reassert
        # Newer than a mark: what HA asks for now wins.
        self._unmark(zid)
        pending = self._pending_on.get(zid)
        if pending is not None and not pending.done():
            # An HA command waits for the hub to show the zone on: an off
            # sent now could cancel that on in the hub's RF queue.
            return OnThenOff(pending) if off else None
        # Only a hub frame ends the doubt: a command that fails leaves it.
        doubt = zid in self._in_doubt or marked
        session = self._session
        if session is None or (state := session.zones.get(zid)) is None:
            return _in_doubt_plan(off) if doubt else None
        if state == _REASSERTING:
            return OnThenOff(session.confirmation) if off else None
        if state == _DONE:
            return _in_doubt_plan(off) if doubt else None
        entity = self._entities.get(zid)
        plan = None
        if (
            doubt
            or state != _NEW
            or (
                entity is not None
                and entity.is_on
                # The hub did not restart: it knows the zone.
                and _verdict(session, zid) != reboot.NOT_REBOOTED
            )
        ):
            plan = _in_doubt_plan(off)
        if state == _NEW and (older := session.outstanding.get(zid)):
            # Its reports on the way show the hub before this command.
            self._superseded[zid] = _Superseded(
                isinstance(plan, OnThenOff), not off, older
            )
        self._release(session, zid)
        self._maybe_reconciled()
        return plan

    @callback
    def command_done(self, zid: int, *, ok: bool) -> None:
        """The HA command for zone zid has ended; ok: the hub accepted it.

        A report that command() made zone_report() keep back is applied if
        the command failed: the hub's report is all there is. After a
        success it is applied only if it shows the Power the command set,
        since the command's broadcast can still follow its reply.
        """
        superseded = self._superseded.pop(zid, None)
        if superseded is None or (kept := superseded.kept) is None:
            return
        if ok:
            properties = kept.get(self._hub.PROPERTY_LIST)
            if (
                not isinstance(properties, Mapping)
                or properties.get(self._hub.POWER) is not superseded.power
            ):
                return
        if (entity := self._entities.get(zid)) is not None:
            entity.apply_report(kept)

    @callback
    def command_sending(self, zid: int) -> None:
        """A SetZoneProperties of an HA command for zid is about to be written.

        From here on the hub may have it, so the zone is settled. Not when
        the command is issued: one that writes nothing (it fails first, or
        its off waits for a re-assert's confirmation that a drop ends)
        leaves the zone to the verdict that judged it. Not on the reply
        either: the hub may act on a command whose reply is lost.
        """
        if (session := self._session) is not None and zid in session.zones:
            self._settle(zid)

    def _settle(self, zid: int) -> None:
        """HA has settled zone zid in this unreconciled session."""
        if (session := self._session) is not None:
            self._settled[zid] = (session.candidate, session.number)

    @staticmethod
    def _release(session: _Session, zid: int) -> None:
        """Zone zid is decided: drop its held report and queued re-assert."""
        session.held.pop(zid, None)
        with contextlib.suppress(ValueError):
            session.queue.remove(zid)
        if session.zones.get(zid) != _REASSERTING:
            session.zones[zid] = _DONE

    # ---- the store ----

    def _snapshot(self) -> dict[str, Any]:
        """What the store holds: the baseline and what HA shows."""
        data = snapshot(self._baseline, self._shown, reassert=self._reassert)
        loaded = self._loaded
        if (
            self._baseline_saved
            and loaded is not None
            and loaded.marker is self._baseline
            and data["hub"] is not None
        ):
            # Its CurrentTime was not received in this process: keep the
            # reception time as saved, rather than move it by a change of
            # HA's clock since the load.
            data["hub"]["current_time_received"] = loaded.raw["hub"].get(
                "current_time_received"
            )
        return data

    def _schedule_save(self) -> None:
        if self._store is not None and not self._shut_down:
            self._store.schedule(self._snapshot, SAVE_DELAY, SAVE_MAX_DELAY)

    def _baseline_changed(self) -> None:
        """Save the baseline if its boot identity changed (see _identity)."""
        if self._baseline is None:
            return
        identity = _identity(self._baseline)
        if identity != self._saved_identity:
            self._saved_identity = identity
            self._schedule_save()

    async def async_flush(self) -> None:
        """Write the store now and save no more (entry unload)."""
        if self._store is not None:
            await self._store.async_close(self._snapshot())

    @property
    def saved_state(self) -> dict[str, Any]:
        """For the diagnostics: what was loaded at setup and last saved."""
        loaded = self._loaded
        return {
            "loaded_at_setup": None if loaded is None else loaded.raw,
            "last_saved": None if self._store is None else self._store.last_saved,
            "to_save": self._snapshot(),
        }

    # ---- lifecycle ----

    @callback
    def async_shutdown(self) -> None:
        """Cancel the tasks and stop listening to the hub (entry unload)."""
        self._shut_down = True
        self._cancel()
        if self._creation_task is not None:
            self._creation_task.cancel()
            self._creation_task = None
        self._session = None
        self._listeners.clear()
        hub = self._hub
        for event, handler in (
            (hub.EVENT_AUTHENTICATED, self._on_authenticated),
            (hub.EVENT_DISCONNECTED, self._on_disconnected),
            (hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report),
            (hub.EVENT_ZONE_PROPERTIES_CHANGED, self._on_zone_changed),
            (hub.EVENT_BROADCAST, self._on_marker_frame),
            (hub.EVENT_REPORT_SYSTEM_PROPERTIES, self._on_marker_frame),
        ):
            with contextlib.suppress(ValueError):
                hub.off(event, handler)

    @callback
    def _on_stop(self, _event: Event) -> None:
        """HA is stopping: stop as at an unload, and schedule nothing more.

        HA does not unload the entry: the Store writes a pending save at
        its final write. A restart announced in the session is carried into
        the baseline first, as at a disconnect.
        """
        self._carry_announced_restart()
        self._baseline_changed()
        self.async_shutdown()

    def _carry_announced_restart(self) -> None:
        """A restart announced in the session also holds for any later one.

        The reset after an announcement is unconditional: any later
        session is with a new boot, also for the zones settled in an
        earlier session.
        """
        session = self._session
        if session is None or not session.candidate.announced_restart:
            return
        markers = [marker for marker, _number in self._settled.values()]
        for marker in (self._baseline, *markers):
            if marker is not None:
                marker.announced_restart = True

    def _cancel(self) -> None:
        current = asyncio.current_task()
        for name in ("_refresh_task", "_cap_task", "_worker_task"):
            task: asyncio.Task[None] | None = getattr(self, name)
            if task is not None and task is not current:
                task.cancel()
            setattr(self, name, None)
        self._waiting.clear()

    def _create_task(
        self, target: Coroutine[Any, Any, None], what: str
    ) -> asyncio.Task[None]:
        return self._entry.async_create_background_task(
            self._hass,
            target,
            f"{DOMAIN} {what} {self._hub.host()}",
            eager_start=False,
        )

    # ---- hub events (run in the frame reader: never wait here) ----

    async def _on_authenticated(self, *_args: object) -> None:
        self._cancel()
        self._superseded.clear()
        if self._shut_down:
            return
        self._authenticated_once = True
        if self._baseline is None:
            # First session: nothing to compare with; trusted at once.
            self._baseline = self._candidate
            self._trusted = True
            self._refine_boot_estimate(self._baseline)
            self._baseline_changed()
            return
        self._trusted = False
        self._sessions += 1
        self._session = session = _Session(
            candidate=self._candidate,
            zones=dict.fromkeys(self._entities, _NEW),
            number=self._sessions,
            restored=self._baseline_saved,
            creating=self._creating,
        )
        # One judge per session that settled zones and dropped.
        by_number: dict[int, _Judge] = {}
        for zid, (marker, number) in self._settled.items():
            if zid in session.zones:
                if (judge := by_number.get(number)) is None:
                    judge = by_number[number] = _Judge(marker, number)
                    session.others.append(judge)
                session.judges[zid] = judge
        self._waiting = set(self._entities)
        self._all_reported = asyncio.Event()
        if not self._waiting:
            self._all_reported.set()
        self._refresh_task = self._create_task(self._async_refresh(), "refresh")
        self._cap_task = self._create_task(self._async_cap(), "verdict cap")
        # A restart announced in the baseline decides at once (R1).
        self._evaluate()

    async def _on_disconnected(self, *_args: object) -> None:
        self._cancel()
        self._superseded.clear()
        if self._session is not None:
            self._carry_announced_restart()
            self._session = None
        # Held zones keep what HA shows; the next session decides again.
        # The zones it settled are judged against it (self._settled), and
        # a restart it found but did not report yet stays (self._report).
        self._trusted = False
        self._candidate = reboot.Marker()
        self._late = None
        self._announced.clear()
        if self._authenticated_once and self._creating:
            # The light platform asked in that session: its missing replies
            # will not come. Before the first authentication it had not
            # asked yet, and the saved zones wait for it.
            self._end_creation()
            self._adopting.clear()
        self._baseline_changed()

    async def _on_zone_report(self, message: Mapping) -> None:
        hub = self._hub
        if hub.ZID not in message or hub.StatusError(message):
            return
        self._waiting.discard(message[hub.ZID])
        if not self._waiting:
            self._all_reported.set()
        if (entity := self._adopting.get(message[hub.ZID])) is not None:
            # Not listening yet: a Power true confirms its re-assert.
            entity.resolve_power_on(message)

    async def _on_zone_changed(self, message: Mapping) -> None:
        """A ZonePropertiesChanged, for an adopted entity not registered yet.

        As its own handler will once it listens (light.py).
        """
        zid = message.get(self._hub.ZID)
        if (entity := self._adopting.get(zid)) is None:
            if zid not in self._entities:
                self._zone_changed_without_light(zid, message)
            return
        self.zone_changed(zid, message)
        entity.resolve_power_on(message)
        entity.set_properties(message)

    def _zone_changed_without_light(self, zid: Any, message: Mapping) -> None:
        """A wall switch or another client changed a zone that has no light.

        Its light was not created (yet): what it would show is saved, and
        a mark is dropped (newer than the restart that forgot the zone).
        """
        properties = message.get(self._hub.PROPERTY_LIST)
        if (
            self._shut_down
            or (shown := self._shown.get(zid)) is None
            or not isinstance(properties, Mapping)
            or not isinstance(power := properties.get(self._hub.POWER), bool)
        ):
            return
        self._unmark(zid)
        self._unadopted.discard(zid)
        # Newer than what was saved: a light created after it is created
        # as the hub reports it.
        self._restored_zones.pop(zid, None)
        level = shown.level
        if level is not None and type(
            new_level := properties.get(self._hub.POWER_LEVEL)
        ) is int and 1 <= new_level <= 100:
            level = new_level
        self.zone_shown(zid, SavedZone(on=power, level=level))

    async def _on_marker_frame(self, message: Mapping) -> None:
        marker = self._baseline if self._trusted else self._candidate
        # update() also sets announced_restart for a restart announcement.
        if marker is not None and reboot.update(marker, message, time.monotonic()):
            session = self._session
            if session is not None and session.verdict is None:
                self._evaluate()
            elif self._trusted or session is not None:
                if session is not None:
                    # Zones judged against a session that dropped.
                    self._evaluate()
                # The boot of this marker is known.
                self._refine_boot_estimate(marker)
                if self._late is not None:
                    self._evaluate_late(marker)
            if self._trusted:
                self._baseline_changed()
        if isinstance(message, Mapping):
            self._read_watchdog_and_errors(message)

    def _read_watchdog_and_errors(self, message: Mapping) -> None:
        if message.get(self._hub.SERVICE) == _BROADCAST_DIAGNOSTICS:
            errors: dict[str, int] = {}
            for key in DIAGNOSTIC_ERRORS:
                value = message.get(key, 0)
                errors[key] = value if type(value) is int else 0
            self._set_restart(diagnostic_errors=errors)
        elif (debug := reboot.parse_debug(message)) is not None:
            if reboot.is_watchdog_normal(debug):
                self._set_restart(watchdog_normal_at=dt_util.utcnow())
            self._log_debug(debug)

    def _log_debug(self, debug: reboot.DebugFrame) -> None:
        """Log a debug frame; a restart announcement at WARNING.

        WARNING exactly for the frames that set announced_restart (R1), so
        the log and the verdict agree.
        """
        host = self._hub.host()
        kind = reboot.restart_kind(debug)
        if kind is None:
            _LOGGER.debug(
                "%s: hub debug frame: tag %r, text %r, Number %s",
                host,
                debug.tag,
                debug.text,
                debug.number,
            )
            return
        if kind in self._announced:
            return
        self._announced.add(kind)
        if kind == reboot.RESTART_WATCHDOG:
            _LOGGER.warning(
                "%s: hub watchdog: task %s (%s) stalled, the hub is restarting",
                host,
                "?" if debug.number is None else debug.number,
                _WATCHDOG_TASKS.get(debug.number, "unknown task"),
            )
        elif kind == reboot.RESTART_SYSTEM:
            _LOGGER.warning("%s: hub system restart: the hub is restarting", host)
        elif kind == reboot.RESTART_FIRMWARE_INSTALL:
            _LOGGER.warning(
                "%s: hub firmware install returned code %s, the hub is restarting",
                host,
                "?" if debug.number is None else debug.number,
            )
        elif kind == reboot.RESTART_FORCED:
            _LOGGER.warning(
                "%s: hub restart timer failed, the hub is forcing a restart", host
            )
        else:
            _LOGGER.warning("%s: hub announced a restart (%s)", host, kind)

    # ---- the verdict ----

    def _evaluate(self) -> None:
        """Run decide() for the baseline and every undecided judge."""
        session = self._session
        if session is None or self._baseline is None:
            return
        if session.verdict is None:
            verdict, tier = reboot.decide(self._baseline, session.candidate)
            if verdict is not None:
                self._decided(session, verdict, tier)
        for judge in session.others:
            if self._session is not session:
                return  # reconciled
            if judge.verdict is not None:
                continue
            if session.verdict == reboot.NOT_REBOOTED or (
                session.verdict == reboot.UNKNOWN and session.tier == reboot.TIER_MCUID
            ):
                # The same boot as the baseline, so as every session since;
                # or another hub, about which nothing can be inferred.
                verdict, tier = session.verdict, session.tier
            else:
                verdict, tier = reboot.decide(judge.marker, session.candidate)
            if verdict is not None:
                self._judged(session, judge, verdict, tier)

    def _waits_for_first_diagnostics(self) -> bool:
        """True while R3 can still decide against the saved baseline.

        The baseline saved before an HA restart or entry reload has a
        firstSystemTime: the hub's first BroadcastDiagnostics decides
        (equal: not rebooted; 0 or another value: rebooted), however late
        a hub without internet sends it (see RESTORED_VERDICT_CAP).
        """
        return (
            self._baseline_saved
            and self._baseline is not None
            and bool(self._baseline.first_system_time)
        )

    async def _async_cap(self) -> None:
        await asyncio.sleep(VERDICT_CAP)
        session = self._session
        if session is None:
            self._cap_task = None
            return
        # Zones settled in a session that dropped, still undecided.
        applied: list[str] = []
        for judge in session.others:
            if judge.verdict is None:
                judge.verdict = reboot.UNKNOWN
                applied += self._decide_held(session, judge, reboot.UNKNOWN)
        cap = VERDICT_CAP
        # Applied above and already logged, for a late proof.
        logged: list[str] = []
        if session.verdict is None and self._waits_for_first_diagnostics():
            if applied:
                self._warn_judges_unknown(applied)
                logged, applied = applied, []
            held = [
                (entity.entity_id or f"zone {zid}")
                for zid in sorted(session.held)
                if (entity := self._entity(zid)) is not None
            ]
            _LOGGER.info(
                "%s: no proof within %s s whether the hub restarted since the "
                "state saved before the HA restart or entry reload; waiting "
                "for its first diagnostics (R3), up to %s s; held: %s",
                self._hub.host(),
                VERDICT_CAP,
                RESTORED_VERDICT_CAP,
                ", ".join(held) or "none",
            )
            # A verdict meanwhile cancels this task (_maybe_cancel_cap).
            await asyncio.sleep(RESTORED_VERDICT_CAP - VERDICT_CAP)
            cap = RESTORED_VERDICT_CAP
            session = self._session
            if session is None:
                self._cap_task = None
                return
        self._cap_task = None
        if session.verdict is None:
            self._decided(
                session,
                reboot.UNKNOWN,
                None,
                at_cap=True,
                applied=applied,
                logged=logged,
                cap=cap,
            )
            return
        if applied:
            self._warn_judges_unknown(applied)
        self._maybe_reconciled()

    def _warn_judges_unknown(self, applied: list[str]) -> None:
        _LOGGER.warning(
            "%s: cannot tell whether the hub restarted since the "
            "connection that last showed these zones (no proof within %s "
            "s); its report wins, nothing is re-asserted; shown as "
            "reported: %s",
            self._hub.host(),
            VERDICT_CAP,
            ", ".join(applied),
        )

    def _decide_held(
        self, session: _Session, judge: _Judge | None, verdict: str
    ) -> list[str]:
        """The held zones of judge (None: the baseline) are decided.

        "rebooted" queues their re-asserts; any other verdict applies their
        reports. Return the entity ids whose report was applied.
        """
        zids = [zid for zid in sorted(session.held) if session.judges.get(zid) is judge]
        applied: list[str] = []
        for zid in zids:
            message = session.held.pop(zid)
            if self._reasserts(zid, verdict):
                session.zones[zid] = _QUEUED
                session.queue.append(zid)
                continue
            self._unmark(zid)
            session.zones[zid] = _DONE
            self._settle(zid)
            if (entity := self._entity(zid)) is not None:
                entity.apply_report(message)
                applied.append(entity.entity_id or f"zone {zid}")
        self._start_worker()
        return applied

    def _maybe_cancel_cap(self, session: _Session) -> None:
        """Cancel the cap once the baseline and every judge have decided."""
        if (
            self._cap_task is not None
            and session.verdict is not None
            and all(judge.verdict is not None for judge in session.others)
        ):
            self._cap_task.cancel()
            self._cap_task = None

    def _restart_found(
        self, session: _Session, tier: str | None, since: int | None = None
    ) -> None:
        """A "rebooted" verdict: report a new restart, or add to the last.

        since: the number of the session after which the restart happened
        (a judge's), None for the baseline. A restart found by a session
        that dropped before reporting it is still the one found again
        against the same baseline: its verdict line, detection time and
        boot estimate stay. One proved after that session is a later
        restart: it is the current boot, reported with the same WARNING.
        """
        host = self._hub.host()
        report = self._report
        if report is not None and (since is None or since < report.number):
            _LOGGER.debug(
                "%s: reconnection verdict: rebooted (tier %s), the restart "
                "already found",
                host,
                tier,
            )
            return
        # Against the saved baseline, not a judge's (an in-memory session).
        saved = since is None and self._baseline_saved
        changes: dict[str, Any] = {}
        if report is None:
            self._report = _Report(tier, session.number, saved)
            changes = {"reasserted_zones": [], "failed_reasserts": []}
        else:
            report.tier, report.number = tier, session.number
            report.saved = report.saved or saved
        _LOGGER.info(
            "%s: reconnection verdict: %s (tier %s)%s",
            host,
            reboot.REBOOTED,
            tier,
            _SINCE_SAVED if saved else "",
        )
        self._set_restart(
            verdict=reboot.REBOOTED,
            tier=tier,
            detected_at=dt_util.utcnow(),
            boot_estimate=self._boot_estimate(session.candidate),
            from_saved_state=saved,
            **changes,
        )

    def _judged(
        self, session: _Session, judge: _Judge, verdict: str, tier: str | None
    ) -> None:
        """A judge of zones settled in a session that dropped has decided."""
        judge.verdict, judge.tier = verdict, tier
        _LOGGER.debug(
            "%s: since a session that dropped: %s (tier %s)",
            self._hub.host(),
            verdict,
            tier,
        )
        if verdict == reboot.REBOOTED:
            self._restart_found(session, tier, judge.number)
        self._decide_held(session, judge, verdict)
        self._maybe_cancel_cap(session)
        self._maybe_reconciled()

    def _decided(
        self,
        session: _Session,
        verdict: str,
        tier: str | None,
        *,
        at_cap: bool = False,
        applied: list[str] | None = None,
        logged: list[str] | None = None,
        cap: float = VERDICT_CAP,
    ) -> None:
        """The verdict against the baseline.

        applied: entity ids already applied at the cap (other judges).
        logged: the same, but already logged (at VERDICT_CAP, before the
        wait for RESTORED_VERDICT_CAP).
        cap: the cap that ran out, for at_cap.
        """
        host = self._hub.host()
        saved = self._baseline_saved
        session.verdict, session.tier = verdict, tier
        if not at_cap:
            self._maybe_cancel_cap(session)
        if verdict == reboot.REBOOTED:
            self._restart_found(session, tier)
            self._decide_held(session, None, verdict)
            self._maybe_reconciled()
            return

        _LOGGER.info(
            "%s: reconnection verdict: %s (tier %s)%s",
            host,
            verdict,
            tier if tier is not None else f"none, {cap} s limit",
            _SINCE_SAVED if saved else "",
        )
        if self._report is None:
            # Otherwise a restart found since the baseline, not reported
            # yet, stands: this session only could not prove it again.
            changes: dict[str, Any] = {
                "verdict": verdict,
                "tier": tier,
                "detected_at": dt_util.utcnow(),
                "from_saved_state": saved,
            }
            if verdict != reboot.NOT_REBOOTED or self._restart.boot_estimate is None:
                # Maybe a new boot: only this session's data counts.
                changes["boot_estimate"] = self._boot_estimate(session.candidate)
            self._set_restart(**changes)
        applied = [*(applied or []), *self._decide_held(session, None, verdict)]
        if verdict == reboot.UNKNOWN:
            _LOGGER.warning(
                "%s: cannot tell whether the hub restarted%s (%s); its report "
                "wins, nothing is re-asserted; shown as reported: %s",
                host,
                _SINCE_SAVED if saved else "",
                f"tier {tier}" if tier is not None else f"no proof within {cap} s",
                ", ".join(applied) or "no zone was waiting",
            )
        if at_cap and self._baseline is not None:
            self._late = (
                dataclasses.replace(self._baseline),
                [*(logged or []), *applied],
                cap,
                saved,
            )
        self._maybe_reconciled()

    def _evaluate_late(self, marker: reboot.Marker) -> None:
        """After "unknown" at the cap: a proof that comes later sends nothing."""
        assert self._late is not None
        base, applied, cap, saved = self._late
        verdict, tier = reboot.decide(base, marker)
        if verdict is None:
            return
        self._late = None
        host = self._hub.host()
        _LOGGER.info(
            "%s: late reconnection verdict: %s (tier %s)", host, verdict, tier
        )
        changes: dict[str, Any] = {
            "verdict": verdict,
            "tier": tier,
            "detected_at": dt_util.utcnow(),
        }
        if verdict == reboot.REBOOTED:
            _LOGGER.warning(
                "%s: the hub had restarted%s (tier %s, proof after the %s s "
                "limit); nothing was re-asserted. Shown off at the limit and "
                "maybe still on: %s",
                host,
                _SINCE_SAVED if saved else "",
                tier,
                cap,
                ", ".join(applied) or "no zone",
            )
            changes["boot_estimate"] = self._boot_estimate(marker)
        self._set_restart(**changes)

    def _maybe_reconciled(self) -> None:
        """Promote the candidate once the session is reconciled."""
        session = self._session
        if (
            session is None
            or session.verdict is None
            or not session.refresh_done
            or session.creating
            or session.held
            or session.queue
            or session.in_flight is not None
            or self._worker_task is not None
            or any(state in _PENDING for state in session.zones.values())
        ):
            return
        # Shown on, judged "rebooted" (or marked and judged "not_rebooted"),
        # never reported: the hub may believe them off since the boot, so
        # an off for them stays on-then-off. A marked one stays marked.
        unreported: list[str] = []
        for zid, state in session.zones.items():
            entity = self._entities.get(zid)
            verdict = _verdict(session, zid)
            if (
                state == _NEW
                and verdict is not None
                and self._reasserts(zid, verdict)
                and entity is not None
                and entity.is_on
            ):
                self._in_doubt.add(zid)
                unreported.append(entity.entity_id)
        # Saved on, never created in the restored session: the hub forgot
        # them at the restart it found; re-asserted at the next setup.
        not_created: list[str] = []
        if session.restored and session.verdict == reboot.REBOOTED:
            for zid in sorted(self._unadopted):
                if zid not in self._reassert:
                    self._reassert.add(zid)
                    self._schedule_save()
                not_created.append(self._name(zid))
        self._unadopted = set()
        if session.restored:
            # A light created after this is created as the hub reports it.
            self._restored_zones.clear()
        if session.verdict == reboot.UNKNOWN and session.tier == reboot.TIER_MCUID:
            # Another hub: the marks were about the one that forgot them.
            for zid in list(self._reassert):
                self._unmark(zid)
        reasserted, failed = self._reasserted_marked
        if (report := self._report) is not None:
            # Marked zones re-asserted in a session that dropped: part of
            # this report (its lists replace the sensor's).
            self._reasserted_marked = ([], [])
            for names, outcomes in (
                (reasserted, report.reasserted),
                (failed, report.failed),
            ):
                for name in names:
                    if name not in report.reasserted and name not in report.failed:
                        outcomes.append(name)
            # Once per restart, with the re-asserts of every session that
            # judged it.
            self._report = None
            _LOGGER.warning(
                "%s: the hub restarted (tier %s) and forgot the zone states; "
                "re-asserted%s: %s; failed: %s%s",
                self._hub.host(),
                report.tier,
                " from the state saved before the HA restart or entry reload"
                if report.saved
                else "",
                ", ".join(report.reasserted) or "none",
                ", ".join(report.failed) or "none",
                (f"; not reported: {', '.join(unreported)}" if unreported else "")
                + (
                    f"; not created, re-asserted at the next start: "
                    f"{', '.join(not_created)}"
                    if not_created
                    else ""
                ),
            )
            self._set_restart(
                reasserted_zones=list(report.reasserted),
                failed_reasserts=list(report.failed),
            )
        reasserted, failed = self._reasserted_marked
        if reasserted or failed or (unreported and report is None):
            # Marked zones re-asserted, or not reported, while no restart was
            # being reported.
            self._reasserted_marked = ([], [])
            _LOGGER.warning(
                "%s: re-asserted from the state saved before the HA restart or "
                "entry reload, for lights the hub forgot at an earlier restart: "
                "%s; failed: %s%s",
                self._hub.host(),
                ", ".join(reasserted) or "none",
                ", ".join(failed) or "none",
                f"; not reported: {', '.join(unreported)}"
                if unreported and report is None
                else "",
            )
            self._set_restart(
                reasserted_zones=list(reasserted),
                failed_reasserts=list(failed),
                from_saved_state=True,
            )
        self._session = None
        self._settled.clear()
        if self._cap_task is not None:
            self._cap_task.cancel()
            self._cap_task = None
        self._baseline = session.candidate
        self._baseline_saved = False
        self._trusted = True
        self._refine_boot_estimate(self._baseline)
        # A new baseline: saved at once, whatever its identity.
        self._saved_identity = None
        self._baseline_changed()

    # ---- the refresh ----

    async def _async_request(self, zids: list[int]) -> None:
        hub = self._hub
        for zid in zids:
            if (session := self._session) is not None:
                # send() writes before it can suspend.
                session.outstanding[zid] = session.outstanding.get(zid, 0) + 1
            await hub.send(hub.compose_report_zone_properties(zid))

    async def _async_wait_reports(self) -> list[int]:
        """Wait up to REFRESH_RETRY for every report; return the missing."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._all_reported.wait(), REFRESH_RETRY)
        return sorted(self._waiting)

    async def _async_refresh(self) -> None:
        hub = self._hub
        host = hub.host()
        try:
            # First: its CurrentTime is the earliest sign of a boot without
            # internet (R2).
            await hub.send(hub.compose_report_system_properties())
            await self._async_request(sorted(self._waiting))
            if missing := await self._async_wait_reports():
                _LOGGER.debug("%s: asking again for zones %s", host, missing)
                await self._async_request(missing)
                if missing := await self._async_wait_reports():
                    _LOGGER.warning(
                        "%s: no report from the hub for zones %s after %s s",
                        host,
                        missing,
                        2 * REFRESH_RETRY,
                    )
        except OSError as err:  # NotConnectedError, or what the socket stored
            # The connection is ending, and with it the refresh (the
            # disconnect handler cancels it): nothing to log.
            _LOGGER.debug("%s: refresh ended: %s", host, err)
            return
        self._refresh_task = None
        if (session := self._session) is not None:
            session.refresh_done = True
            self._maybe_reconciled()

    # ---- the re-assert ----

    def _start_worker(self) -> None:
        session = self._session
        if session is not None and session.queue and self._worker_task is None:
            self._worker_task = self._create_task(
                self._async_reassert(session), "re-assert"
            )

    async def _async_reassert(self, session: _Session) -> None:
        """Re-assert the queued zones one at a time."""
        while session.queue:
            zid = session.queue.popleft()
            entity = self._entity(zid)
            if entity is None:
                # Removed meanwhile.
                session.zones[zid] = _DONE
                continue
            session.zones[zid] = _REASSERTING
            session.in_flight = zid
            # Before the send: its confirmation (a Power broadcast) unmarks.
            marked = zid in self._reassert
            try:
                failure = await self._async_reassert_zone(session, entity)
            except OSError as err:  # NotConnectedError, or what the socket stored
                # The disconnect handler ends the session and this task.
                _LOGGER.debug("%s: re-assert ended: %s", entity.entity_id, err)
                return
            session.in_flight = None
            session.zones[zid] = _DONE
            if self._entity(zid) is not entity:
                # Removed meanwhile: its outcome is nobody's.
                _LOGGER.debug("%s: re-assert abandoned", entity.entity_id)
                continue
            # An adopted entity has its entity id once HA has added it.
            name = entity.entity_id or f"zone {zid}"
            # One attempt for an old restart, whatever its outcome.
            self._unmark(zid)
            if failure is None:
                self._settle(zid)
            else:
                _LOGGER.warning("%s: re-assert failed: %s", name, failure)
            if self._report is None and marked:
                reasserted, failed = self._reasserted_marked
                (reasserted if failure is None else failed).append(name)
            if (report := self._report) is not None:
                # A zone re-asserted again for the same restart: its last
                # outcome counts.
                for outcomes in (report.reasserted, report.failed):
                    with contextlib.suppress(ValueError):
                        outcomes.remove(name)
                outcome = report.reasserted if failure is None else report.failed
                outcome.append(name)
        self._worker_task = None
        self._maybe_reconciled()

    async def _async_reassert_zone(
        self, session: _Session, entity: ZoneEntity
    ) -> str | None:
        """Send one re-assert; return None on success, else why not."""
        hub = self._hub
        reply: asyncio.Future[Mapping] = asyncio.get_running_loop().create_future()

        async def handle(message: Mapping) -> None:
            if not reply.done():
                reply.set_result(message)

        # Before the send: the broadcast often precedes the reply.
        confirmation = entity.expect_power_on()
        session.confirmation = confirmation
        cancel: Callable[[], None] | None = None
        done = False
        try:
            cancel = await hub.handle_send(handle, entity.reassert_message())
            try:
                message = await asyncio.wait_for(reply, COMMAND_TIMEOUT)
            except TimeoutError:
                done = True
                if _shown_on(confirmation):
                    # The hub showed the zone on: it believes it on again.
                    _LOGGER.debug(
                        "%s: re-assert confirmed without a reply", entity.entity_id
                    )
                    return None
                return f"no reply within {COMMAND_TIMEOUT} s"
            if error := hub.StatusError(message):
                done = True
                return f"hub error: {error.args[2] or 'hub error'}"
            try:
                confirmed = await asyncio.wait_for(
                    asyncio.shield(confirmation), REASSERT_CONFIRM
                )
            except TimeoutError:
                confirmed = False
            done = True
            if not confirmed:
                return f"no confirmation from the hub within {REASSERT_CONFIRM} s"
            return None
        finally:
            if cancel is not None:
                cancel()
            session.confirmation = None
            if done:
                # A pending off waiting for this confirmation goes on.
                entity.forget_power_on(confirmation)
