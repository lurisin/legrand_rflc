"""Connection handling on the real hub.py and integration, end to end.

What the claim tests in test_reconnect_claims.py do not pin down: handler
failures, reply handlers dropped on disconnect, the authenticated flag,
the log messages of the hub loop, commands in flight when the connection
drops, and the Reconciler's refresh.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.legrand_rflc.const import REFRESH_RETRY
from custom_components.legrand_rflc.hub import Hub, hash_password

from .conftest import (
    EMULATED_HOST,
    HUB_LOOP_TIMEOUT,
    HUB_READ_TIMEOUT,
    SCALED_COMMAND_TIMEOUT,
    TIME_SCALE,
    EmulatedIntegration,
    pending_reply_handlers,
)
from .lc7001_emulator import AUTH_SETKEY, SETKEY_PADDING, LC7001Emulator

HUB_LOGGER = "custom_components.legrand_rflc.hub"
RECONCILE_LOGGER = "custom_components.legrand_rflc.reconcile"
SCALED_REFRESH_RETRY = REFRESH_RETRY * TIME_SCALE


def _now() -> float:
    return asyncio.get_running_loop().time()


def _messages(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == logger and record.levelno >= logging.WARNING
    ]


def _reply_handlers(hub: Hub) -> list[str]:
    return sorted(
        name
        for name in hub._handlers  # noqa: SLF001
        if name.startswith("ID:") and name != hub.EVENT_BROADCAST
    )


@contextlib.asynccontextmanager
async def _hub_loop(emulator: LC7001Emulator) -> Any:
    """A bare Hub on the emulator, authenticated, its loop cancelled at exit."""
    hub = Hub(
        EMULATED_HOST,
        port=emulator.port,
        read_timeout=HUB_READ_TIMEOUT,
        loop_timeout=HUB_LOOP_TIMEOUT,
    )
    authenticated = asyncio.Event()

    async def on_authenticated(*_args: object) -> None:
        authenticated.set()

    hub.on(hub.EVENT_AUTHENTICATED, on_authenticated)
    task = asyncio.create_task(hub.loop())
    try:
        await asyncio.wait_for(authenticated.wait(), 2.0)
        yield hub, task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ---- hub.py ----


async def test_failing_handler_does_not_end_the_loop(
    lc7001: LC7001Emulator, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler that raises is logged; reading and later handlers go on."""
    async with _hub_loop(lc7001) as (hub, task):
        pings: list[dict] = []

        async def fails(_message: dict) -> None:
            raise KeyError("ZID")

        async def records(message: dict) -> None:
            pings.append(message)

        hub.on(hub.EVENT_PING, fails).on(hub.EVENT_PING, records)
        await lc7001.wait_for(lambda: len(pings) >= 3, what="three pings")

        assert not task.done()
        assert hub.connected and hub.authenticated
        assert len(lc7001.connections) == 1
        assert "handler for Service:ping failed" in _messages(caplog, HUB_LOGGER)


async def test_setkey_padding_does_not_end_the_loop(
    socket_enabled: None, caplog: pytest.LogCaptureFixture
) -> None:
    """[SETKEY] mode: the padding after the MAC is not a JSON object.

    The firmware sends "[SETKEY]", the MAC JSON and a NUL-terminated
    padding of digits (Sources/Socket_Task.c:2794, Includes/typedefs.h:92),
    which decodes as an integer. It is logged and ignored: the Keys reply
    that follows authenticates the Hub, and reading goes on.
    """
    emulator = LC7001Emulator(auth=AUTH_SETKEY)
    await emulator.start()
    hub = Hub(
        EMULATED_HOST,
        port=emulator.port,
        key=hash_password(b"secret"),
        read_timeout=HUB_READ_TIMEOUT,
        loop_timeout=HUB_LOOP_TIMEOUT,
    )
    authenticated = asyncio.Event()
    pings: list[dict] = []

    async def on_authenticated(*_args: object) -> None:
        authenticated.set()

    async def on_ping(message: dict) -> None:
        pings.append(message)

    hub.on(hub.EVENT_AUTHENTICATED, on_authenticated).on(hub.EVENT_PING, on_ping)
    task = asyncio.create_task(hub.loop())
    try:
        await asyncio.wait_for(authenticated.wait(), 2.0)
        await emulator.wait_for(lambda: len(pings) >= 2, what="two pings")

        assert not task.done()
        assert hub.connected and hub.authenticated
        assert len(emulator.connections) == 1
        assert emulator.key == hash_password(b"secret")
        assert _messages(caplog, HUB_LOGGER) == [
            "ignoring a frame that is not a JSON object: "
            + SETKEY_PADDING[:-1].decode()
        ]
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await emulator.stop()


async def test_pending_replies_are_dropped_on_disconnect(
    lc7001: LC7001Emulator,
) -> None:
    """Before EVENT_DISCONNECTED: no reply handler left, none called."""
    lc7001.hold_replies(
        lambda _conn, request: request.get("Service") == "ReportZoneProperties"
    )
    async with _hub_loop(lc7001) as (hub, _task):

        async def on_broadcast(_message: dict) -> None:
            pass

        hub.on(hub.EVENT_BROADCAST, on_broadcast)  # not a reply handler
        replies: list[dict] = []

        async def on_reply(message: dict) -> None:
            replies.append(message)

        await hub.handle_send(on_reply, hub.compose_report_zone_properties(0))
        await hub.handle_send(on_reply, hub.compose_report_zone_properties(1))
        await lc7001.wait_request("ReportZoneProperties", zid=1)
        assert len(_reply_handlers(hub)) == 2

        at_disconnect: list[tuple[list[str], bool]] = []

        async def on_disconnected(*_args: object) -> None:
            at_disconnect.append((_reply_handlers(hub), hub.authenticated))

        hub.on(hub.EVENT_DISCONNECTED, on_disconnected)
        await lc7001.drop()
        await lc7001.wait_for(lambda: at_disconnect, what="EVENT_DISCONNECTED")

        assert at_disconnect[0] == ([], False)
        assert replies == []
        assert hub.EVENT_BROADCAST in hub._handlers  # noqa: SLF001


async def test_disconnect_resets_authentication_without_reauth(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """F3: the flag is cleared on disconnect; no reauth flow starts."""
    hub = emulated_setup.hub
    unauthenticated: list[object] = []
    at_disconnect: list[bool] = []

    async def on_unauthenticated(*args: object) -> None:
        unauthenticated.append(args)

    async def on_disconnected(*_args: object) -> None:
        at_disconnect.append(hub.authenticated)

    hub.on(hub.EVENT_UNAUTHENTICATED, on_unauthenticated)
    hub.on(hub.EVENT_DISCONNECTED, on_disconnected)
    await emulated_setup.emulator.drop()
    await emulated_setup.wait_hub_event("authenticated", 2)
    await hass.async_block_till_done()

    assert at_disconnect == [False]
    assert unauthenticated == []
    assert hass.config_entries.flow.async_progress() == []
    assert hub.authenticated


async def test_read_timeout_message(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F4: an authenticated hub that stops sending: a read timeout."""
    emulator = emulated_setup.emulator
    emulator.silent = True
    await emulated_setup.wait_hub_event("disconnected", 1, 3.0)
    emulator.silent = False
    await emulated_setup.wait_hub_event("authenticated", 2, 3.0)

    warnings = _messages(caplog, HUB_LOGGER)
    assert f"no frame from the hub for {HUB_READ_TIMEOUT} s (read timeout)" in (
        warnings
    )
    assert "timeout during authentication" not in warnings[:1]
    assert all(not message.startswith("OSError") for message in warnings)


async def test_authentication_timeout_message(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F4: no greeting after the TCP connect: an authentication timeout."""
    emulator = emulated_setup.emulator
    emulator.hold_greeting = True
    await emulator.drop()
    await emulated_setup.wait_hub_event("disconnected", 2, 3.0)
    emulator.release_greeting()
    await emulated_setup.wait_hub_event("authenticated", 2, 3.0)

    warnings = _messages(caplog, HUB_LOGGER)
    assert "timeout during authentication" in warnings
    assert not any("read timeout" in message for message in warnings)
    assert all(not message.startswith("OSError") for message in warnings)


async def test_connect_error_message(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F4: a refused connect names the host, the port and the errno text."""
    emulator = emulated_setup.emulator
    prefix = f"cannot connect to {EMULATED_HOST}:{emulator.port}: "
    async with emulator.offline():
        await emulated_setup.wait_until(
            lambda: any(
                message.startswith(prefix)
                for message in _messages(caplog, HUB_LOGGER)
            ),
            what="connect error logged",
        )
    await emulated_setup.wait_hub_event("authenticated", 2, 3.0)

    errors = [m for m in _messages(caplog, HUB_LOGGER) if m.startswith(prefix)]
    assert all("Errno" in message[len(prefix) :] for message in errors), errors


async def test_socket_timeout_message(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F4: a socket ETIMEDOUT is an OSError, not the hub's read timeout.

    TimeoutError(ETIMEDOUT) is what a recv fails with after the TCP
    retransmission or keepalive limits; asyncio stores it in the reader.
    """
    error = TimeoutError(errno.ETIMEDOUT, "Connection timed out")
    emulated_setup.hub._reader.set_exception(error)  # noqa: SLF001
    await emulated_setup.wait_hub_event("authenticated", 2, 3.0)

    warnings = _messages(caplog, HUB_LOGGER)
    assert f"OSError {error}" in warnings
    assert not any("read timeout" in message for message in warnings)
    assert "timeout during authentication" not in warnings


# ---- light.py ----


async def test_command_in_flight_fails_when_the_connection_drops(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The reply cannot arrive any more: fail at once, not after the timeout."""
    emulator = emulated_setup.emulator
    hub = emulated_setup.hub
    emulator.hold_replies(
        lambda _conn, request: request.get("Service") == "SetZoneProperties"
    )
    call = asyncio.create_task(
        hass.services.async_call(
            "light",
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: emulated_setup.entity_id(2)},
            blocking=True,
        )
    )
    await emulator.wait_request("SetZoneProperties", zid=2)
    start = _now()
    await emulator.drop()
    with pytest.raises(HomeAssistantError) as error:
        await call
    elapsed = _now() - start

    assert elapsed < SCALED_COMMAND_TIMEOUT / 2, f"failed after {elapsed:.3f} s"
    assert error.value.translation_key == "not_connected"
    assert error.value.translation_placeholders == {
        "entity": emulated_setup.entity_id(2)
    }
    assert _reply_handlers(hub) == []
    assert pending_reply_handlers(hub) == []


async def test_command_still_sending_fails_when_the_connection_drops(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A drop while handle_send() waits in drain() fails the command at once.

    A paused writer (send buffer above the high-water mark) waits in
    drain(). When the connection then closes cleanly, connection_lost(None)
    lets drain() return normally: after the loop has dropped the reply
    handler and emitted EVENT_DISCONNECTED.
    """
    emulator = emulated_setup.emulator
    hub = emulated_setup.hub
    emulator.hold_replies(
        lambda _conn, request: request.get("Service") == "SetZoneProperties"
    )
    in_drain = asyncio.Event()
    release = asyncio.Event()

    async def paused_drain() -> None:
        in_drain.set()
        await release.wait()

    with patch.object(hub._writer, "drain", paused_drain):  # noqa: SLF001
        call = asyncio.create_task(emulated_setup.entity(2).async_turn_off())
        await asyncio.wait_for(in_drain.wait(), 1.0)
        async with emulator.offline():
            await emulated_setup.wait_until(
                lambda: emulated_setup.state(2) == STATE_UNAVAILABLE,
                what="light unavailable",
            )
            start = _now()
            release.set()  # connection_lost(None) wakes the paused writer
            with pytest.raises(HomeAssistantError) as error:
                await call
            elapsed = _now() - start

    assert elapsed < SCALED_COMMAND_TIMEOUT / 2, f"failed after {elapsed:.3f} s"
    assert error.value.translation_key == "not_connected"
    assert _reply_handlers(hub) == []


async def test_command_on_a_socket_error_fails_not_connected(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """Any OSError the socket stored, not only a reset, is not_connected.

    After a failed recv asyncio stores the error in the reader, and
    StreamWriter.drain() raises it: EHOSTUNREACH is not a ConnectionError.
    """
    hub = emulated_setup.hub
    hub._reader.set_exception(  # noqa: SLF001
        OSError(errno.EHOSTUNREACH, "No route to host")
    )
    with pytest.raises(HomeAssistantError) as error:
        await emulated_setup.entity(2).async_turn_off()

    assert error.value.translation_key == "not_connected"
    await emulated_setup.wait_hub_event("authenticated", 2, 3.0)
    assert _reply_handlers(hub) == []


# ---- reconcile.py ----


async def _reconnect_dropping(
    emulated: EmulatedIntegration, zid: int, times: int | None
) -> Any:
    """Reconnect; on the new connection drop the first `times` reports of zid.

    times=None drops them all. Return the new connection.
    """
    emulator = emulated.emulator
    number = len(emulator.connections) + 1
    dropped = 0

    def predicate(conn: int, request: dict) -> bool:
        nonlocal dropped
        if (
            conn == number
            and request.get("Service") == "ReportZoneProperties"
            and request.get("ZID") == zid
            and (times is None or dropped < times)
        ):
            dropped += 1
            return True
        return False

    emulator.drop_replies(predicate)
    await emulator.drop()
    return await emulator.wait_authenticated(number)


async def test_refresh_asks_again_for_a_missing_report(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zone whose report did not arrive is asked again after REFRESH_RETRY."""
    emulator = emulated_setup.emulator
    conn = await _reconnect_dropping(emulated_setup, 1, times=1)
    first = await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, zid=1
    )
    second = await emulator.wait_request(
        "ReportZoneProperties", connection=conn.number, zid=1, count=2
    )

    assert second.time - first.time >= SCALED_REFRESH_RETRY * 0.9
    for zid in (0, 2):
        requests = emulator.requests(
            "ReportZoneProperties", connection=conn.number, zid=zid
        )
        assert len(requests) == 1
    await emulated_setup.wait_zones_loaded()
    await asyncio.sleep(SCALED_REFRESH_RETRY * 1.5)
    assert _messages(caplog, RECONCILE_LOGGER) == []


async def test_refresh_warns_for_zones_that_never_report(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After two REFRESH_RETRY without a report the zone is logged once."""
    emulator = emulated_setup.emulator
    conn = await _reconnect_dropping(emulated_setup, 1, times=None)
    expected = (
        f"{EMULATED_HOST}: no report from the hub for zones [1] "
        f"after {2 * REFRESH_RETRY} s"
    )
    await emulated_setup.wait_until(
        lambda: expected in _messages(caplog, RECONCILE_LOGGER),
        what="missing zone logged",
    )
    assert len(
        emulator.requests("ReportZoneProperties", connection=conn.number, zid=1)
    ) == 2
    assert _messages(caplog, RECONCILE_LOGGER) == [expected]


async def test_disconnect_cancels_the_refresh(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop during the refresh ends it; the next connection starts anew."""
    caplog.set_level(logging.DEBUG, logger=RECONCILE_LOGGER)
    emulator = emulated_setup.emulator
    conn = await _reconnect_dropping(emulated_setup, 1, times=None)
    await emulator.wait_request("ReportZoneProperties", connection=conn.number, zid=1)
    async with emulator.offline():
        await emulated_setup.wait_hub_event("disconnected", 2)
        # Long enough for the retry of a refresh that was not cancelled: it
        # would end with NotConnectedError ("refresh ended").
        await asyncio.sleep(SCALED_REFRESH_RETRY * 2.5)
        reconcile_log = [
            record.getMessage()
            for record in caplog.records
            if record.name == RECONCILE_LOGGER
        ]
        assert not any("refresh ended" in m for m in reconcile_log), reconcile_log
        assert _messages(caplog, RECONCILE_LOGGER) == []
    again = await emulator.wait_authenticated(conn.number + 1)
    await emulator.wait_request(
        "ReportZoneProperties", connection=again.number, count=3
    )

    assert len(
        emulator.requests("ReportZoneProperties", connection=conn.number, zid=1)
    ) == 1


async def test_quick_reconnection_runs_one_refresh(
    hass: HomeAssistant,
    emulated_setup: EmulatedIntegration,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop during the refresh and a reconnection at once: one refresh.

    A refresh of the dropped connection that ran on would ask the new
    connection again for its missing zones and end its refresh early.
    """
    emulated = emulated_setup
    emulator = emulated.emulator
    emulator.drop_replies(
        lambda _conn, request: request.get("Service") == "ReportZoneProperties"
        and request.get("ZID") == 1
    )
    first = len(emulator.connections) + 1
    authentications = emulated.event_count("authenticated")
    await emulator.drop()
    await emulator.wait_authenticated(first)
    await emulated.wait_hub_event("authenticated", authentications + 1)
    await emulator.wait_request("ReportZoneProperties", connection=first, zid=1)
    await emulator.drop()
    again = await emulator.wait_authenticated(first + 1)
    await emulated.wait_hub_event("authenticated", authentications + 2)
    await asyncio.sleep(SCALED_REFRESH_RETRY * 3)

    assert len(
        emulator.requests("ReportZoneProperties", connection=again.number, zid=1)
    ) == 2
    warnings = [
        m for m in _messages(caplog, RECONCILE_LOGGER) if "no report from the hub" in m
    ]
    assert len(warnings) == 1, warnings


async def test_refresh_ends_quietly_on_a_socket_error(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """A send that fails with any OSError ends the refresh, not with it.

    The failure is not logged anywhere (a background task's exception
    is only reported when the task is collected), so look at the task.
    """
    entry = emulated_setup.entry
    hub = emulated_setup.hub
    tasks: list[asyncio.Task] = []
    create = entry.async_create_background_task

    def recording_create(*args: Any, **kwargs: Any) -> asyncio.Task:
        task = create(*args, **kwargs)
        if task.get_name().startswith("legrand_rflc refresh "):
            tasks.append(task)
        return task

    send = hub.send
    armed = True

    async def failing_send(message: dict) -> None:
        nonlocal armed
        if armed and message.get("Service") == "ReportZoneProperties":
            armed = False
            hub._reader.set_exception(  # noqa: SLF001
                TimeoutError(errno.ETIMEDOUT, "Connection timed out")
            )
        await send(message)

    with (
        patch.object(entry, "async_create_background_task", recording_create),
        patch.object(hub, "send", failing_send),
    ):
        await emulated_setup.emulator.drop()
        # The refresh of the second connection fails; the third refreshes.
        await emulated_setup.wait_hub_event("authenticated", 3, 3.0)
        await emulated_setup.wait_zones_loaded()
        done, _pending = await asyncio.wait(tasks, timeout=2.0)

    assert not armed
    assert len(tasks) == 2
    assert done == set(tasks)
    for task in tasks:
        assert task.cancelled() or task.exception() is None, task


async def test_unload_schedules_no_refresh(
    hass: HomeAssistant, emulated_setup: EmulatedIntegration
) -> None:
    """The disconnect that hub.cancel() causes at unload starts no work."""
    entry = emulated_setup.entry
    hub = emulated_setup.hub
    created = entry.async_create_background_task
    with patch.object(
        entry, "async_create_background_task", wraps=created
    ) as create:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    create.assert_not_called()
    assert not hub.connected
    assert emulated_setup.state(0) == STATE_UNAVAILABLE
    assert hub.EVENT_REPORT_ZONE_PROPERTIES not in hub._handlers  # noqa: SLF001
