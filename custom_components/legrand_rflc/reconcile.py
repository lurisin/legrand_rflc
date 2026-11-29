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
  verdict final and refresh finished. A session that drops before that
  leaves the baseline untouched, so the next one is compared with the last
  trusted session; a restart announced in the dropped session is carried
  into the baseline (the reset after it is unconditional). Once reconciled,
  the session is trusted and its frames update the baseline live (a sync
  within the boot is an update).
* After an "unknown" at the cap, decide() keeps running against the old
  baseline: a late proof of a restart logs one WARNING.

The verdict and its tier are logged at INFO, "unknown" at WARNING. Nothing
is sent because of a verdict yet: the hub's reports are applied as they
come.

Tasks
-----
The refresh and the cap are background tasks of the config entry, created
with eager_start=False. The hub event handlers run in the Hub's frame
reader: they only update state and schedule tasks, never wait.
EVENT_DISCONNECTED cancels every task and schedules nothing, so the
disconnect that hub.cancel() causes at unload starts no work. Every wait
goes through the module-level asyncio name, so the tests can scale it.

Restart info (for a sensor and diagnostics): restart_info and
async_add_listener().
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from . import reboot
from .const import DOMAIN, REFRESH_RETRY, VERDICT_CAP
from .hub import Hub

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
    # When the last "All task counters are normal" frame arrived.
    watchdog_normal_at: datetime | None = None
    # DIAGNOSTIC_ERRORS of the last BroadcastDiagnostics (absent = 0);
    # None until one arrives.
    diagnostic_errors: dict[str, int] | None = None


@dataclass(slots=True)
class _Session:
    """Reconciliation state of one unreconciled session."""

    candidate: reboot.Marker
    verdict: str | None = None
    tier: str | None = None
    refresh_done: bool = False


class Reconciler:
    """Refresh the light zones after authentication; detect hub restarts."""

    def __init__(
        self, hass: HomeAssistant, entry: LegrandRFLCConfigEntry, hub: Hub
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._hub = hub
        # Light entities by zone ID.
        self._entities: dict[int, Any] = {}
        # Zones of the running refresh whose report has not arrived yet.
        self._waiting: set[int] = set()
        self._all_reported = asyncio.Event()
        self._refresh_task: asyncio.Task[None] | None = None
        self._cap_task: asyncio.Task[None] | None = None
        self._shut_down = False
        # Marker of the last trusted session; None before the first one.
        self._baseline: reboot.Marker | None = None
        # True while frames update the baseline live.
        self._trusted = False
        # Marker of the session that is not trusted (yet).
        self._candidate = reboot.Marker()
        self._session: _Session | None = None
        # After "unknown" at the cap: the old baseline, for a late proof.
        self._late: reboot.Marker | None = None
        self._restart = RestartInfo()
        self._listeners: list[Callable[[], None]] = []
        hub.on(hub.EVENT_AUTHENTICATED, self._on_authenticated)
        hub.on(hub.EVENT_DISCONNECTED, self._on_disconnected)
        hub.on(hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report)
        # ID:0 carries every frame the hub sends unasked (pings, the minute
        # broadcasts, debug frames, which have no Service); the
        # ReportSystemProperties reply carries the request's ID.
        hub.on(hub.EVENT_BROADCAST, self._on_marker_frame)
        hub.on(hub.EVENT_REPORT_SYSTEM_PROPERTIES, self._on_marker_frame)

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
        if self._restart.boot_estimate is None:
            if (estimate := self._boot_estimate(marker)) is not None:
                self._set_restart(boot_estimate=estimate)

    # ---- light entities ----

    @callback
    def register(self, zid: int, entity: Any) -> None:
        """Refresh zone zid, shown by entity, after every authentication."""
        self._entities[zid] = entity

    @callback
    def unregister(self, zid: int) -> None:
        """Stop refreshing zone zid."""
        self._entities.pop(zid, None)
        self._waiting.discard(zid)
        if not self._waiting:
            self._all_reported.set()

    # ---- lifecycle ----

    @callback
    def async_shutdown(self) -> None:
        """Cancel the tasks and stop listening to the hub (entry unload)."""
        self._shut_down = True
        self._cancel()
        self._session = None
        self._listeners.clear()
        hub = self._hub
        for event, handler in (
            (hub.EVENT_AUTHENTICATED, self._on_authenticated),
            (hub.EVENT_DISCONNECTED, self._on_disconnected),
            (hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report),
            (hub.EVENT_BROADCAST, self._on_marker_frame),
            (hub.EVENT_REPORT_SYSTEM_PROPERTIES, self._on_marker_frame),
        ):
            with contextlib.suppress(ValueError):
                hub.off(event, handler)

    def _cancel(self) -> None:
        current = asyncio.current_task()
        for name in ("_refresh_task", "_cap_task"):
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
        if self._shut_down:
            return
        if self._baseline is None:
            # First session: nothing to compare with; trusted at once.
            self._baseline = self._candidate
            self._trusted = True
            self._refine_boot_estimate(self._baseline)
            return
        self._trusted = False
        self._session = _Session(candidate=self._candidate)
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
        if (session := self._session) is not None:
            if session.candidate.announced_restart and self._baseline is not None:
                # The reset after an announcement is unconditional: any
                # later session is with a new boot.
                self._baseline.announced_restart = True
            self._session = None
        self._trusted = False
        self._candidate = reboot.Marker()
        self._late = None

    async def _on_zone_report(self, message: Mapping) -> None:
        hub = self._hub
        if hub.ZID not in message or hub.StatusError(message):
            return
        self._waiting.discard(message[hub.ZID])
        if not self._waiting:
            self._all_reported.set()

    async def _on_marker_frame(self, message: Mapping) -> None:
        marker = self._baseline if self._trusted else self._candidate
        if marker is None:
            return
        if reboot.update(marker, message, time.monotonic()):
            session = self._session
            if session is not None and session.verdict is None:
                self._evaluate()
            elif self._trusted or session is not None:
                # The boot of this marker is known.
                self._refine_boot_estimate(marker)
                if self._late is not None:
                    self._evaluate_late(marker)
        if isinstance(message, Mapping):
            self._read_watchdog_and_errors(message)

    def _read_watchdog_and_errors(self, message: Mapping) -> None:
        if message.get(self._hub.SERVICE) == _BROADCAST_DIAGNOSTICS:
            errors: dict[str, int] = {}
            for key in DIAGNOSTIC_ERRORS:
                value = message.get(key, 0)
                errors[key] = value if type(value) is int else 0
            self._set_restart(diagnostic_errors=errors)
        elif reboot.is_watchdog_normal(message):
            self._set_restart(watchdog_normal_at=dt_util.utcnow())

    # ---- the verdict ----

    def _evaluate(self) -> None:
        session = self._session
        if session is None or session.verdict is not None or self._baseline is None:
            return
        verdict, tier = reboot.decide(self._baseline, session.candidate)
        if verdict is not None:
            self._decided(session, verdict, tier)

    async def _async_cap(self) -> None:
        await asyncio.sleep(VERDICT_CAP)
        self._cap_task = None
        session = self._session
        if session is not None and session.verdict is None:
            self._decided(session, reboot.UNKNOWN, None, at_cap=True)

    def _decided(
        self,
        session: _Session,
        verdict: str,
        tier: str | None,
        *,
        at_cap: bool = False,
    ) -> None:
        host = self._hub.host()
        session.verdict, session.tier = verdict, tier
        if self._cap_task is not None and not at_cap:
            self._cap_task.cancel()
            self._cap_task = None
        _LOGGER.info(
            "%s: reconnection verdict: %s (tier %s)",
            host,
            verdict,
            tier if tier is not None else f"none, {VERDICT_CAP} s limit",
        )
        changes: dict[str, Any] = {
            "verdict": verdict,
            "tier": tier,
            "detected_at": dt_util.utcnow(),
        }
        if verdict != reboot.NOT_REBOOTED or self._restart.boot_estimate is None:
            # A new boot, or maybe one: only this session's data counts.
            changes["boot_estimate"] = self._boot_estimate(session.candidate)
        self._set_restart(**changes)
        if verdict == reboot.UNKNOWN:
            _LOGGER.warning(
                "%s: cannot tell whether the hub restarted (%s); its report "
                "wins",
                host,
                f"tier {tier}"
                if tier is not None
                else f"no proof within {VERDICT_CAP} s",
            )
            if at_cap and self._baseline is not None:
                self._late = dataclasses.replace(self._baseline)
        self._maybe_reconciled()

    def _evaluate_late(self, marker: reboot.Marker) -> None:
        """After "unknown" at the cap: a proof that comes later."""
        assert self._late is not None
        verdict, tier = reboot.decide(self._late, marker)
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
                "%s: the hub had restarted (tier %s, proof after the %s s limit)",
                host,
                tier,
                VERDICT_CAP,
            )
            changes["boot_estimate"] = self._boot_estimate(marker)
        self._set_restart(**changes)

    def _maybe_reconciled(self) -> None:
        """Promote the candidate once the session is reconciled."""
        session = self._session
        if session is None or session.verdict is None or not session.refresh_done:
            return
        self._session = None
        self._baseline = session.candidate
        self._trusted = True
        self._refine_boot_estimate(self._baseline)

    # ---- the refresh ----

    async def _async_request(self, zids: list[int]) -> None:
        hub = self._hub
        for zid in zids:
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
