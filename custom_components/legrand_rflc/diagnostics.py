"""Diagnostics support for the Legrand RFLC integration."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_AUTHENTICATION
from homeassistant.core import HomeAssistant

from .const import LegrandRFLCConfigEntry
from .reconcile import RestartInfo

_LOGGER: Final = logging.getLogger(__name__)

TO_REDACT: Final = {CONF_AUTHENTICATION}


def _restart_info(info: RestartInfo) -> dict[str, Any]:
    """The Reconciler's restart info, datetimes as ISO 8601 strings."""
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in dataclasses.asdict(info).items()
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: LegrandRFLCConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = entry.runtime_data.hub

    diag: dict[str, Any] = {
        "config_entry": async_redact_data(dict(entry.data), TO_REDACT),
        "hub": {
            "host": hub.host(),
            "connected": hub.connected,
            "authenticated": hub.authenticated,
        },
        # Kept across reconnections: also useful while disconnected.
        "restart": _restart_info(entry.runtime_data.reconciler.restart_info),
        # The store kept across HA restarts and entry reloads: zones, the
        # hub's boot identity (the baseline) and when it was saved.
        "saved_state": entry.runtime_data.reconciler.saved_state,
    }

    if not (hub.connected and hub.authenticated):
        return diag

    # Query zone list from the hub.
    zone_list_future: asyncio.Future[list[Mapping]] = (
        asyncio.get_running_loop().create_future()
    )

    async def handle_zones(message: Mapping) -> None:
        try:
            hub.StatusError(message).raise_if()
        except hub.StatusError:
            if not zone_list_future.done():
                zone_list_future.set_result([])
            return
        if not zone_list_future.done():
            zone_list_future.set_result(message.get(hub.ZONE_LIST, []))

    try:
        cancel = await hub.handle_send(handle_zones, hub.compose_list_zones())
    except OSError:  # NotConnectedError, or what the socket stored
        return diag
    try:
        zone_items = await asyncio.wait_for(zone_list_future, timeout=5.0)
    except TimeoutError:
        _LOGGER.warning("Timeout querying zone list for diagnostics")
        return diag
    finally:
        cancel()

    # Query each zone's properties.
    zones: list[dict[str, Any]] = []
    for item in zone_items:
        zid: int = item[hub.ZID]
        zone_future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )

        async def handle_zone(
            msg: Mapping,
            _future: asyncio.Future[dict[str, Any]] = zone_future,
            _zid: int = zid,
        ) -> None:
            if _future.done():
                return
            # Only this zone's report: error replies carry no ZID.
            if (
                hub.StatusError(msg)
                or msg.get(hub.SERVICE) != hub.REPORT_ZONE_PROPERTIES
                or msg.get(hub.ZID) != _zid
            ):
                _future.set_result({})
                return
            _future.set_result(dict(msg.get(hub.PROPERTY_LIST, {})))

        try:
            cancel = await hub.handle_send(
                handle_zone, hub.compose_report_zone_properties(zid)
            )
        except OSError:  # NotConnectedError, or what the socket stored
            break
        try:
            props = await asyncio.wait_for(zone_future, timeout=5.0)
        except TimeoutError:
            props = {}
        finally:
            cancel()

        zones.append({"zid": zid, "properties": props})

    diag["zones"] = zones
    return diag
