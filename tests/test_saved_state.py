"""Unit tests of saved_state: what the store holds and how it is read back."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.legrand_rflc import reboot
from custom_components.legrand_rflc.saved_state import (
    InvalidSavedState,
    SavedZone,
    marker_from_dict,
    marker_to_dict,
    parse,
    snapshot,
    storage_key,
)

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
MONOTONIC = 5000.0


def _marker(**changes: Any) -> reboot.Marker:
    values: dict[str, Any] = {
        "mcuid": "00000000 00000000 00000000 00000001",
        "current_time": 1_764_500_000,
        "current_time_monotonic": MONOTONIC - 30.0,
        "effective_tz": -18000,
        "first_system_time": 1_764_400_000,
        "malloc_count": 123456,
        "free_count": 123400,
        "announced_restart": False,
    }
    values.update(changes)
    return reboot.Marker(**values)


def test_storage_key() -> None:
    assert storage_key("abc") == "legrand_rflc.abc"


def test_marker_round_trip_moves_the_monotonic_clock() -> None:
    """The reception time survives a new process through the wall clock."""
    marker = _marker()
    data = marker_to_dict(marker, NOW, MONOTONIC)
    assert data["current_time_received"] == (NOW - timedelta(seconds=30)).isoformat()
    json.dumps(data)

    # A new process: an hour later, its monotonic clock restarted near 0.
    later = NOW + timedelta(hours=1)
    loaded = marker_from_dict(data, later, 12.0)
    assert loaded is not None
    assert loaded.current_time_monotonic == pytest.approx(12.0 - 3630.0)
    assert loaded == reboot.Marker(
        **{
            **marker_to_dict_fields(marker),
            "current_time_monotonic": loaded.current_time_monotonic,
        }
    )


def marker_to_dict_fields(marker: reboot.Marker) -> dict[str, Any]:
    return {
        "mcuid": marker.mcuid,
        "current_time": marker.current_time,
        "current_time_monotonic": marker.current_time_monotonic,
        "effective_tz": marker.effective_tz,
        "first_system_time": marker.first_system_time,
        "malloc_count": marker.malloc_count,
        "free_count": marker.free_count,
        "announced_restart": marker.announced_restart,
    }


def test_restored_marker_decides_r2_after_a_power_cut() -> None:
    """The saved synced clock against a hub booted 90 s ago without internet."""
    data = marker_to_dict(_marker(), NOW, MONOTONIC)
    later = NOW + timedelta(minutes=45)
    baseline = marker_from_dict(data, later, 100.0)
    assert baseline is not None
    candidate = reboot.Marker(
        current_time=reboot.SEEDED_TIME + 90 - (-18000),
        current_time_monotonic=100.0,
        effective_tz=-18000,
    )
    assert reboot.decide(baseline, candidate) == (
        reboot.REBOOTED,
        reboot.TIER_SEEDED_CLOCK,
    )


@pytest.mark.parametrize(
    ("behind", "tier"),
    [(3000.0, reboot.TIER_SEEDED_CLOCK), (7200.0, None)],
    ids=["within-slack", "beyond-slack"],
)
def test_r2_tolerates_ha_clock_behind_up_to_the_slack(
    behind: float, tier: str | None
) -> None:
    """HA's clock behind the save time (no RTC): R2 up to SEEDED_SLACK."""
    data = marker_to_dict(_marker(), NOW, MONOTONIC)
    # The cut lasted 10 minutes, but HA's clock reads `behind` s earlier.
    ha_now = NOW + timedelta(minutes=10) - timedelta(seconds=behind)
    baseline = marker_from_dict(data, ha_now, 100.0)
    assert baseline is not None
    candidate = reboot.Marker(
        current_time=reboot.SEEDED_TIME + 120 + 18000,
        current_time_monotonic=100.0,
        effective_tz=-18000,
    )
    assert reboot.decide(baseline, candidate)[1] == tier


def test_empty_marker_reads_as_none() -> None:
    data = marker_to_dict(reboot.Marker(), NOW, MONOTONIC)
    assert data["current_time_received"] is None
    assert marker_from_dict(data, NOW, MONOTONIC) is None
    assert marker_from_dict(None, NOW, MONOTONIC) is None


def test_snapshot_and_parse() -> None:
    zones = {
        3: SavedZone(on=False),
        0: SavedZone(on=True, level=None),
        1: SavedZone(on=True, level=40),
    }
    data = snapshot(_marker(), zones, NOW, MONOTONIC)
    assert data["saved_at"] == NOW.isoformat()
    assert list(data["zones"]) == ["0", "1", "3"]
    assert data["zones"]["1"] == {"on": True, "level": 40}
    json.dumps(data)

    state = parse(json.loads(json.dumps(data)), NOW, MONOTONIC)
    assert state.zones == zones
    assert state.saved_at == NOW
    assert state.marker is not None
    assert state.marker.first_system_time == 1_764_400_000
    assert state.raw == data


def test_parse_without_hub() -> None:
    state = parse({"zones": {}, "hub": None}, NOW, MONOTONIC)
    assert state.marker is None
    assert state.zones == {}
    assert state.saved_at is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"zones": []},
        {"zones": {"x": {"on": True}}},
        {"zones": {"-1": {"on": True}}},
        {"zones": {"01": {"on": True}}},
        {"zones": {"0": {"on": 1}}},
        {"zones": {"0": {"on": True, "level": 0}}},
        {"zones": {"0": {"on": True, "level": True}}},
        {"zones": {}, "saved_at": 5},
        {"zones": {}, "saved_at": "yesterday"},
        {"zones": {}, "hub": []},
        {"zones": {}, "hub": {"mcuid": 5}},
        {"zones": {}, "hub": {"announced_restart": "no"}},
        {"zones": {}, "hub": {"current_time": 1.5}},
        {"zones": {}, "hub": {"malloc_count": -1}},
        {"zones": {}, "hub": {"free_count": 2**32}},
        {"zones": {}, "hub": {"current_time_received": 7}},
        # Times without an offset, impossible or out of range.
        {"zones": {}, "hub": {"current_time_received": "2026-11-30T15:00:00"}},
        {"zones": {}, "hub": {"current_time_received": "2026-02-30T10:00:00+00:00"}},
        {"zones": {}, "hub": {"current_time_received": "0001-01-01T00:00:00+00:00"}},
        {"zones": {}, "hub": {"current_time_received": "9999-01-01T00:00:00+00:00"}},
        {"zones": {}, "saved_at": "2026-02-30T10:00:00+00:00"},
        {"zones": {}, "saved_at": "2026-11-30T15:00:00"},
        # Values the hub cannot send.
        {"zones": {}, "hub": {"effective_tz": 10**14}},
        {"zones": {}, "hub": {"effective_tz": 2**31}},
        {"zones": {}, "hub": {"effective_tz": -(2**31) - 1}},
        {"zones": {}, "hub": {"current_time": -(10**12)}},
        {"zones": {}, "hub": {"current_time": 2**40}},
        {"zones": {}, "hub": {"current_time": -1}},
        {"zones": {"0": {"on": True, "reassert": 1}}},
    ],
)
def test_parse_rejects_the_wrong_shape(data: Any) -> None:
    with pytest.raises(InvalidSavedState):
        parse(data, NOW, MONOTONIC)


def test_reassert_round_trip() -> None:
    """Only zones saved on carry the mark; it is read back."""
    zones = {0: SavedZone(on=True), 1: SavedZone(on=True, level=40), 2: SavedZone(on=False)}
    data = snapshot(_marker(), zones, NOW, MONOTONIC, reassert={1, 2})
    assert data["zones"] == {
        "0": {"on": True, "level": None},
        "1": {"on": True, "level": 40, "reassert": True},
        "2": {"on": False, "level": None},
    }
    state = parse(json.loads(json.dumps(data)), NOW, MONOTONIC)
    assert state.reassert == {1}
    assert state.zones == zones
    # A mark on a zone saved off is ignored.
    state = parse({"zones": {"2": {"on": False, "reassert": True}}}, NOW, MONOTONIC)
    assert state.reassert == set()


@pytest.mark.parametrize(
    ("message", "ha_now"),
    [
        (
            {
                "Service": "ReportSystemProperties",
                "PropertyList": {
                    "CurrentTime": reboot.SEEDED_TIME + 60,
                    "EffectiveTimeZone": 90000,
                },
            },
            NOW,
        ),
        (
            {
                "Service": "ReportSystemProperties",
                "PropertyList": {
                    "CurrentTime": reboot.SEEDED_TIME + 60 + 18000,
                    "EffectiveTimeZone": -18000,
                },
            },
            datetime(1975, 1, 1, tzinfo=UTC),
        ),
    ],
    ids=["offset-beyond-a-day", "ha-clock-in-1975"],
)
def test_what_this_module_writes_is_read_back(
    message: dict[str, Any], ha_now: datetime
) -> None:
    """A hub offset set by a client, or HA's clock before 2000 at the save."""
    marker = reboot.Marker()
    assert reboot.update(marker, message, MONOTONIC)
    data = json.loads(json.dumps(snapshot(marker, {}, ha_now, MONOTONIC)))
    state = parse(data, NOW, MONOTONIC + 60)
    assert state.marker is not None
    assert state.marker.effective_tz == marker.effective_tz
    # Seeded clock: an estimate, without overflow.
    assert reboot.boot_estimate(state.marker, NOW, MONOTONIC + 60) is not None


def test_a_parsed_marker_gives_a_boot_estimate() -> None:
    """Whatever parse() accepts can be used: no overflow later."""
    data = {
        "zones": {},
        "hub": {
            "current_time": reboot.SEEDED_TIME + 60,
            "current_time_received": "2000-01-01T00:00:00+00:00",
            "effective_tz": 86400,
        },
    }
    state = parse(data, NOW, MONOTONIC)
    assert state.marker is not None
    assert reboot.boot_estimate(state.marker, NOW, MONOTONIC) is not None


def test_r2_after_the_dst_hour_tolerates_little() -> None:
    """Standard time, after the hub's first minute tick: uptime reads 1 h long.

    The seeded date is in DST (Sources/Event_Task.c:2440-2455), so the first
    checkForDST adds an hour to the clock and to EffectiveTimeZone. R2 then
    tolerates HA's clock behind by about a minute plus the time from the
    last save to the cut, not an hour.
    """
    data = marker_to_dict(_marker(), NOW, MONOTONIC)
    # Saved 10 minutes before the cut; the hub has run 120 s since it.
    gap = 600

    def decide(behind: float) -> str | None:
        ha_now = NOW + timedelta(seconds=gap + 120 - behind)
        baseline = marker_from_dict(data, ha_now, 100.0)
        assert baseline is not None
        candidate = reboot.Marker(
            # EffectiveTimeZone after the spring-forward: -18000 + 3600.
            current_time=reboot.SEEDED_TIME + 120 + 3600 - (-14400),
            current_time_monotonic=100.0,
            effective_tz=-14400,
        )
        return reboot.decide(baseline, candidate)[1]

    assert decide(0) == reboot.TIER_SEEDED_CLOCK
    assert decide(gap + 30) == reboot.TIER_SEEDED_CLOCK
    assert decide(gap + 120) is None
