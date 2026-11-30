"""Tests that key material from the vendored hub library never reaches logs."""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.legrand_rflc.hub import (
    REDACTED,
    Authenticator,
    Hub,
    NotConnectedError,
    _redact_frame,
    hash_password,
)

HUB_LOGGER = "custom_components.legrand_rflc.hub"
KEY = hash_password(b"secret")


def _authenticator() -> Authenticator:
    authenticator = Authenticator(key=KEY)
    authenticator._writer = MagicMock(drain=AsyncMock())
    return authenticator


async def test_send_keys_redacted_from_log(caplog: pytest.LogCaptureFixture) -> None:
    """The Keys property is sent to the hub but masked in the debug log."""
    caplog.set_level(logging.DEBUG, logger=HUB_LOGGER)
    authenticator = _authenticator()
    message = authenticator.compose_keys(hash_password(b""), KEY)
    keys = message[Authenticator.PROPERTY_LIST][Authenticator.KEYS]

    await authenticator.send(message)

    assert keys.encode() in authenticator._writer.write.call_args[0][0]
    assert keys not in caplog.text
    assert REDACTED in caplog.text


async def test_send_without_writer_redacts_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The line logged when no connection exists also masks Keys."""
    caplog.set_level(logging.DEBUG, logger=HUB_LOGGER)
    authenticator = Authenticator(key=KEY)
    message = authenticator.compose_keys(hash_password(b""), KEY)
    keys = message[Authenticator.PROPERTY_LIST][Authenticator.KEYS]

    with pytest.raises(NotConnectedError):
        await authenticator.send(message)

    assert keys not in caplog.text
    assert REDACTED in caplog.text


async def test_challenge_response_redacted_from_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The response to the hub's challenge is not logged."""
    caplog.set_level(logging.DEBUG, logger=HUB_LOGGER)
    authenticator = _authenticator()
    challenge = bytes(range(16))

    await authenticator._send_challenge_response(KEY, challenge)

    response = Authenticator._encrypt(KEY, challenge).hex()
    authenticator._writer.write.assert_called_once_with(response.encode())
    assert response not in caplog.text


def test_redact_received_frame() -> None:
    """A Keys value in a received frame is masked for logging."""
    frame = b'{"Service":"SystemPropertiesChanged","PropertyList":{"Keys": "abc123"}}'
    assert _redact_frame(frame) == (
        '{"Service":"SystemPropertiesChanged","PropertyList":{"Keys": "'
        + REDACTED
        + '"}}'
    )


# ---- TriggerRampAllCommand ----


@pytest.mark.parametrize("power_level", [0, 100])
def test_compose_trigger_ramp_all(power_level: int) -> None:
    """The message carries the service name and the PowerLevel field only."""
    assert Hub().compose_trigger_ramp_all(power_level) == {
        "Service": "TriggerRampAllCommand",
        "PowerLevel": power_level,
    }


async def test_trigger_ramp_all_on_the_wire() -> None:
    """handle_send adds the ID, frames the JSON and routes the reply."""
    hub = Hub()
    hub._writer = MagicMock(drain=AsyncMock())
    replies: list = []

    async def handle(message) -> None:
        replies.append(message)

    await hub.handle_send(handle, hub.compose_trigger_ramp_all(0))

    frame = hub._writer.write.call_args[0][0]
    assert frame.endswith(b"\x00")
    assert json.loads(frame[:-1]) == {
        "Service": "TriggerRampAllCommand",
        "PowerLevel": 0,
        "ID": 1,
    }

    reply = {"ID": 1, "Service": "TriggerRampAllCommand", "Status": "Success"}
    await hub.receive(reply)
    assert replies == [reply]
    assert not hub.StatusError(reply)


# ---- Handler failures (_EventEmitter._emit) ----


async def test_emit_isolates_failing_handlers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising handler is logged and the next handlers still run."""
    hub = Hub()
    calls: list[object] = []

    async def fails(_value: object) -> None:
        raise KeyError("ZID")

    async def fails_io(_value: object) -> None:
        raise ConnectionResetError(104, "Connection reset by peer")

    async def records(value: object) -> None:
        calls.append(value)

    hub.on("event", fails).on("event", fails_io).on("event", records)

    await hub._emit("event", 1)

    assert calls == [1]
    errors = [r for r in caplog.records if r.name == HUB_LOGGER]
    assert [(r.levelno, r.getMessage()) for r in errors] == [
        (logging.ERROR, "handler for event failed"),
        (
            logging.WARNING,
            "handler for event failed: ConnectionResetError: "
            "[Errno 104] Connection reset by peer",
        ),
    ]
    assert errors[0].exc_info is not None  # with the traceback
    assert errors[1].exc_info is None  # one line


async def test_emit_lets_result_propagate() -> None:
    """_Result (a CancelledError) still ends the authentication session."""
    hub = Hub()
    calls: list[object] = []

    async def result(_value: object) -> None:
        raise Authenticator._Result()

    async def records(value: object) -> None:
        calls.append(value)

    hub.on("ID:1", result).on("ID:1", records)

    with pytest.raises(Authenticator._Result):
        await hub._emit("ID:1", {})
    assert calls == []


# ---- handle_send() and its cancel() ----


def _reply_handlers(hub: Hub) -> list[str]:
    return sorted(
        name for name in hub._handlers if name.startswith("ID:") and name != "ID:0"
    )


async def test_handle_send_not_connected_registers_nothing() -> None:
    """Without a connection handle_send raises before registering."""
    hub = Hub()
    handler = AsyncMock()

    with pytest.raises(NotConnectedError):
        await hub.handle_send(handler, hub.compose_list_zones())

    assert _reply_handlers(hub) == []
    assert hub._id == 0


async def test_handle_send_cancel_removes_the_handler() -> None:
    """cancel() unregisters the handler; a later reply reaches nobody."""
    hub = Hub()
    hub._writer = MagicMock(drain=AsyncMock())
    handler = AsyncMock()

    cancel = await hub.handle_send(handler, hub.compose_list_zones())
    assert _reply_handlers(hub) == ["ID:1"]

    cancel()
    cancel()  # idempotent
    assert _reply_handlers(hub) == []

    await hub.receive({"ID": 1, "Service": "ListZones", "Status": "Success"})
    handler.assert_not_awaited()


async def test_handle_send_cancel_after_the_reply_is_harmless() -> None:
    """cancel() after the reply does nothing, also to the next handler."""
    hub = Hub()
    hub._writer = MagicMock(drain=AsyncMock())
    first, second = AsyncMock(), AsyncMock()

    cancel = await hub.handle_send(first, hub.compose_list_zones())
    reply = {"ID": 1, "Service": "ListZones", "Status": "Success"}
    await hub.receive(reply)
    first.assert_awaited_once_with(reply)

    await hub.handle_send(second, hub.compose_list_zones())
    cancel()
    assert _reply_handlers(hub) == ["ID:2"]


async def test_handle_send_removes_the_handler_when_send_fails() -> None:
    """A failed write leaves no handler behind and raises the error."""
    hub = Hub()
    hub._writer = MagicMock(drain=AsyncMock(side_effect=ConnectionResetError()))

    with pytest.raises(ConnectionResetError):
        await hub.handle_send(AsyncMock(), hub.compose_list_zones())

    assert _reply_handlers(hub) == []


async def test_drop_replies_keeps_other_handlers() -> None:
    """Only ID:<n> (n >= 1) handlers are dropped, without being called."""
    hub = Hub()
    hub._writer = MagicMock(drain=AsyncMock())
    replies, broadcast, ping = AsyncMock(), AsyncMock(), AsyncMock()
    hub.on(hub.EVENT_BROADCAST, broadcast).on(hub.EVENT_PING, ping)
    await hub.handle_send(replies, hub.compose_list_zones())
    await hub.handle_send(replies, hub.compose_report_zone_properties(1))

    hub._drop_replies()

    assert sorted(hub._handlers) == [hub.EVENT_BROADCAST, hub.EVENT_PING]
    replies.assert_not_awaited()


# ---- Frames that are not JSON objects ----


@pytest.mark.parametrize(
    "frame",
    [
        # The [SETKEY] padding (Sources/Socket_Task.c:2794, Includes/typedefs.h:92).
        b"123456789012345678901234",
        b"null",
        b'"ID"',
        b"[1, 2]",
        b"1.5",
    ],
)
async def test_frame_that_is_not_an_object_is_ignored(
    caplog: pytest.LogCaptureFixture, frame: bytes
) -> None:
    """Valid JSON that is not an object is logged and reaches no handler."""
    hub = Hub()
    handler = AsyncMock()
    hub.on(hub.EVENT_BROADCAST, handler).on("ID:1", handler)

    await hub.unwrap(frame)

    handler.assert_not_awaited()
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == HUB_LOGGER and r.levelno == logging.WARNING
    ]
    assert warnings == [f"ignoring a frame that is not a JSON object: {frame.decode()}"]
