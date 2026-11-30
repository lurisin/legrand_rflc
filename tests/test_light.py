"""Tests for the Legrand RFLC light platform."""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_TRANSITION,
    ColorMode,
    LightEntityFeature,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_ICON,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.legrand_rflc import light
from custom_components.legrand_rflc.const import DOMAIN, LegrandRFLCData
from custom_components.legrand_rflc.hub import Composer

LIGHT_PATCH = "custom_components.legrand_rflc.light"

from .conftest import (
    DEFAULT_ZONES,
    MOCK_HOST,
    NO_REPLY,
    MockHub,
    async_setup_with_hub,
)


@pytest.fixture
async def setup_lights(setup_integration: MockHub) -> MockHub:
    """Set up the integration and return the mock hub."""
    return setup_integration


# ---- Entity creation ----


async def test_dimmer_entity_created(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test a dimmer zone creates a light entity with brightness."""
    state = hass.states.get("light.living_room")
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_BRIGHTNESS) is not None


async def test_switch_entity_created(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test a switch zone creates a light entity without brightness."""
    state = hass.states.get("light.kitchen")
    assert state is not None
    assert state.state == STATE_OFF


# ---- Icons ----


async def test_lights_use_domain_default_icons(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Lights set no icon, so the light domain's on/off icons apply."""
    icons = json.loads(
        (Path(light.__file__).parent / "icons.json").read_text(encoding="utf-8")
    )
    assert "entity" not in icons
    assert set(icons["services"]) == {"all_on", "all_off"}

    for entity_id in ("light.living_room", "light.kitchen"):
        state = hass.states.get(entity_id)
        assert state is not None
        assert ATTR_ICON not in state.attributes


# ---- State updates via events ----


async def test_zone_properties_changed(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test entity state updates on zone property change events."""
    hub = setup_lights

    # Simulate the hub pushing a property change.
    await hub.emit(
        f"{hub.EVENT_ZONE_PROPERTIES_CHANGED}:1",
        {
            hub.SERVICE: "ZonePropertiesChanged",
            hub.ZID: 1,
            hub.PROPERTY_LIST: {hub.POWER: True},
        },
    )
    await hass.async_block_till_done()

    state = hass.states.get("light.kitchen")
    assert state is not None
    assert state.state == STATE_ON


async def test_dimmer_brightness_update(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test dimmer brightness updates on zone property change."""
    hub = setup_lights

    await hub.emit(
        f"{hub.EVENT_ZONE_PROPERTIES_CHANGED}:0",
        {
            hub.SERVICE: "ZonePropertiesChanged",
            hub.ZID: 0,
            hub.PROPERTY_LIST: {hub.POWER_LEVEL: 50, hub.POWER: True},
        },
    )
    await hass.async_block_till_done()

    state = hass.states.get("light.living_room")
    assert state is not None
    # 50 / 100 * 255 = 127
    assert state.attributes[ATTR_BRIGHTNESS] == 127


# ---- Commands ----


async def test_switch_turn_on(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test turning on a switch."""
    await hass.services.async_call(
        "light",
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: "light.kitchen"},
        blocking=True,
    )
    # No exception means success; the mock hub returned Success.


async def test_switch_turn_off(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test turning off a switch."""
    await hass.services.async_call(
        "light",
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: "light.kitchen"},
        blocking=True,
    )


async def test_dimmer_turn_on_with_brightness(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test turning on a dimmer with brightness."""
    await hass.services.async_call(
        "light",
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: "light.living_room", ATTR_BRIGHTNESS: 128},
        blocking=True,
    )


async def test_command_error_raises_ha_error(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test that a hub error response raises HomeAssistantError."""
    hub = setup_lights
    hub._set_zone_response = {
        "Status": "Error",
        "ErrorCode": "99",
        "ErrorText": "Zone busy",
    }

    with pytest.raises(HomeAssistantError, match="Zone busy"):
        await hass.services.async_call(
            "light",
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: "light.kitchen"},
            blocking=True,
        )


async def test_switch_command_timeout(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test that a switch command without a hub reply times out."""
    hub = setup_lights
    hub._set_zone_response = NO_REPLY

    with (
        patch(f"{LIGHT_PATCH}.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="in time") as exc_info,
    ):
        await hass.services.async_call(
            "light",
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: "light.kitchen"},
            blocking=True,
        )

    assert exc_info.value.translation_key == "command_timeout"
    assert exc_info.value.translation_placeholders == {"entity": "light.kitchen"}


async def test_dimmer_command_timeout(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test that a dimmer command without a hub reply times out."""
    hub = setup_lights
    hub._set_zone_response = NO_REPLY

    with (
        patch(f"{LIGHT_PATCH}.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="in time") as exc_info,
    ):
        await hass.services.async_call(
            "light",
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: "light.living_room", ATTR_BRIGHTNESS: 128},
            blocking=True,
        )

    assert exc_info.value.translation_key == "command_timeout"
    assert exc_info.value.translation_placeholders == {
        "entity": "light.living_room"
    }


# ---- Availability ----


async def test_availability_tracks_connection(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Test entity becomes unavailable when hub disconnects."""
    hub = setup_lights

    hub.connected = False
    await hub.emit(hub.EVENT_DISCONNECTED)
    await hass.async_block_till_done()

    state = hass.states.get("light.living_room")
    assert state is not None
    assert state.state == "unavailable"

    hub.connected = True
    hub.authenticated = True
    await hub.emit(hub.EVENT_AUTHENTICATED, MOCK_HOST)
    await hass.async_block_till_done()

    state = hass.states.get("light.living_room")
    assert state is not None
    assert state.state != "unavailable"


# ---- Brightness normalization ----


async def test_brightness_normalization() -> None:
    """Test brightness conversion between HA (0-255) and LC7001 (0-100)."""
    from custom_components.legrand_rflc.light import _Dimmer

    # LC7001 0 → HA 0
    assert _Dimmer._to_ha(0) == 0
    # LC7001 100 → HA 255
    assert _Dimmer._to_ha(100) == 255
    # LC7001 50 → HA 127
    assert _Dimmer._to_ha(50) == 127

    # HA 0 → LC7001 0
    assert _Dimmer._from_ha(0) == 0
    # HA 255 → LC7001 100
    assert _Dimmer._from_ha(255) == 100
    # HA 127 → LC7001 49 (truncation)
    assert _Dimmer._from_ha(127) == 49


# ---- Commands and the connection ----


def _entity(hass: HomeAssistant, entity_id: str) -> Any:
    return hass.data["light"].get_entity(entity_id)


async def test_command_while_disconnected_fails_at_once(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """handle_send raises NotConnectedError: a translated error, no handler."""
    hub = setup_lights
    hub.connected = False  # still flagged authenticated: handle_send refuses

    with pytest.raises(HomeAssistantError) as exc_info:
        await _entity(hass, "light.kitchen").async_turn_on()

    assert exc_info.value.translation_key == "not_connected"
    assert exc_info.value.translation_placeholders == {"entity": "light.kitchen"}
    assert hub.pending_replies() == []


async def test_command_before_authentication_fails_at_once(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """Connected but not authenticated: nothing is sent."""
    hub = setup_lights
    hub.authenticated = False
    hub.sent.clear()

    with pytest.raises(HomeAssistantError) as exc_info:
        await _entity(hass, "light.living_room").async_turn_off()

    assert exc_info.value.translation_key == "not_connected"
    assert hub.sent == []


async def test_command_timeout_leaves_no_reply_handler(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """After COMMAND_TIMEOUT the reply handler is removed (cancel())."""
    hub = setup_lights
    hub._set_zone_response = NO_REPLY

    with (
        patch(f"{LIGHT_PATCH}.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="in time"),
    ):
        await _entity(hass, "light.kitchen").async_turn_on()

    assert hub.pending_replies() == []


async def test_command_in_flight_fails_on_disconnect(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """A command waiting for its reply fails when the connection drops."""
    hub = setup_lights
    hub._set_zone_response = NO_REPLY
    command = asyncio.create_task(_entity(hass, "light.kitchen").async_turn_on())
    while not hub.pending_replies():
        await asyncio.sleep(0)
    await asyncio.sleep(0)

    await hub.disconnect()

    with pytest.raises(HomeAssistantError) as exc_info:
        await asyncio.wait_for(command, 1.0)
    assert exc_info.value.translation_key == "not_connected"
    assert hass.states.get("light.kitchen").state == STATE_UNAVAILABLE


async def test_command_failing_after_disconnect_leaves_nothing_unretrieved(
    hass: HomeAssistant,
    setup_lights: MockHub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A send that raises after the disconnect handler failed the command.

    The disconnect fails the command's future while handle_send() is still
    running; handle_send() then raises. The command reports not_connected
    and the future's own exception is retrieved, not logged by asyncio.
    """
    hub = setup_lights
    respond = hub._respond

    async def drop_then_fail(_id: int, message: dict) -> None:
        if message.get(hub.SERVICE) == "SetZoneProperties":
            await hub.disconnect()
            raise ConnectionResetError("Connection lost")
        await respond(_id, message)

    hub._respond = drop_then_fail

    with pytest.raises(HomeAssistantError) as exc_info:
        await _entity(hass, "light.kitchen").async_turn_on()
    translation_key = exc_info.value.translation_key
    # Its traceback keeps the command's frame, and so the future, alive.
    del exc_info
    gc.collect()

    assert translation_key == "not_connected"
    assert "exception was never retrieved" not in caplog.text


# ---- Zone reports ----


async def test_zone_report_applies_success_only(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """A report for the zone is applied, unless its Status is not Success."""
    hub = setup_lights
    event = f"{hub.EVENT_REPORT_ZONE_PROPERTIES}:1"
    report = {
        "ID": 99,
        hub.SERVICE: "ReportZoneProperties",
        hub.ZID: 1,
        hub.PROPERTY_LIST: {hub.POWER: True},
    }

    await hub.emit(event, {**report, "Status": "Error", "ErrorText": "busy"})
    assert hass.states.get("light.kitchen").state == STATE_OFF

    await hub.emit(event, {**report, "Status": "Success"})
    assert hass.states.get("light.kitchen").state == STATE_ON


async def test_refresh_after_reauthentication(
    hass: HomeAssistant, setup_lights: MockHub
) -> None:
    """On re-authentication every zone is asked for and its report applied."""
    hub = setup_lights
    await hub.disconnect()
    assert hass.states.get("light.kitchen").state == STATE_UNAVAILABLE
    hub._zones[1]["properties"][hub.POWER] = True  # wall switch meanwhile
    hub.sent_plain.clear()

    hub.connected = True
    hub.authenticated = True
    await hub.emit(hub.EVENT_AUTHENTICATED, MOCK_HOST)
    await hass.async_block_till_done()
    for _ in range(10):  # the refresh runs in a background task
        await asyncio.sleep(0)

    reports = [
        message[hub.ZID]
        for message in hub.sent_plain
        if message[hub.SERVICE] == "ReportZoneProperties"
    ]
    assert sorted(reports) == [0, 1]
    assert hass.states.get("light.kitchen").state == STATE_ON
    assert hass.states.get("light.living_room").state == STATE_ON


async def test_setup_logs_zone_error_reply(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error reply while listing the zones is logged; the others load."""
    hub = MockHub(zones=list(DEFAULT_ZONES))
    receive = hub.receive

    async def with_unknown_zone(message: dict) -> None:
        if message.get(hub.SERVICE) == "ListZones":
            zone_list = [*message[hub.ZONE_LIST], {hub.ZID: 9}]
            message = {**message, hub.ZONE_LIST: zone_list}
        await receive(message)

    hub.receive = with_unknown_zone
    await async_setup_with_hub(hass, mock_config_entry, hub)

    assert hass.states.get("light.living_room") is not None
    assert hass.states.get("light.kitchen") is not None
    assert f"{MOCK_HOST}: cannot read a zone's properties: Zone not found" in (
        caplog.text
    )
