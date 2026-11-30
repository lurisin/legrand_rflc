"""Tests for the Legrand RFLC diagnostics platform."""

from __future__ import annotations

import errno
from collections.abc import Callable
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_AUTHENTICATION, CONF_HOST, CONF_MAC
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.legrand_rflc.const import DOMAIN, LegrandRFLCData
from custom_components.legrand_rflc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.legrand_rflc.reconcile import Reconciler

from .conftest import MOCK_HOST, MOCK_KEY_HEX, MOCK_MAC, MockHub, make_zone

# The restart info before any reconnection.
NO_RESTART_INFO = {
    "boot_estimate": None,
    "verdict": None,
    "tier": None,
    "detected_at": None,
    "reasserted_zones": [],
    "failed_reasserts": [],
    "from_saved_state": None,
    "watchdog_normal_at": None,
    "diagnostic_errors": None,
}


async def test_diagnostics_connected(hass: HomeAssistant) -> None:
    """Test diagnostics when hub is connected."""
    hub = MockHub(
        zones=[make_zone(0, "Living Room", "Dimmer", True, 75)],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_MAC: MOCK_MAC,
            CONF_AUTHENTICATION: MOCK_KEY_HEX,
        },
        unique_id=MOCK_HOST,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = LegrandRFLCData(
        hub=hub, reconciler=Reconciler(hass, entry, hub)
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["hub"]["connected"] is True
    assert diag["hub"]["authenticated"] is True
    assert diag["hub"]["host"] == MOCK_HOST
    # Auth key should be redacted.
    assert diag["config_entry"][CONF_AUTHENTICATION] == "**REDACTED**"
    assert "zones" in diag
    assert len(diag["zones"]) == 1
    assert diag["zones"][0]["zid"] == 0
    assert diag["restart"] == NO_RESTART_INFO


async def test_diagnostics_disconnected(hass: HomeAssistant) -> None:
    """Test diagnostics when hub is disconnected."""
    hub = MockHub()
    hub.connected = False
    hub.authenticated = False

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: MOCK_HOST, CONF_MAC: MOCK_MAC},
        unique_id=MOCK_HOST,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = LegrandRFLCData(
        hub=hub, reconciler=Reconciler(hass, entry, hub)
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["hub"]["connected"] is False
    assert "zones" not in diag
    assert diag["restart"] == NO_RESTART_INFO


def _entry(hass: HomeAssistant, hub: MockHub) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: MOCK_HOST, CONF_MAC: MOCK_MAC},
        unique_id=MOCK_HOST,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = LegrandRFLCData(
        hub=hub, reconciler=Reconciler(hass, entry, hub)
    )
    return entry


async def test_diagnostics_zone_properties(hass: HomeAssistant) -> None:
    """Each zone carries the PropertyList of its own report."""
    zones = [
        make_zone(0, "Living Room", "Dimmer", True, 75),
        make_zone(1, "Kitchen", "Switch", False),
    ]
    hub = MockHub(zones=zones)

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert diag["zones"] == [
        {"zid": zone["zid"], "properties": zone["properties"]} for zone in zones
    ]
    assert hub.pending_replies() == []


async def test_diagnostics_ignores_another_zones_report(
    hass: HomeAssistant,
) -> None:
    """A report for another ZID is not taken for the zone's properties."""
    hub = MockHub(
        zones=[
            make_zone(0, "Living Room", "Dimmer", True, 75),
            make_zone(1, "Kitchen", "Switch", False),
        ]
    )
    respond = hub._respond

    async def swapped(_id: int, message: dict) -> None:
        if message.get("Service") == "ReportZoneProperties":
            message = {**message, "ZID": 1 - message["ZID"]}
        await respond(_id, message)

    hub._respond = swapped

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert diag["zones"] == [
        {"zid": 0, "properties": {}},
        {"zid": 1, "properties": {}},
    ]


async def test_diagnostics_hub_lost_during_queries(hass: HomeAssistant) -> None:
    """A disconnect between two zone queries ends them without waiting."""
    hub = MockHub(
        zones=[
            make_zone(0, "Living Room", "Dimmer", True, 75),
            make_zone(1, "Kitchen", "Switch", False),
        ]
    )
    respond = hub._respond

    async def drop_after_first_zone(_id: int, message: dict) -> None:
        await respond(_id, message)
        if message.get("ZID") == 0:
            await hub.disconnect()

    hub._respond = drop_after_first_zone

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert [zone["zid"] for zone in diag["zones"]] == [0]


def _no_reply(hub: MockHub, unanswered: Callable[[dict], bool]) -> None:
    """Make the hub never reply to the messages that unanswered selects."""
    respond = hub._respond

    async def respond_unless(_id: int, message: dict) -> None:
        if not unanswered(message):
            await respond(_id, message)

    hub._respond = respond_unless


async def test_diagnostics_zone_list_timeout_leaves_no_reply_handler(
    hass: HomeAssistant, scaled_timeouts: None
) -> None:
    """No ListZones reply: no zones, and its reply handler is removed."""
    hub = MockHub(zones=[make_zone(0, "Living Room", "Dimmer", True, 75)])
    _no_reply(hub, lambda message: message.get("Service") == "ListZones")

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert "zones" not in diag
    assert hub.pending_replies() == []


async def test_diagnostics_zone_timeout_leaves_no_reply_handler(
    hass: HomeAssistant, scaled_timeouts: None
) -> None:
    """No report for a zone: no properties, and its reply handler is removed."""
    zones = [
        make_zone(0, "Living Room", "Dimmer", True, 75),
        make_zone(1, "Kitchen", "Switch", False),
    ]
    hub = MockHub(zones=zones)
    _no_reply(
        hub,
        lambda message: message.get("Service") == "ReportZoneProperties"
        and message.get("ZID") == 1,
    )

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert diag["zones"] == [
        {"zid": 0, "properties": zones[0]["properties"]},
        {"zid": 1, "properties": {}},
    ]
    assert hub.pending_replies() == []


def _socket_error_on(hub: MockHub, failing: Callable[[dict], bool]) -> None:
    """Make handle_send raise what a failed recv stores, for some messages.

    OSError(EHOSTUNREACH) is what StreamWriter.drain() raises after asyncio
    stored a failed recv in the reader; it is not a ConnectionError.
    """
    handle_send = hub.handle_send

    async def handle_send_or_fail(handler, message: dict):
        if failing(message):
            raise OSError(errno.EHOSTUNREACH, "No route to host")
        return await handle_send(handler, message)

    hub.handle_send = handle_send_or_fail


async def test_diagnostics_socket_error_on_the_zone_list(
    hass: HomeAssistant,
) -> None:
    """A socket error at the zone list query: the diagnostics without zones."""
    hub = MockHub(zones=[make_zone(0, "Living Room", "Dimmer", True, 75)])
    _socket_error_on(hub, lambda message: message.get("Service") == "ListZones")

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert diag["hub"]["connected"] is True
    assert "zones" not in diag
    assert hub.pending_replies() == []


async def test_diagnostics_socket_error_between_zone_queries(
    hass: HomeAssistant,
) -> None:
    """A socket error at a zone query ends the queries without waiting."""
    zones = [
        make_zone(0, "Living Room", "Dimmer", True, 75),
        make_zone(1, "Kitchen", "Switch", False),
    ]
    hub = MockHub(zones=zones)
    _socket_error_on(
        hub,
        lambda message: message.get("Service") == "ReportZoneProperties"
        and message.get("ZID") == 1,
    )

    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, hub))

    assert diag["zones"] == [{"zid": 0, "properties": zones[0]["properties"]}]
    assert hub.pending_replies() == []
