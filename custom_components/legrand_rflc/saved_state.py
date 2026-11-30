"""What the Reconciler keeps across a Home Assistant restart or entry reload.

One Home Assistant Store per config entry, key ``legrand_rflc.<entry_id>``:

* ``zones``: what HA shows of each zone, by zone ID (as a string): ``on``
  and, for a dimmer, ``level``, the hub's own PowerLevel (1-100) that a
  re-assert sends. Held zones are saved as HA shows them, on. A zone
  whose light is unavailable keeps the state HA showed before.
  ``reassert``: true for a zone saved on that the hub forgot at a restart
  found against the saved state, and that was never re-asserted because
  its light was not created then (see reconcile.py). Absent otherwise.
* ``hub``: the reboot.Marker of the last trusted session (the baseline),
  never that of a session still being reconciled. Its monotonic reception
  time is saved as a UTC time (``current_time_received``) and turned back
  into this process's monotonic clock when loaded.
* ``saved_at``: when the data was written, UTC, ISO 8601.

Pure data and validation, plus a thin wrapper around the Store. The
Reconciler decides what is saved and when.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import reboot

_LOGGER: Final = logging.getLogger(__name__)

STORAGE_VERSION: Final = 1
STORAGE_MINOR_VERSION: Final = 1

# Dimmer levels as the hub reports them (Sources/Socket_Task.c ~6529-6546).
_MIN_LEVEL: Final = 1
_MAX_LEVEL: Final = 100

# What this module can have written: EffectiveTimeZone is any int32 a
# client set (Sources/Socket_Task.c:9812-9830, Includes/typedefs.h:217,
# 220), CurrentTime is unsigned 32-bit arithmetic, and a time HA's clock
# gave (one without an RTC can start in 1970). Within these bounds every
# later computation (reboot.boot_estimate) stays in range.
_INT32: Final = 2**31
_MIN_YEAR: Final = 1970
_MAX_YEAR: Final = 2200

_INT_FIELDS: Final = (
    "current_time",
    "effective_tz",
    "first_system_time",
    "malloc_count",
    "free_count",
)


def storage_key(entry_id: str) -> str:
    """The Store key of a config entry."""
    return f"legrand_rflc.{entry_id}"


def _utcnow() -> datetime:
    return dt_util.utcnow()


def _monotonic() -> float:
    return time.monotonic()


@dataclass(frozen=True, slots=True)
class SavedZone:
    """What HA showed of a zone: on, and the hub's level for a dimmer."""

    on: bool
    level: int | None = None


@dataclass(slots=True)
class SavedState:
    """A loaded store: the baseline, the zones and when they were saved."""

    marker: reboot.Marker | None
    zones: dict[int, SavedZone]
    saved_at: datetime | None
    # Zones saved on with "reassert" (see the module docstring).
    reassert: set[int]
    # The data as it was read, for the diagnostics.
    raw: dict[str, Any]


class InvalidSavedState(ValueError):
    """The stored data does not have the expected shape."""


# ---- marker ----


def marker_to_dict(
    marker: reboot.Marker, now_utc: datetime, now_monotonic: float
) -> dict[str, Any]:
    """A JSON-serializable copy of marker.

    current_time_monotonic is only meaningful in this process: it is saved
    as the UTC time at which current_time was received.
    """
    received: str | None = None
    if marker.current_time_monotonic is not None:
        received = (
            now_utc - timedelta(seconds=now_monotonic - marker.current_time_monotonic)
        ).isoformat()
    return {
        "mcuid": marker.mcuid,
        "current_time": marker.current_time,
        "current_time_received": received,
        "effective_tz": marker.effective_tz,
        "first_system_time": marker.first_system_time,
        "malloc_count": marker.malloc_count,
        "free_count": marker.free_count,
        "announced_restart": marker.announced_restart,
    }


def _time(value: Any, what: str) -> datetime:
    """A time saved by this module: ISO 8601, with an offset."""
    if not isinstance(value, str):
        raise InvalidSavedState(f"{what} is not a time")
    try:
        parsed = dt_util.parse_datetime(value)
    except (ValueError, OverflowError) as err:
        # parse_datetime's fallback raises for an impossible date.
        raise InvalidSavedState(f"{what} is not a time") from err
    if (
        parsed is None
        or parsed.tzinfo is None
        or not _MIN_YEAR <= parsed.year < _MAX_YEAR
    ):
        raise InvalidSavedState(f"{what} is not a time")
    return parsed


def _int_or_none(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if type(value) is not int:
        raise InvalidSavedState(f"hub.{key} is not an integer")
    return value


def marker_from_dict(
    data: Any, now_utc: datetime, now_monotonic: float
) -> reboot.Marker | None:
    """The reboot.Marker saved by marker_to_dict, or None if it is empty.

    The reception time of current_time comes back on this process's
    monotonic clock, through HA's wall clock: if that clock moved
    differently from real time since the save (no RTC and no time sync
    after a power cut), the seeded-clock tier (R2) sees the difference. A
    clock ahead only lengthens the time since; one behind is tolerated up
    to reboot.SEEDED_SLACK before the hub's first DST check, and, in
    standard time, only up to CLOCK_TOLERANCE plus the time from the
    reading to the hub's boot after it (the check moves the seeded clock
    an hour forward).
    """
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise InvalidSavedState("hub is not an object")
    mcuid = data.get("mcuid")
    if mcuid is not None and not isinstance(mcuid, str):
        raise InvalidSavedState("hub.mcuid is not a string")
    announced = data.get("announced_restart", False)
    if not isinstance(announced, bool):
        raise InvalidSavedState("hub.announced_restart is not a boolean")
    values = {key: _int_or_none(data, key) for key in _INT_FIELDS}
    for key in ("first_system_time", "malloc_count", "free_count"):
        value = values[key]
        if value is not None and not 0 <= value < reboot.COUNTER_LIMIT:
            raise InvalidSavedState(f"hub.{key} is out of range")
    if (ct := values["current_time"]) is not None and not (
        0 <= ct < reboot.COUNTER_LIMIT
    ):
        raise InvalidSavedState("hub.current_time is out of range")
    if (tz := values["effective_tz"]) is not None and not -_INT32 <= tz < _INT32:
        raise InvalidSavedState("hub.effective_tz is out of range")
    monotonic: float | None = None
    if (received := data.get("current_time_received")) is not None:
        parsed = _time(received, "hub.current_time_received")
        monotonic = now_monotonic - (now_utc - parsed).total_seconds()
    marker = reboot.Marker(
        mcuid=mcuid or None,
        current_time=values["current_time"],
        current_time_monotonic=monotonic if values["current_time"] is not None else None,
        effective_tz=values["effective_tz"],
        first_system_time=values["first_system_time"],
        malloc_count=values["malloc_count"],
        free_count=values["free_count"],
        announced_restart=announced,
    )
    if marker == reboot.Marker():
        # Nothing was seen of the hub's boot: nothing to compare with.
        return None
    return marker


# ---- zones ----


def zones_to_dict(
    zones: Mapping[int, SavedZone], reassert: Collection[int] = ()
) -> dict[str, Any]:
    """JSON-serializable zones, keyed by zone ID as a string.

    reassert: the zones to save with "reassert" (only those saved on).
    """
    data: dict[str, Any] = {}
    for zid, zone in sorted(zones.items()):
        data[str(zid)] = {"on": zone.on, "level": zone.level}
        if zone.on and zid in reassert:
            data[str(zid)]["reassert"] = True
    return data


def zones_from_dict(data: Any) -> tuple[dict[int, SavedZone], set[int]]:
    """The zones saved by zones_to_dict, and those to re-assert."""
    if not isinstance(data, Mapping):
        raise InvalidSavedState("zones is not an object")
    zones: dict[int, SavedZone] = {}
    reassert: set[int] = set()
    for key, value in data.items():
        try:
            zid = int(key)
        except (TypeError, ValueError) as err:
            raise InvalidSavedState(f"zone key {key!r} is not a zone ID") from err
        if zid < 0 or str(zid) != key:
            raise InvalidSavedState(f"zone key {key!r} is not a zone ID")
        if not isinstance(value, Mapping) or not isinstance(value.get("on"), bool):
            raise InvalidSavedState(f"zone {key} has no on/off")
        level = value.get("level")
        if level is not None and (
            type(level) is not int or not _MIN_LEVEL <= level <= _MAX_LEVEL
        ):
            raise InvalidSavedState(f"zone {key} has an invalid level")
        flag = value.get("reassert", False)
        if not isinstance(flag, bool):
            raise InvalidSavedState(f"zone {key} has an invalid reassert")
        zones[zid] = SavedZone(on=value["on"], level=level)
        if flag and value["on"]:
            reassert.add(zid)
    return zones, reassert


# ---- the whole store ----


def snapshot(
    marker: reboot.Marker | None,
    zones: Mapping[int, SavedZone],
    now_utc: datetime | None = None,
    now_monotonic: float | None = None,
    *,
    reassert: Collection[int] = (),
) -> dict[str, Any]:
    """The data written to the Store."""
    now_utc = _utcnow() if now_utc is None else now_utc
    now_monotonic = _monotonic() if now_monotonic is None else now_monotonic
    return {
        "saved_at": now_utc.isoformat(),
        "hub": (
            None
            if marker is None
            else marker_to_dict(marker, now_utc, now_monotonic)
        ),
        "zones": zones_to_dict(zones, reassert),
    }


def parse(
    data: Any,
    now_utc: datetime | None = None,
    now_monotonic: float | None = None,
) -> SavedState:
    """Read what snapshot() wrote; raise InvalidSavedState otherwise."""
    now_utc = _utcnow() if now_utc is None else now_utc
    now_monotonic = _monotonic() if now_monotonic is None else now_monotonic
    if not isinstance(data, Mapping):
        raise InvalidSavedState("the data is not an object")
    saved_at: datetime | None = None
    if (raw_saved_at := data.get("saved_at")) is not None:
        saved_at = _time(raw_saved_at, "saved_at")
    zones, reassert = zones_from_dict(data.get("zones", {}))
    return SavedState(
        marker=marker_from_dict(data.get("hub"), now_utc, now_monotonic),
        zones=zones,
        saved_at=saved_at,
        reassert=reassert,
        raw=dict(data),
    )


class StateStore:
    """The Store of one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            storage_key(entry_id),
            minor_version=STORAGE_MINOR_VERSION,
        )
        self._hass = hass
        # The last data handed to the Store (written, or about to be).
        self.last_saved: dict[str, Any] | None = None
        self._closed = False
        # Loop time of the first change not written yet.
        self._pending_since: float | None = None

    async def async_load(self, host: str) -> SavedState | None:
        """The saved state, or None if there is none or it cannot be used.

        Unusable data is logged at WARNING; the integration then behaves as
        without a store. A file that is not valid JSON is moved aside by
        Home Assistant itself (with its own error and repair issue) and
        reads as no store.
        """
        try:
            data = await self._store.async_load()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "%s: cannot read the light states saved before the restart "
                "(%s); the hub's report is used as it is",
                host,
                err,
            )
            return None
        if data is None:
            return None
        try:
            return parse(data)
        except (InvalidSavedState, ValueError, TypeError, OverflowError) as err:
            _LOGGER.warning(
                "%s: the light states saved before the restart are not "
                "usable (%s); the hub's report is used as it is",
                host,
                err,
            )
            return None

    def schedule(
        self,
        data_func: Callable[[], dict[str, Any]],
        delay: float,
        max_delay: float,
    ) -> None:
        """Write data_func() after delay seconds.

        Later calls push the write back, but not beyond max_delay after the
        first change not written: a burst of changes is saved as it goes.
        """
        if self._closed:
            return
        now = self._hass.loop.time()
        if self._pending_since is None:
            self._pending_since = now
        elif now - self._pending_since >= max_delay:
            delay = 0

        def data() -> dict[str, Any]:
            self._pending_since = None
            self.last_saved = data_func()
            return self.last_saved

        self._store.async_delay_save(data, delay)

    async def async_close(self, data: dict[str, Any]) -> None:
        """Write data now, cancelling a pending delayed write; save no more.

        At an entry unload, so that a delayed write of this Store cannot
        land after the Store of the reloaded entry has read the file.
        """
        self._closed = True
        self.last_saved = data
        await self._store.async_save(data)

    @staticmethod
    async def async_remove(hass: HomeAssistant, entry_id: str) -> None:
        """Delete the Store of a removed config entry."""
        await Store(
            hass,
            STORAGE_VERSION,
            storage_key(entry_id),
            minor_version=STORAGE_MINOR_VERSION,
        ).async_remove()
