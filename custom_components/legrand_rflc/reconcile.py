"""Bring the light entities up to date after each (re)authentication.

One Reconciler per config entry. It is created before hub.loop() starts and
lives as long as the entry; the light entities register with it.

On every EVENT_AUTHENTICATED with zones registered, it starts a refresh in
a background task of the config entry. The handler itself only schedules:
it runs inside the Hub's frame reader, so it must never wait for a frame.
The refresh sends ReportZoneProperties for every registered zone back to
back with hub.send() (no reply handler), asks again after REFRESH_RETRY for
the zones whose report has not arrived, and logs a WARNING for the zones
still missing after a second REFRESH_RETRY. The replies are applied by each
entity's own "Service:ReportZoneProperties:<zid>" subscription; the
Reconciler only tracks which zones have reported.

EVENT_DISCONNECTED cancels the refresh; it schedules nothing, so the
disconnect that hub.cancel() causes at unload starts no work.

Every wait goes through the module-level asyncio name, so the tests can
scale it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, REFRESH_RETRY
from .hub import Hub

if TYPE_CHECKING:
    from .const import LegrandRFLCConfigEntry

_LOGGER: Final = logging.getLogger(__name__)


class Reconciler:
    """Refresh the registered light zones from the hub after authentication."""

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
        self._task: asyncio.Task[None] | None = None
        self._shut_down = False
        hub.on(hub.EVENT_AUTHENTICATED, self._on_authenticated)
        hub.on(hub.EVENT_DISCONNECTED, self._on_disconnected)
        hub.on(hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report)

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
        """Cancel the refresh and stop listening to the hub (entry unload)."""
        self._shut_down = True
        self._cancel()
        hub = self._hub
        for event, handler in (
            (hub.EVENT_AUTHENTICATED, self._on_authenticated),
            (hub.EVENT_DISCONNECTED, self._on_disconnected),
            (hub.EVENT_REPORT_ZONE_PROPERTIES, self._on_zone_report),
        ):
            with contextlib.suppress(ValueError):
                hub.off(event, handler)

    def _cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._waiting.clear()

    # ---- hub events (run in the frame reader: never wait here) ----

    async def _on_authenticated(self, *_args: object) -> None:
        self._cancel()
        if self._shut_down or not self._entities:
            return
        self._waiting = set(self._entities)
        self._all_reported = asyncio.Event()
        self._task = self._entry.async_create_background_task(
            self._hass,
            self._async_refresh(),
            f"{DOMAIN} refresh {self._hub.host()}",
            eager_start=False,
        )

    async def _on_disconnected(self, *_args: object) -> None:
        self._cancel()

    async def _on_zone_report(self, message: Mapping) -> None:
        hub = self._hub
        if hub.ZID not in message or hub.StatusError(message):
            return
        self._waiting.discard(message[hub.ZID])
        if not self._waiting:
            self._all_reported.set()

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
        host = self._hub.host()
        try:
            await self._async_request(sorted(self._waiting))
            if not (missing := await self._async_wait_reports()):
                return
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
