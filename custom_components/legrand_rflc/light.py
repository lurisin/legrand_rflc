"""The Legrand RFLC integration light platform."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo

from .const import COMMAND_TIMEOUT, DOMAIN, REASSERT_CONFIRM, LegrandRFLCConfigEntry
from .hub import Hub, NotConnectedError
from .reconcile import ConfirmOn, OnThenOff, Reconciler
from .saved_state import SavedZone

_LOGGER: Final = logging.getLogger(__name__)

PARALLEL_UPDATES: Final = 1

# How a zone device names the hub it is connected via. Home Assistant 2026.8
# added DeviceInfo's via_device_id, the hub's device registry id, and
# deprecated via_device, the hub's identifier: from 2026.9 via_device is
# reported, and the report raises when core adds the entity (a light renamed
# from the UI); it stops working in 2027.8. Before 2026.8 only via_device
# exists. Chosen by version: DeviceInfo is a TypedDict until 2026.10 and a
# dataclass from 2026.11, so a check of the class itself is not reliable.
_HAS_VIA_DEVICE_ID: Final = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 8)


def _retrieve(future: asyncio.Future) -> None:
    """Done callback: mark an exception as retrieved (nobody may await it)."""
    if not future.cancelled():
        future.exception()


class _Switch(LightEntity):
    _attr_should_poll = False
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "switch"

    def __init__(
        self,
        hub: Hub,
        reconciler: Reconciler,
        zid: int,
        properties: Mapping,
        *,
        hub_device_id: str | None = None,
    ) -> None:
        self._hub = hub
        self._reconciler = reconciler
        self._zid = zid
        # Kept here: an entity_id change from the UI re-adds this object.
        self._hub_device_id = hub_device_id
        self._zone_name: str = properties[hub.NAME]
        self._attr_is_on: bool = properties[hub.POWER]
        self._device_type: str = properties[hub.DEVICE_TYPE]
        self._attr_unique_id = f"{hub.host()}:{zid}"
        self._was_available: bool | None = None
        # Replies awaited by commands in flight; failed on disconnect.
        self._commands: set[asyncio.Future[None]] = set()
        # Waiting for the hub to show the zone on (Power true in a report or
        # a ZonePropertiesChanged): set to True then, failed on disconnect.
        self._power_on: set[asyncio.Future[bool]] = set()
        # Listening to the hub (async_added_to_hass ran): writes allowed.
        self._listening = False

    @property
    def available(self) -> bool:
        """Return True if the hub is connected and authenticated."""
        return self._hub.connected and self._hub.authenticated

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this zone: a device connected via the hub."""
        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, self._attr_unique_id)},
            "manufacturer": "Legrand",
            "model": "LC7001",
            "name": self._zone_name,
        }
        if not _HAS_VIA_DEVICE_ID:
            info["via_device"] = (DOMAIN, self._hub.host())
        elif self._hub_device_id is not None:
            # Never None: None would remove the link of an existing device.
            info["via_device_id"] = self._hub_device_id
        return DeviceInfo(**info)

    async def async_added_to_hass(self) -> None:
        """Subscribe to hub events when entity is added."""
        hub = self._hub
        zid = self._zid
        hub.on(
            f"{hub.EVENT_ZONE_PROPERTIES_CHANGED}:{zid}",
            self._zone_properties_changed,
        )
        # Emitted only for ReportZoneProperties replies with this ZID,
        # whoever asked (the Reconciler's refresh after authentication).
        hub.on(f"{hub.EVENT_REPORT_ZONE_PROPERTIES}:{zid}", self._zone_report)
        self._listening = True
        self._reconciler.register(zid, self)
        hub.on(hub.EVENT_CONNECTED, self._on_availability_changed)
        hub.on(hub.EVENT_DISCONNECTED, self._on_disconnected)
        hub.on(hub.EVENT_AUTHENTICATED, self._on_authenticated)
        hub.on(hub.EVENT_UNAUTHENTICATED, self._on_availability_changed)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from hub events when entity is removed."""
        hub = self._hub
        zid = self._zid
        self._listening = False
        self._reconciler.unregister(zid)
        with contextlib.suppress(ValueError):
            hub.off(
                f"{hub.EVENT_ZONE_PROPERTIES_CHANGED}:{zid}",
                self._zone_properties_changed,
            )
        with contextlib.suppress(ValueError):
            hub.off(f"{hub.EVENT_REPORT_ZONE_PROPERTIES}:{zid}", self._zone_report)
        for event in (hub.EVENT_CONNECTED, hub.EVENT_UNAUTHENTICATED):
            with contextlib.suppress(ValueError):
                hub.off(event, self._on_availability_changed)
        with contextlib.suppress(ValueError):
            hub.off(hub.EVENT_DISCONNECTED, self._on_disconnected)
        with contextlib.suppress(ValueError):
            hub.off(hub.EVENT_AUTHENTICATED, self._on_authenticated)

    def _log_availability(self) -> None:
        """Log availability transitions (once per direction)."""
        now_available = self.available
        if self._was_available is not None and self._was_available != now_available:
            if now_available:
                _LOGGER.info("%s is available", self.entity_id)
            else:
                _LOGGER.warning("%s is unavailable", self.entity_id)
        self._was_available = now_available

    async def _on_availability_changed(self, *_args: object) -> None:
        """Handle hub connection/auth state changes."""
        self._log_availability()
        self.async_write_ha_state()

    async def _on_disconnected(self, *_args: object) -> None:
        """Fail the commands in flight: their replies can no longer arrive."""
        for command in self._commands:
            if not command.done():
                command.set_exception(self._not_connected())
        power_on, self._power_on = self._power_on, set()
        for future in power_on:
            if not future.done():
                future.set_exception(NotConnectedError("not connected to the hub"))
        await self._on_availability_changed()

    async def _on_authenticated(self, *_args: object) -> None:
        """Handle (re)authentication: available again.

        The Reconciler asks the hub for the zone's state; the reply is
        applied by _zone_report. Nothing here may wait: this runs in the
        hub's frame reader.
        """
        self._log_availability()
        self.async_write_ha_state()

    def _apply_properties(self, message: Mapping) -> None:
        """Apply zone properties from a hub message."""
        hub = self._hub
        if hub.PROPERTY_LIST in message:
            properties = message[hub.PROPERTY_LIST]
            if hub.POWER in properties:
                self._attr_is_on = properties[hub.POWER]

    async def _zone_properties_changed(self, message: Mapping) -> None:
        """Handle zone property change events from the hub."""
        self._reconciler.zone_changed(self._zid, message)
        self.resolve_power_on(message)
        self._apply_properties(message)
        self.async_write_ha_state()

    async def _zone_report(self, message: Mapping) -> None:
        """Apply a ReportZoneProperties reply for this zone (or hold it)."""
        if self._hub.StatusError(message):
            return
        self.resolve_power_on(message)
        if self._reconciler.zone_report(self, self._zid, message):
            self.apply_report(message)

    @callback
    def _async_write_ha_state(self) -> None:
        """Write the state, and tell the Reconciler what HA shows (saved)."""
        super()._async_write_ha_state()
        self._reconciler.zone_shown(self._zid, self.shown_zone())

    # ---- for the Reconciler ----

    def apply_report(self, message: Mapping) -> None:
        """Apply a zone report and write the state.

        Before the entity listens (adopted, not added yet) only the
        properties are set: its first write follows.
        """
        self._apply_properties(message)
        if self._listening:
            self.async_write_ha_state()

    def set_properties(self, message: Mapping) -> None:
        """Apply a zone report or broadcast without writing the state."""
        self._apply_properties(message)

    def restore(self, saved: SavedZone) -> None:
        """Show what was saved before the restart (not added yet)."""
        self._attr_is_on = saved.on

    def shown_zone(self) -> SavedZone:
        """What HA shows, as the store keeps it."""
        return SavedZone(on=bool(self._attr_is_on))

    def is_boot_default(self, properties: Mapping) -> bool:
        """True for what every zone reports after a hub boot: Power false.

        Sources/Zones.c:31-35 (InitializeZoneArray); a switch level is
        always 100 (Sources/Socket_Task.c:6529-6546).
        """
        return properties.get(self._hub.POWER) is False

    def _on_properties(self) -> dict[str, Any]:
        """Keyword arguments of compose_set_zone_properties for "on"."""
        return {"power": True}

    def reassert_message(self) -> dict[str, Any]:
        """SetZoneProperties Power true, as before the hub forgot it.

        No RampRate, as in every plain command: the hub then sets the
        zone's RampRate to 50 (Sources/Socket_Task.c:6370-6372), rewriting
        the flash sector that holds every zone's record if the stored rate
        differed (Sources/Zones.c:310-345). The hub does not report
        RampRate, so it cannot be sent back.
        """
        return self._hub.compose_set_zone_properties(
            self._zid, **self._on_properties()
        )

    def expect_power_on(self) -> asyncio.Future[bool]:
        """A future set to True when the hub next shows this zone on."""
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        future.add_done_callback(_retrieve)
        self._power_on.add(future)
        return future

    def forget_power_on(self, future: asyncio.Future[bool]) -> None:
        """Stop resolving future; set it to False if it is still pending."""
        self._power_on.discard(future)
        if not future.done():
            future.set_result(False)

    def resolve_power_on(self, message: Mapping) -> None:
        """Resolve the expect_power_on() futures if message shows it on."""
        hub = self._hub
        properties = message.get(hub.PROPERTY_LIST)
        if not isinstance(properties, Mapping) or properties.get(hub.POWER) is not True:
            return
        power_on, self._power_on = self._power_on, set()
        for future in power_on:
            if not future.done():
                future.set_result(True)

    def _not_connected(self) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="not_connected",
            translation_placeholders={"entity": self.entity_id or ""},
        )

    async def _async_command(self, message: dict, failed_key: str) -> None:
        """Send a command and wait for the hub's reply, but not forever.

        Fail at once with not_connected when the hub is not connected and
        authenticated, or when the connection drops while sending or waiting.
        """
        hub = self._hub
        if not hub.authenticated:
            # Before the (re)authentication the zone states are not refreshed,
            # and with a password the hub would swallow it.
            raise self._not_connected()
        result: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        async def handle(reply: Mapping) -> None:
            if result.done():
                return
            error = hub.StatusError(reply)
            if error:
                result.set_exception(
                    HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key=failed_key,
                        translation_placeholders={
                            "entity": self.entity_id or "",
                            "error": str(error.args[2] or "hub error"),
                        },
                    )
                )
            else:
                result.set_result(None)

        # In flight from before the send: the connection can drop while
        # handle_send() is still in drain(), which then returns normally.
        self._commands.add(result)
        cancel: Callable[[], None] | None = None
        try:
            try:
                # Nothing yields before the write: the zone is settled first.
                self._reconciler.command_sending(self._zid)
                cancel = await hub.handle_send(handle, message)
            except OSError as err:  # NotConnectedError, or what the socket stored
                raise self._not_connected() from err
            try:
                await asyncio.wait_for(result, COMMAND_TIMEOUT)
            except TimeoutError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_timeout",
                    translation_placeholders={"entity": self.entity_id or ""},
                ) from err
        finally:
            self._commands.discard(result)
            if cancel is not None:
                cancel()
            if result.done() and not result.cancelled():
                # Retrieved: _on_disconnected may have failed it unawaited.
                result.exception()

    async def _async_set(self, message: dict, failed_key: str, power: bool) -> None:
        """Send a command as the Reconciler plans it.

        An off as on-then-off, and an on that waits for the hub to show the
        zone on, while the zone's hub state is in doubt. The command ends
        the zone's hold or queued re-assert.
        """
        plan = self._reconciler.command(self._zid, off=not power)
        ok = False
        try:
            if plan is None:
                await self._async_command(message, failed_key)
            elif isinstance(plan, ConfirmOn):
                await self._async_confirmed_on(message, failed_key)
            else:
                await self._async_on_then_off(plan, message, failed_key)
            ok = True
        finally:
            # Also when cancelled.
            self._reconciler.command_done(self._zid, ok=ok)

    async def _async_confirmed_on(self, message: dict, failed_key: str) -> None:
        """Send an on, then wait up to REASSERT_CONFIRM for the hub to show it.

        For a zone the hub may believe off: an off sent before the hub's RF
        task has run the on would cancel it (see ConfirmOn). Meanwhile an
        off for the zone waits for the same Power true (Reconciler.command).
        Only the on's own failure fails the command.
        """
        confirmation = self.expect_power_on()
        self._reconciler.pending_on(self._zid, confirmation)
        try:
            await self._async_command(message, failed_key)
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(asyncio.shield(confirmation), REASSERT_CONFIRM)
        finally:
            self._reconciler.pending_on_done(self._zid, confirmation)
            self.forget_power_on(confirmation)

    async def _async_on_then_off(
        self, plan: OnThenOff, off_message: dict, failed_key: str
    ) -> None:
        """Turn the zone on, wait until the hub shows it on, then send off.

        For a zone the hub may believe off since a restart: it drops an off
        for a zone it believes off (Sources/RFM100_Tasks.c:2730-2735), and
        an on and an off queued together transmit neither, because a queued
        message carries no target (Sources/RFM100_Tasks.c:2083-2089). So
        the off is sent only once the hub has shown the zone on: a
        ZonePropertiesChanged with Power true, or a report with Power true
        (the hub already believed it on, so the off will transmit). A
        Power true already on its way (the in-flight re-assert's, or that of
        an HA command for the zone that waits for it) is reused instead of
        a second on, and the step 1 sent here is registered for the same
        reuse. Bounded by REASSERT_CONFIRM + COMMAND_TIMEOUT.
        """
        hub = self._hub
        if not hub.authenticated:
            raise self._not_connected()
        confirmation = plan.confirmation
        own = confirmation is None
        cancel: Callable[[], None] | None = None
        if confirmation is None:
            # Registered before the send: the broadcast often precedes the
            # reply.
            confirmation = self.expect_power_on()
            on = confirmation
            # Another off meanwhile waits for this Power true.
            self._reconciler.pending_on(self._zid, confirmation)

            async def handle(reply: Mapping) -> None:
                error = hub.StatusError(reply)
                if error and not on.done():
                    on.set_exception(
                        HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key=failed_key,
                            translation_placeholders={
                                "entity": self.entity_id or "",
                                "error": str(error.args[2] or "hub error"),
                            },
                        )
                    )

            try:
                self._reconciler.command_sending(self._zid)
                cancel = await hub.handle_send(handle, self.reassert_message())
            except OSError as err:  # NotConnectedError, or what the socket stored
                self._reconciler.pending_on_done(self._zid, confirmation)
                self.forget_power_on(confirmation)
                raise self._not_connected() from err
        try:
            try:
                confirmed = await asyncio.wait_for(
                    asyncio.shield(confirmation), REASSERT_CONFIRM
                )
            except TimeoutError:
                confirmed = False
            except OSError as err:  # failed by _on_disconnected
                raise self._not_connected() from err
        finally:
            if cancel is not None:
                cancel()
            if own:
                self._reconciler.pending_on_done(self._zid, confirmation)
                self.forget_power_on(confirmation)
        if not confirmed:
            _LOGGER.warning(
                "%s: the hub did not show the light on within %s s; "
                "sending the off anyway",
                self.entity_id,
                REASSERT_CONFIRM,
            )
        await self._async_command(off_message, failed_key)

    async def _async_switch(self, power: bool) -> None:
        """Send on/off command and await hub response."""
        await self._async_set(
            self._hub.compose_set_zone_properties(self._zid, power=power),
            "switch_failed",
            power,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light."""
        await self._async_switch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        await self._async_switch(False)


class _Dimmer(_Switch):
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature.TRANSITION
    _attr_translation_key = "dimmer"

    @staticmethod
    def _normalize(value: int, ceiling: int) -> float:
        """Normalize [0, ceiling] to [0.0, 1.0]."""
        return value / ceiling

    @staticmethod
    def _quantize(value: float, ceiling: int) -> int:
        """Quantize [0.0, 1.0] to [0, ceiling]."""
        return int(value * ceiling)

    # Brightness ceilings for Home Assistant and LC7001.
    HA: Final[int] = 255
    US: Final[int] = 100

    @staticmethod
    def _to_ha(value: int) -> int:
        return _Dimmer._quantize(_Dimmer._normalize(value, _Dimmer.US), _Dimmer.HA)

    @staticmethod
    def _from_ha(value: int) -> int:
        return _Dimmer._quantize(_Dimmer._normalize(value, _Dimmer.HA), _Dimmer.US)

    def __init__(
        self,
        hub: Hub,
        reconciler: Reconciler,
        zid: int,
        properties: Mapping,
        *,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(
            hub, reconciler, zid, properties, hub_device_id=hub_device_id
        )
        self._attr_brightness: int = self._to_ha(properties[hub.POWER_LEVEL])
        # The hub's own PowerLevel (1-100) of the last frame that showed the
        # zone on: what a re-assert sends. Never derived from brightness,
        # which loses a step in the round trip (50 -> 127 -> 49).
        self._hub_level: int | None = None
        self._remember_level(properties)

    def _remember_level(self, properties: Mapping) -> None:
        hub = self._hub
        level = properties.get(hub.POWER_LEVEL)
        if (
            properties.get(hub.POWER) is True
            and type(level) is int
            and 1 <= level <= self.US
        ):
            self._hub_level = level

    def restore(self, saved: SavedZone) -> None:
        """Show what was saved, and re-assert at the saved level."""
        super().restore(saved)
        if saved.level is not None:
            self._attr_brightness = self._to_ha(saved.level)
            self._hub_level = saved.level

    def shown_zone(self) -> SavedZone:
        """On, and the hub's level a re-assert would send."""
        level = self._hub_level
        if level is None and self.brightness:
            level = min(max(self._from_ha(self.brightness), 1), self.US)
        return SavedZone(on=bool(self._attr_is_on), level=level)

    def _apply_properties(self, message: Mapping) -> None:
        """Apply zone properties including brightness."""
        super()._apply_properties(message)
        hub = self._hub
        if hub.PROPERTY_LIST in message:
            properties = message[hub.PROPERTY_LIST]
            if hub.POWER_LEVEL in properties:
                self._attr_brightness = self._to_ha(properties[hub.POWER_LEVEL])
            self._remember_level(properties)

    def is_boot_default(self, properties: Mapping) -> bool:
        """Power false at PowerLevel 100 (Sources/Zones.c:31-35).

        Off at another level proves a command since the boot: a JSON or RF
        off keeps the level (Sources/Socket_Task.c:10236-10247). That
        command may have sent no RF: a level set for a zone the hub believes
        off is stored and broadcast without RF (Sources/RFM100_Tasks.c:
        2730-2749).
        """
        return (
            super().is_boot_default(properties)
            and properties.get(self._hub.POWER_LEVEL) == self.US
        )

    def _on_properties(self) -> dict[str, Any]:
        level = self._hub_level
        if level is None:
            level = self._from_ha(self.brightness or 0)
        return {"power": True, "power_level": min(max(level, 1), self.US)}

    async def _async_dimmer(self, power: bool, **kwargs: Any) -> None:
        """Send dimmer command and await hub response."""
        properties: dict[str, object] = {"power": power}
        if ATTR_BRIGHTNESS in kwargs:
            brightness = self._from_ha(kwargs[ATTR_BRIGHTNESS])
            properties["power_level"] = brightness
        else:
            brightness = self._from_ha(self.brightness) if power else 0
        if ATTR_TRANSITION in kwargs:
            change = abs(brightness - self._from_ha(self.brightness))
            properties["ramp_rate"] = min(
                max(int(change / kwargs[ATTR_TRANSITION]), 1), 100
            )
        await self._async_set(
            self._hub.compose_set_zone_properties(self._zid, **properties),
            "dimmer_failed",
            power,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the dimmer."""
        await self._async_dimmer(True, **kwargs)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the dimmer."""
        await self._async_dimmer(False, **kwargs)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LegrandRFLCConfigEntry,
    async_add_entities: Any,
) -> None:
    """Set up the Legrand RFLC integration light platform."""
    hub = entry.runtime_data.hub
    reconciler = entry.runtime_data.reconciler
    hub_device_id = entry.runtime_data.hub_device_id
    registry = er.async_get(hass)

    def disabled(zid: int) -> bool:
        """HA does not add a disabled entity: it must hold nothing."""
        entity_id = registry.async_get_entity_id("light", DOMAIN, f"{hub.host()}:{zid}")
        registry_entry = entity_id and registry.async_get(entity_id)
        return bool(registry_entry and registry_entry.disabled)

    async def zones(message: Mapping) -> None:
        if error := hub.StatusError(message):
            _LOGGER.warning(
                "%s: cannot list the zones: %s",
                hub.host(),
                error.args[2] or "hub error",
            )
            reconciler.zones_created()
            return
        zids: list[int] = [item[hub.ZID] for item in message[hub.ZONE_LIST]]
        reconciler.zones_listed(zids)
        if not zids:
            reconciler.zones_created()
            return
        remaining = len(zids)

        def handler(zid: int, last: bool) -> Callable[[Mapping], Awaitable[None]]:
            async def zone(message: Mapping) -> None:
                nonlocal remaining
                try:
                    await create(message)
                finally:
                    remaining -= 1
                    reconciler.zone_handled(zid)
                    # The hub answers in request order: after the reply to
                    # the last request, no other reply of the setup comes.
                    if remaining == 0 or last:
                        reconciler.zones_created()

            return zone

        for index, zid in enumerate(zids):
            await hub.handle_send(
                handler(zid, index == len(zids) - 1),
                hub.compose_report_zone_properties(zid),
            )

    async def create(message: Mapping) -> None:
        if error := hub.StatusError(message):
            # Error replies carry no ZID and no PropertyList.
            _LOGGER.warning(
                "%s: cannot read a zone's properties: %s",
                hub.host(),
                error.args[2] or "hub error",
            )
            return
        zid: int = message[hub.ZID]
        properties = message[hub.PROPERTY_LIST]
        device_type: str = properties[hub.DEVICE_TYPE]
        entity: _Switch
        if device_type == hub.DIMMER:
            entity = _Dimmer(
                hub, reconciler, zid, properties, hub_device_id=hub_device_id
            )
        elif device_type == hub.SWITCH:
            entity = _Switch(
                hub, reconciler, zid, properties, hub_device_id=hub_device_id
            )
        else:
            return
        if not disabled(zid):
            # Before it is added: it may be created as saved.
            reconciler.adopt(entity, zid, message)
        async_add_entities([entity], False)

    await hub.handle_send(zones, hub.compose_list_zones())
