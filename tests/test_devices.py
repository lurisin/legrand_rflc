"""The hub and zone devices: each zone is connected via the hub.

Home Assistant 2026.8 added DeviceInfo's via_device_id and deprecated
via_device; from 2026.9 via_device is reported, and the report raises when
the caller is core. Changing a light's entity_id from the UI re-adds the
entity from the config integration, so with via_device the light was left
without state. These tests pin the device tree, the rename, and the devices
kept across a reload, a restart and the update from 1.3.0.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock, patch

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.typing import UNDEFINED

from custom_components.legrand_rflc import light as light_module
from custom_components.legrand_rflc.const import DOMAIN

from .conftest import EMULATED_HOST, INIT_PATCH, EmulatedIntegration
from .test_restart_persist import Restarter

HUB_NAME = "Whole House Lighting Controller"
DIMMER_ON = 0  # Living Room, on at 75
SWITCH_OFF = 1  # Kitchen
SWITCH_ON = 2  # Porch


def _unique_id(zid: int) -> str:
    return f"{EMULATED_HOST}:{zid}"


@contextlib.contextmanager
def _device_registry_reports() -> Iterator[Mock]:
    """Record the deprecations the device registry reports (still reported)."""
    with patch.object(dr, "report_usage", wraps=dr.report_usage) as spy:
        yield spy


def _reported(spy: Mock) -> list[str]:
    return [str(call.args[0]) for call in spy.call_args_list]


def _forget_reported_call_sites() -> None:
    """Let HA log again a deprecated call it already logged in this test.

    HA logs a custom integration's deprecated call once per call site (file
    and line) and run; the harness forgets them only after each test.
    """
    frame._REPORTED_INTEGRATIONS.clear()


def _device_problems(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Warnings and errors about devices or adding entities."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and any(
            text in record.getMessage()
            for text in ("via_device", "adding entity", "device_registry")
        )
    ]


def _zone_devices(
    hass: HomeAssistant, entry_id: str
) -> tuple[dr.DeviceEntry, dict[int, dr.DeviceEntry]]:
    """The hub device, and the zone devices by ZID."""
    hub_device = None
    zones: dict[int, dr.DeviceEntry] = {}
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id):
        (identifier,) = device.identifiers
        assert identifier[0] == DOMAIN
        if identifier[1] == EMULATED_HOST:
            hub_device = device
        else:
            host, zid = identifier[1].rsplit(":", 1)
            assert host == EMULATED_HOST
            zones[int(zid)] = device
    assert hub_device is not None
    return hub_device, zones


def _snapshot(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """What dashboards and automations depend on: devices and entities."""
    devices = {
        device.id: (
            device.identifiers,
            device.via_device_id,
            device.name,
            device.name_by_user,
            device.area_id,
            device.labels,
            device.disabled_by,
        )
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    }
    entities = {
        entity.unique_id: (
            entity.entity_id,
            entity.device_id,
            entity.name,
            entity.area_id,
            entity.labels,
            entity.disabled_by,
        )
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }
    return {"devices": devices, "entities": entities}


def _customize(hass: HomeAssistant, entry_id: str) -> None:
    """Names, an area and a label set by the user, on devices and a light."""
    area = ar.async_get(hass).async_create("Upstairs")
    label = lr.async_get(hass).async_create("Evening")
    devices = dr.async_get(hass)
    hub_device, zones = _zone_devices(hass, entry_id)
    devices.async_update_device(hub_device.id, area_id=area.id)
    devices.async_update_device(
        zones[DIMMER_ON].id,
        name_by_user="Reading lamp",
        area_id=area.id,
        labels={label.label_id},
    )
    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("light", DOMAIN, _unique_id(SWITCH_ON))
    assert entity_id is not None
    entities.async_update_entity(
        entity_id,
        new_entity_id="light.front_door",
        name="Front door",
        labels={label.label_id},
    )


def _assert_connected_via_the_hub(hass: HomeAssistant, entry_id: str) -> None:
    hub_device, zones = _zone_devices(hass, entry_id)
    assert hub_device.via_device_id is None
    for zid, device in zones.items():
        assert device.via_device_id == hub_device.id, zid


def _fields(info: Any) -> dict[str, Any]:
    """The keys a DeviceInfo sets: a dict before HA 2026.11, then a dataclass."""
    if isinstance(info, dict):
        return dict(info)
    return {
        field.name: getattr(info, field.name)
        for field in dataclasses.fields(info)
        if getattr(info, field.name) is not UNDEFINED
    }


async def _call_light(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call(
        "light", service, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


# ---- the device tree ----


async def test_startup_reports_no_deprecated_device_info(
    hass: HomeAssistant,
    emulated: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Adding the lights reports nothing: no via_device warning in the log."""
    with _device_registry_reports() as reports:
        await emulated.async_setup()
    assert _reported(reports) == []
    assert _device_problems(caplog) == []


async def test_each_zone_device_is_connected_via_the_hub(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """One hub device, one device per zone, each connected via the hub."""
    emulated = emulated_setup
    entry = emulated.entry
    hub_device, zones = _zone_devices(hass, entry.entry_id)

    assert hub_device.identifiers == {(DOMAIN, EMULATED_HOST)}
    assert hub_device.name == HUB_NAME
    assert hub_device.via_device_id is None
    assert entry.runtime_data.hub_device_id == hub_device.id

    assert set(zones) == set(emulated.emulator.zones)
    entities = er.async_get(hass)
    for zid, zone in emulated.emulator.zones.items():
        device = zones[zid]
        assert device.identifiers == {(DOMAIN, _unique_id(zid))}
        assert device.via_device_id == hub_device.id
        assert (device.name, device.manufacturer, device.model) == (
            zone.name,
            "Legrand",
            "LC7001",
        )
        registry_entry = entities.async_get(emulated.entity_id(zid))
        assert registry_entry is not None
        assert registry_entry.unique_id == _unique_id(zid)
        assert registry_entry.device_id == device.id


def test_the_version_check_matches_this_home_assistant() -> None:
    """via_device_id is chosen exactly when the device registry accepts it."""
    parameters = inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
    assert light_module._HAS_VIA_DEVICE_ID is ("via_device_id" in parameters)


@pytest.mark.parametrize(
    ("has_via_device_id", "hub_device_id", "link"),
    [
        (True, "hub-device-id", {"via_device_id": "hub-device-id"}),
        (True, None, {}),
        (False, "hub-device-id", {"via_device": (DOMAIN, EMULATED_HOST)}),
    ],
    ids=["ha-2026.8-and-later", "no-hub-device-id", "before-ha-2026.8"],
)
async def test_the_link_to_the_hub_follows_the_home_assistant_version(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    has_via_device_id: bool,
    hub_device_id: str | None,
    link: dict[str, Any],
) -> None:
    """via_device_id from HA 2026.8; via_device before; never both or None."""
    emulated = emulated_setup
    entity = emulated.entity(DIMMER_ON)
    with (
        patch.object(light_module, "_HAS_VIA_DEVICE_ID", has_via_device_id),
        patch.object(entity, "_hub_device_id", hub_device_id),
    ):
        info = entity.device_info
    assert _fields(info) == {
        "identifiers": {(DOMAIN, _unique_id(DIMMER_ON))},
        "manufacturer": "Legrand",
        "model": "LC7001",
        "name": emulated.emulator.zones[DIMMER_ON].name,
        **link,
    }


# ---- renaming a light from the UI ----


@pytest.mark.parametrize("integration_frame_path", ["homeassistant/components/config"])
async def test_renaming_a_light_keeps_it_working(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    integration_frame_path: str,
) -> None:
    """A new entity_id, and back: the light keeps its state and responds."""
    emulated = emulated_setup
    emulator = emulated.emulator
    entities = er.async_get(hass)
    old_id = emulated.entity_id(DIMMER_ON)
    new_id = f"{old_id}_renamed"
    before = hass.states.get(old_id)
    assert before is not None
    assert before.state == STATE_ON
    registry_entry = entities.async_get(old_id)
    assert registry_entry is not None
    device_id = registry_entry.device_id
    devices_before = _snapshot(hass, emulated.entry.entry_id)["devices"]

    # From here on the calls come from integration_frame_path, the config
    # integration (core), as when the entity_id is changed from the UI.
    request.getfixturevalue("mock_integration_frame")
    with _device_registry_reports() as reports:
        for previous, current in ((old_id, new_id), (new_id, old_id)):
            entities.async_update_entity(previous, new_entity_id=current)
            await hass.async_block_till_done()

            assert hass.states.get(previous) is None
            state = hass.states.get(current)
            assert state is not None, current
            assert state.state == STATE_ON
            assert state.attributes[ATTR_BRIGHTNESS] == before.attributes[ATTR_BRIGHTNESS]
            registry_entry = entities.async_get(current)
            assert registry_entry is not None
            assert registry_entry.unique_id == _unique_id(DIMMER_ON)
            assert registry_entry.device_id == device_id

            await _call_light(hass, "turn_off", current)
            await emulated.wait_states({DIMMER_ON: STATE_OFF})
            assert emulator.zones[DIMMER_ON].lamp_on is False
            await _call_light(hass, "turn_on", current)
            await emulated.wait_states({DIMMER_ON: STATE_ON})
            assert emulator.zones[DIMMER_ON].lamp_on is True

    assert _reported(reports) == []
    assert _device_problems(caplog) == []
    assert _snapshot(hass, emulated.entry.entry_id)["devices"] == devices_before


# ---- the same devices after a reload, a restart and the update ----


async def test_a_reload_and_a_restart_keep_the_devices(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same devices, links, names, areas, labels and entity_ids."""
    emulated = emulated_setup
    entry_id = emulated.entry.entry_id
    _customize(hass, entry_id)
    await hass.async_block_till_done()
    await emulated.wait_zones_loaded()
    before = _snapshot(hass, entry_id)
    _assert_connected_via_the_hub(hass, entry_id)
    restarter = Restarter(hass, emulated)
    _forget_reported_call_sites()

    with _device_registry_reports() as reports:
        with patch(f"{INIT_PATCH}.Hub", restarter._make_hub):
            assert await hass.config_entries.async_reload(entry_id)
        await emulated.wait_zones_loaded()
        await hass.async_block_till_done()
        assert _snapshot(hass, entry_id) == before

        await restarter.stop()
        assert await restarter.start()
        assert _snapshot(hass, entry_id) == before

    _assert_connected_via_the_hub(hass, entry_id)
    assert hass.states.get("light.front_door") is not None
    assert _reported(reports) == []
    assert _device_problems(caplog) == []


def _device_info_1_3_0(self: Any) -> DeviceInfo:
    """light.py's device_info in 1.3.0, which registered the devices."""
    return DeviceInfo(
        identifiers={(DOMAIN, self._attr_unique_id)},
        manufacturer="Legrand",
        model="LC7001",
        name=self._zone_name,
        via_device=(DOMAIN, self._hub.host()),
    )


async def test_the_devices_of_1_3_0_are_kept(
    hass: HomeAssistant,
    emulated: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The update from 1.3.0 keeps every device and what the user set."""
    # HA runs 1.3.0, which registers the devices; the user customizes them.
    legacy = property(_device_info_1_3_0)
    with patch.object(light_module._Switch, "device_info", legacy):
        await emulated.async_setup()
    entry_id = emulated.entry.entry_id
    restarter = Restarter(hass, emulated)
    await restarter.stop()
    _assert_connected_via_the_hub(hass, entry_id)
    _customize(hass, entry_id)
    before = _snapshot(hass, entry_id)
    assert len(before["devices"]) == 1 + len(emulated.emulator.zones)
    caplog.clear()
    _forget_reported_call_sites()

    # HA starts with this version.
    with _device_registry_reports() as reports:
        assert await restarter.start()

    assert _snapshot(hass, entry_id) == before
    _assert_connected_via_the_hub(hass, entry_id)
    assert emulated.entity_id(SWITCH_ON) == "light.front_door"
    assert emulated.states() == {
        DIMMER_ON: STATE_ON,
        SWITCH_OFF: STATE_OFF,
        SWITCH_ON: STATE_ON,
    }
    assert _reported(reports) == []
    assert _device_problems(caplog) == []
