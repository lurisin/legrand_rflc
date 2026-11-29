"""A fake Legrand LC7001 hub for the tests.

``LC7001Emulator`` is an asyncio TCP server on 127.0.0.1 (ephemeral port) that
talks to the real vendored ``hub.py`` over a real socket. Where it matters the
behaviour follows the LC7001 4.7.x firmware source (GPLv2). The comments cite
``Sources/<file>:<line>`` and ``Includes/<file>:<line>``, relative to the
tree's ``Embedded/`` directory; ``~line`` marks an approximate line, and
"assumption" what was not confirmed there.

The emulator keeps two views of every zone:

* the hub's belief (``power``/``power_level``), which is what JSON replies and
  broadcasts report and which a reboot resets;
* the physical lamp (``lamp_on``/``lamp_level``), which changes only when the
  hub transmits an RF command or someone uses the wall switch.

Every RF decision is recorded in ``rf_log`` so a test can tell whether a lamp
would really have changed, including commands the firmware drops because the
hub believes the zone is already in the requested state.

What a reboot check reads is modelled per boot: the clock seeded to
DEFAULT_SYSTEM_TIME and set by a time sync only with ``internet``,
firstSystemTime, the memory counters, the shared Seqno and the debug frames
that announce a restart. ``advance()`` moves the hub's clocks without
sleeping. By default the RF task's broadcast precedes a command's reply
(``broadcast_before_reply``).

Nothing here depends on Home Assistant.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HOST: Final = "127.0.0.1"
MAC: Final = "001122334455"

SWITCH: Final = "Switch"
DIMMER: Final = "Dimmer"

# Sources/Zones.c:31-35 InitializeZoneArray(): at boot every zone is off at level 100.
BOOT_POWER: Final = False
BOOT_POWER_LEVEL: Final = 100
# Sources/Socket_Task.c:6371-6372: HandleSetZoneProperties() resets RampRate to 50.
DEFAULT_RAMP_RATE: Final = 50
MAX_POWER_LEVEL: Final = 100

# Includes/defines.h:159-161: every boot seeds the MQX clock to this value
# (Sources/Event_Task.c:2591-2593, Event_Timer_Task()).
DEFAULT_SYSTEM_TIME: Final = 1429810320
# Includes/typedefs.h:82 JSA_VALID_TIME_MIN: the firmware's own threshold for
# a clock that was set; a seeded clock stays below it.
VALID_TIME_MIN: Final = 1575158400

# Includes/typedefs.h:44-60: the task numbers a watchdog frame can name.
# Only the two cloud tasks feed the watchdog (Sources/Eliot_MQTT_Task.c:1473,
# Sources/Eliot_REST_Task.c:2730).
TASK_ELIOT_MQTT: Final = 15
TASK_ELIOT_REST: Final = 16

# Restart announcements for reboot(announce=...).
ANNOUNCE_WATCHDOG: Final = "watchdog"
ANNOUNCE_SYSTEM_RESTART: Final = "system_restart"
ANNOUNCE_FIRMWARE_INSTALL: Final = "firmware_install"
ANNOUNCE_FORCED_RESTART: Final = "forced_restart"

# Sources/Event_Task.c:387-480: error counters that BroadcastDiagnostics carries
# only when nonzero, in this order (both blocks are compiled in,
# Sources/Event_Task.c:50-51). RAM globals: 0 again at boot.
DIAGNOSTIC_COUNTERS: Final = (
    "other_send_err:",
    "other_recv_err:",
    "last_send_err:",
    "last_recv_err:",
    "rs232MsgAllocErr:",
    "rfm100MsgAllocErr:",
    "socketMonMsgAllocErr:",
    "updateTaskMsgAllocErr:",
    "json_err:",
    "qmotion_try_find:",
    "qmotion_found:",
    "qmotion_try_add:",
    "qmotion_add_success:",
    "qmotion_add_shades:",
    "qmotion_send_error:",
    "qmotion_recv_error:",
    "qmotion_missed_packet:",
    "no_json_msg_slot:",
)

# Includes/globals.h:352: msgSequenceNum is an unsigned short.
SEQNO_MASK: Final = 0xFFFF
# Sources/jansson/memory.c:23-24: malloc_count/free_count are 32-bit
# unsigned longs on this MCU.
COUNTER_MASK: Final = 0xFFFFFFFF

# Includes/typedefs.h ~85-92. The firmware sends these with sizeof(), so the
# NUL terminator goes on the wire too (Sources/Socket_Task.c ~2787, ~3028, ~3034).
GREETING: Final = b"Hello V1 \x00"
AUTH_OK: Final = b"[OK]\n\r\n\x00"
AUTH_INVALID: Final = b"[INVALID]\x00"
SETKEY: Final = b"[SETKEY]\x00"
SETKEY_PADDING: Final = b"123456789012345678901234\x00"

# Authentication modes of a connection.
AUTH_NONE: Final = "none"  # auth exempt: {"MAC":...} greeting, no challenge
AUTH_CHALLENGE: Final = "challenge"  # a key is set: Hello V1 challenge
AUTH_SETKEY: Final = "setkey"  # no key and not exempt: [SETKEY] mode

_HEX: Final = frozenset(b"0123456789abcdefABCDEF")


class EmulatorTimeout(Exception):
    """A wait on the emulator did not complete (a harness problem, not a bug)."""


def _encrypt(key: bytes, data: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _decrypt(key: bytes, data: bytes) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def _md5(data: bytes) -> bytes:
    digest = hashes.Hash(hashes.MD5())
    digest.update(data)
    return digest.finalize()


def _frame(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message).encode() + b"\x00"


@dataclass
class EmulatedZone:
    """One zone: the hub's belief and the physical lamp."""

    zid: int
    name: str
    device_type: str = DIMMER
    power: bool = False
    power_level: int = MAX_POWER_LEVEL
    ramp_rate: int = DEFAULT_RAMP_RATE
    lamp_on: bool | None = None
    lamp_level: int | None = None

    def __post_init__(self) -> None:
        if self.device_type == SWITCH:
            # Sources/Socket_Task.c:6529-6546: a switch level is always 100.
            self.power_level = MAX_POWER_LEVEL
        if self.lamp_on is None:
            self.lamp_on = self.power
        if self.lamp_level is None:
            self.lamp_level = self.power_level

    def property_list(self) -> dict[str, Any]:
        """PropertyList of ReportZoneProperties.

        ALL_PROPERTIES_BITMASK is 0x37, "don't include ramp rate"
        (Includes/defines.h:182-187), in BuildZonePropertiesObject's order
        (Sources/Socket_Task.c:6686-6760). Power is the hub's belief, not the lamp.
        """
        return {
            "Name": self.name,
            "DeviceType": self.device_type,
            "PowerLevel": self.power_level,
            "Power": self.power,
        }


@dataclass
class RFEvent:
    """What the hub decided for one RF ramp request."""

    zid: int
    power: bool
    power_level: int
    transmitted: bool  # False: dropped, the hub believed it was already so
    source: str  # "json", "ramp_all" or "wall"
    connection: int | None = None


@dataclass
class ReceivedFrame:
    """Data the emulator received from a client."""

    connection: int
    phase: str  # "pre-auth" (swallowed by the challenge parser) or "json"
    raw: bytes
    message: Any  # decoded JSON, or None
    time: float


@dataclass
class SentFrame:
    """Data the emulator sent to a client."""

    connection: int
    raw: bytes
    message: Any
    time: float


@dataclass
class _Actions:
    """What a request handler sends besides its reply, and when."""

    before: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    after: list[Callable[[], Awaitable[None]]] = field(default_factory=list)


@dataclass
class ReplyRule:
    """Hold or drop the replies to matching requests."""

    predicate: Callable[[int, Mapping[str, Any]], bool]
    action: str  # "hold" or "drop"
    held: list[tuple[Any, bytes]] = field(default_factory=list)
    active: bool = True


class _Connection:
    def __init__(
        self,
        number: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        mode: str,
    ) -> None:
        self.number = number
        self.reader = reader
        self.writer = writer
        self.mode = mode
        self.task: asyncio.Task | None = None
        self.json_enabled = False  # the firmware accepts JSON requests
        self.authenticated_at: float | None = None
        self.greeted_at: float | None = None
        self.opened_at = asyncio.get_running_loop().time()
        self.closed_at: float | None = None
        self.last_send = self.opened_at
        self.ping_seq = 0
        self.greeting_released = asyncio.Event()
        self.closed = asyncio.Event()

    @property
    def open(self) -> bool:
        return self.closed_at is None


class LC7001Emulator:  # pylint: disable=too-many-instance-attributes
    """A fake LC7001 hub on 127.0.0.1."""

    def __init__(
        self,
        zones: list[EmulatedZone] | None = None,
        *,
        mac: str = MAC,
        key: bytes | None = None,
        auth: str | None = None,
        ping_interval: float = 0.02,
        auth_timeout: float = 1.0,
        auth_ok_delay: float = 0.0,
        internet: bool = True,
        firmware_version: str = "emulator",
        free_memory: int = 40000,
        effective_time_zone: int = 0,
        broadcast_before_reply: bool = True,
        mcuid: str = "00000000 00000000 00000000 00000000",
    ) -> None:
        self.mac = mac
        self.key = key
        # The firmware chooses the mode per connection (Sources/Socket_Task.c ~2780).
        self.auth = auth or (AUTH_CHALLENGE if key is not None else AUTH_NONE)
        # Sources/Socket_Task.c:3343, Includes/defines.h:38: a ping goes to a
        # socket that was sent nothing for MAX_SOCKET_QUIET_TIME (5000 ms)
        # since accept or since the last delivered frame.
        self.ping_interval = ping_interval
        self.pings_enabled = True
        # Sources/Socket_Task.c ~2930-3030, Includes/typedefs.h ~93: [OK] or
        # [INVALID] is sent when JSA_EVAL_WAIT_SEC (2 s) passed since the last
        # received character. Here: [INVALID] after auth_timeout without a
        # match, [OK] auth_ok_delay after the match (the firmware waits 2 s
        # for both).
        self.auth_timeout = auth_timeout
        self.auth_ok_delay = auth_ok_delay
        # True: a time server answers (SNTP or NIST). Change it at any time;
        # sync() or the next minute() then sets the clock.
        self.internet = internet
        self.firmware_version = firmware_version
        self.free_memory = free_memory
        # The MCU's unique ID, "%08X %08X %08X %08X" (Sources/Event_Task.c:336-337):
        # another value is another hub.
        self.mcuid = mcuid
        # Seconds east of UTC, DST included (EffectiveTimeZone, Sources/Socket_Task.c
        # :8313). Kept in flash, so a reboot keeps it.
        self.time_zone = effective_time_zone
        self.effective_time_zone = effective_time_zone
        self.daylight_saving_time = False
        self.location_info = "Emulated"
        self.add_a_light = False

        self.zones: dict[int, EmulatedZone] = {
            zone.zid: zone for zone in copy.deepcopy(zones or [])
        }

        # Output controls.
        self._talking = asyncio.Event()  # cleared while silent
        self._talking.set()
        self.hold_greeting = False  # accept TCP but send no greeting yet
        self.reply_delay = 0.0
        # True: a SetZoneProperties that the RF task acts on has its
        # ZonePropertiesChanged sent before the reply. The RF task (priority
        # 14) outranks the socket task (18) and broadcasts before it
        # transmits (Sources/Tasks.c:58, 62; Sources/RFM100_Tasks.c:2756-2786),
        # so when it is idle that is the firmware's usual order. False, or a
        # rf_broadcast_delay (the RF task busy): the reply goes first.
        self.broadcast_before_reply = broadcast_before_reply
        self.rf_broadcast_delay = 0.0
        self._rules: list[ReplyRule] = []

        # Records.
        self.received: list[ReceivedFrame] = []
        self.sent: list[SentFrame] = []
        self.rf_log: list[RFEvent] = []
        self.connections: list[_Connection] = []

        # The hub's clocks are the host's clocks plus clock_offset, which
        # advance() moves so that a test need not sleep. Home Assistant's
        # clock is not moved.
        self.clock_offset = 0.0
        # Boot-time state (reset by reboot()).
        self.boot_count = 0
        self._last_first_system_time = 0
        self._boot()

        self.port = 0
        self._server: asyncio.Server | None = None
        self._ticker: asyncio.Task | None = None
        self._changed = asyncio.Event()

    # ---- lifecycle ----

    def _boot(self) -> None:
        self.boot_count += 1
        self._boot_mono = self._mono()
        self.boot_time = self.utc()
        # Sources/Event_Task.c:2591-2593: the clock starts at DEFAULT_SYSTEM_TIME.
        self._set_mqx(DEFAULT_SYSTEM_TIME)
        self.synced = False  # systemTimeValid
        # Includes/globals.h:373-374, RAM only: 0 until the first sync.
        self.first_system_time = 0
        # Sources/Event_Task.c:191/303/486: one sequence for the debug, memory and
        # diagnostics broadcasts; a RAM global, so 0 again at boot, and it
        # wraps (see _next_seqno).
        self.msg_seqno = 0
        # Malloc_Count:/Free_Count: count every jansson allocation and free
        # (Sources/jansson/memory.c:76, :116): 0 at boot, then they only grow
        # (mod 2**32).
        self.malloc_count = 0
        self.free_count = 0
        self.free_memory_low_water = self.free_memory
        self.connection_sequence_num = 0
        self.debug_count = 0
        # Set a DIAGNOSTIC_COUNTERS key to make BroadcastDiagnostics carry it.
        self.diagnostic_counters: dict[str, int] = {}
        # Sources/Event_Task.c:2604-2617: the timer task syncs right after seeding,
        # about 1 s after boot and before a client can authenticate. The
        # emulator does it at once (it accepts no connection before).
        self.sync()

    async def start(self) -> int:
        """Start listening; return the port."""
        self._server = await asyncio.start_server(self._accept, HOST, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        if self._ticker is None:
            self._ticker = asyncio.create_task(self._tick())
        return self.port

    async def stop(self) -> None:
        """Close the listener and every connection; end every task."""
        if self._ticker is not None:
            self._ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None
        await self._close_listener()
        await self.drop()

    async def _close_listener(self) -> None:
        if self._server is not None:
            self._server.close()
            server, self._server = self._server, None
            # Python >= 3.12 waits for the connection handlers too.
            await self.drop()
            await server.wait_closed()

    @property
    def online(self) -> bool:
        return self._server is not None

    @property
    def silent(self) -> bool:
        """True: send nothing at all, as a stalled hub (replies are lost).

        A connection accepted while silent gets its greeting only when the
        hub talks again.
        """
        return not self._talking.is_set()

    @silent.setter
    def silent(self, value: bool) -> None:
        if value:
            self._talking.clear()
        else:
            self._talking.set()

    async def go_offline(self) -> None:
        """Refuse new connections and close the open ones (hub unreachable).

        Accepting and then closing would make the client spin: Connector.loop
        reconnects without backoff after a session ends.
        """
        await self._close_listener()

    async def go_online(self) -> None:
        """Accept connections again, on the same port."""
        if self._server is None:
            await self.start()

    @contextlib.asynccontextmanager
    async def offline(self) -> AsyncIterator[None]:
        """Be unreachable inside the block."""
        await self.go_offline()
        try:
            yield
        finally:
            await self.go_online()

    async def drop(self, connection: int | None = None) -> None:
        """Close connections (TCP FIN); the listener stays up."""
        for conn in self.connections:
            if conn.open and connection in (None, conn.number):
                self._close(conn)
        await asyncio.sleep(0)
        tasks = [
            conn.task
            for conn in self.connections
            if conn.task is not None
            and not conn.task.done()
            and connection in (None, conn.number)
        ]
        if tasks:
            await asyncio.wait(tasks, timeout=1.0)

    def _close(self, conn: _Connection) -> None:
        if conn.open:
            conn.closed_at = asyncio.get_running_loop().time()
            conn.json_enabled = False
            conn.writer.close()
            conn.greeting_released.set()  # wake a held greeting to exit
            conn.closed.set()
            self._notify()

    async def reboot(
        self,
        *,
        downtime: float = 0.0,
        internet: bool | None = None,
        announce: str | None = None,
    ) -> None:
        """Reboot: connections close and the volatile state is lost.

        announce sends the debug frames the firmware sends before that kind
        of reset (see announce_restart()). The firmware then resets without
        FIN or RST; the emulator closes its connections with a FIN.

        The zone table goes back to off/100 (Sources/Zones.c InitializeZoneArray), the
        lamps stay as they physically are, message counters start again, the
        clock is seeded again and firstSystemTime is 0 until a time sync
        (at boot when there is internet). The boot happens when the hub comes
        back, after downtime: the timer task starts with the JSON listener
        (Sources/Socket_Task.c:2302-2308), so uptime counts from then.
        """
        if announce is not None:
            await self.announce_restart(announce)
        await self.go_offline()
        if internet is not None:
            self.internet = internet
        if downtime:
            await asyncio.sleep(downtime)
        for zone in self.zones.values():
            # Sources/Zones.c:31-35: state and level live in RAM only. Name, type and
            # RampRate are in the flash record (Includes/typedefs.h:157-166).
            zone.power = BOOT_POWER
            zone.power_level = BOOT_POWER_LEVEL
        self._boot()
        await self.go_online()

    # ---- clock ----

    def utc(self) -> float:
        """UTC as a time server would give it to the hub."""
        return time.time() + self.clock_offset

    def _mono(self) -> float:
        return time.monotonic() + self.clock_offset

    def advance(self, seconds: float) -> None:
        """Let seconds pass for the hub at once (uptime and its clock).

        Only the hub's clocks move: Home Assistant's clock does not.
        """
        self.clock_offset += seconds

    def uptime(self) -> float:
        """Seconds since this boot."""
        return self._mono() - self._boot_mono

    def _set_mqx(self, seconds: float) -> None:
        self._mqx_set_to = seconds
        self._mqx_set_at = self._mono()

    def mqx_seconds(self) -> int:
        """The MQX clock: seeded at boot, then UTC + EffectiveTimeZone."""
        return int(self._mqx_set_to + self._mono() - self._mqx_set_at)

    def sync(self) -> bool:
        """One time sync attempt, getLocalTime() (Sources/Event_Task.c:975-1054).

        Without internet nothing changes. Otherwise the clock is set to UTC
        plus EffectiveTimeZone (SNTP Sources/Event_Task.c:999, NIST :914) and, at the
        first sync of this boot only, firstSystemTime to UTC seconds
        (:1047-1051, its single writer). minute() calls this while the hub
        is unsynced (:572-587).
        """
        if not self.internet:
            return False
        now = self.utc()
        if self.first_system_time == 0 and int(now) <= self._last_first_system_time:
            # Emulator device, not firmware: a real boot takes seconds, so
            # each boot's first sync falls in a later second than the last
            # boot's. Let the hub's clock reach that second.
            self.advance(self._last_first_system_time + 1 - now)
            now = self.utc()
        self._set_mqx(now + self.effective_time_zone)
        self.synced = True
        if self.first_system_time == 0:
            self.first_system_time = self.mqx_seconds() - self.effective_time_zone
            self._last_first_system_time = self.first_system_time
        return True

    def release_greeting(self) -> None:
        """Send the greeting to connections that were held."""
        self.hold_greeting = False
        for conn in self.connections:
            conn.greeting_released.set()

    # ---- connection handling ----

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        conn = _Connection(len(self.connections) + 1, reader, writer, self.auth)
        conn.task = asyncio.current_task()
        self.connections.append(conn)
        self.connection_sequence_num += 1
        self._notify()
        try:
            if self.hold_greeting:
                await conn.greeting_released.wait()
            while self.silent and conn.open:
                await self._wait_talking(conn)
            if conn.open:
                await self._serve(conn)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._close(conn)

    async def _serve(self, conn: _Connection) -> None:
        if conn.mode == AUTH_CHALLENGE:
            if not await self._challenge(conn):
                return
        elif conn.mode == AUTH_SETKEY:
            # Sources/Socket_Task.c ~2787-2800.
            await self._write(conn, SETKEY + self._mac_json() + SETKEY_PADDING)
            conn.greeted_at = conn.authenticated_at = self._now()
            conn.json_enabled = True
        else:
            # Sources/Socket_Task.c ~2805: the MAC JSON is sent without a NUL, so the
            # client sees it only with the next frame (the first ping).
            await self._write(conn, self._mac_json())
            conn.greeted_at = self._now()
            conn.json_enabled = True
        await self._json_loop(conn)

    async def _wait_talking(self, conn: _Connection) -> None:
        talking = asyncio.ensure_future(self._talking.wait())
        closed = asyncio.ensure_future(conn.closed.wait())
        try:
            await asyncio.wait({talking, closed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            talking.cancel()
            closed.cancel()

    def _mac_json(self) -> bytes:
        return json.dumps({"MAC": self.mac}, separators=(",", ":")).encode()

    async def _challenge(self, conn: _Connection) -> bool:
        """Sources/Socket_Task.c ~2826-3040: challenge, then a sliding hex window.

        Every received character restarts a JSA_EVAL_WAIT_SEC timer; the
        response is judged when it expires. Characters that are not hex
        reset the window, so a JSON request sent before the response is
        swallowed (recorded with phase "pre-auth") and never answered.
        """
        assert self.key is not None, "challenge mode needs a key"
        challenge = os.urandom(16)
        ascii_challenge = challenge.hex().upper().encode()
        await self._write(conn, GREETING)
        await self._write(conn, ascii_challenge[:16])
        await self._write(conn, ascii_challenge[16:])
        await self._write(conn, b" " + self.mac.encode())
        conn.greeted_at = self._now()
        expected = _encrypt(self.key, challenge).hex().encode()
        window = b""
        matched = False
        while not matched:
            try:
                data = await asyncio.wait_for(
                    conn.reader.read(4096), self.auth_timeout
                )
            except TimeoutError:
                break
            if not data:
                return False
            self._record(conn, "pre-auth", data)
            for byte in data:
                if byte in _HEX:
                    window = (window + bytes([byte]))[-32:]
                    if len(window) == 32 and window.lower() == expected:
                        matched = True
                        break
                else:
                    window = b""
        if matched:
            # Assumption: what arrives while the hub waits to judge is read
            # as JSON after [OK].
            if self.auth_ok_delay:
                await asyncio.sleep(self.auth_ok_delay)
            await self._write(conn, AUTH_OK)
            conn.authenticated_at = self._now()
            conn.json_enabled = True
            return True
        await self._write(conn, AUTH_INVALID)
        return False

    async def _json_loop(self, conn: _Connection) -> None:
        while conn.open:
            raw = await conn.reader.readuntil(b"\x00")
            try:
                message = json.loads(raw[:-1])
            except json.JSONDecodeError:
                message = None
            self._record(conn, "json", raw[:-1], message)
            if isinstance(message, dict):
                await self._process(conn, message)

    def _record(
        self, conn: _Connection, phase: str, raw: bytes, message: Any = None
    ) -> None:
        self.received.append(
            ReceivedFrame(conn.number, phase, raw, message, self._now())
        )
        self._notify()

    async def _write(self, conn: _Connection, data: bytes) -> bool:
        if self.silent or not conn.open:
            return False
        try:
            message = json.loads(data[:-1]) if data.endswith(b"\x00") else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            message = None
        conn.writer.write(data)
        try:
            await conn.writer.drain()
        except ConnectionError:
            self._close(conn)
            return False
        conn.last_send = self._now()
        self.sent.append(SentFrame(conn.number, data, message, conn.last_send))
        if (
            conn.authenticated_at is None
            and conn.mode == AUTH_NONE
            and data.endswith(b"\x00")
        ):
            # The client authenticates when it reads the MAC with this frame.
            conn.authenticated_at = conn.last_send
        self._notify()
        return True

    async def _send_message(self, conn: _Connection, message: Mapping) -> bool:
        self._allocate()
        return await self._write(conn, _frame(message))

    def _allocate(self, count: int = 1) -> None:
        """Every JSON object built or parsed is allocated and freed."""
        self.malloc_count = (self.malloc_count + count) & COUNTER_MASK
        self.free_count = (self.free_count + count) & COUNTER_MASK

    def _next_seqno(self) -> int:
        """(int) ++msgSequenceNum: 65535 is followed by 0."""
        self.msg_seqno = (self.msg_seqno + 1) & SEQNO_MASK
        return self.msg_seqno

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(max(self.ping_interval / 2, 0.005))
            if not self.pings_enabled or self.silent:
                continue
            now = self._now()
            for conn in self.connections:
                if (
                    conn.open
                    and conn.json_enabled
                    and now - conn.last_send >= self.ping_interval
                ):
                    await self.ping(conn.number)

    # ---- request processing ----

    async def _process(self, conn: _Connection, request: dict[str, Any]) -> None:
        # Sources/Socket_Task.c ~5462 ProcessJsonPacket(): ID, then Service, then the
        # handler's fields, then Status Success unless an error was set.
        self._allocate()
        if "ID" not in request:
            reply: dict[str, Any] = {"ID": 0}
            self._error(reply, "No 'ID' field.", 1)
            await self._reply(conn, request, reply)
            return
        reply = {"ID": request["ID"]}
        service = request.get("Service")
        if not isinstance(service, str):
            self._error(reply, "No 'Service' field.", 2)
            await self._reply(conn, request, reply)
            return
        reply["Service"] = service
        actions = _Actions()
        if conn.mode == AUTH_SETKEY and service != "SetSystemProperties":
            # Sources/Socket_Task.c ~5039: only SetSystemProperties/Keys in this mode.
            self._error(reply, "Only Keys may be set in this mode.", 3)
        else:
            handler = getattr(self, f"_handle_{service}", None)
            if handler is None:
                self._error(reply, "Unknown 'Service'.", 4)
            else:
                result = handler(conn, request, reply)
                if isinstance(result, _Actions):
                    actions = result
                elif result:
                    actions.after.extend(result)
        reply.setdefault("Status", "Success")
        # Sources/Socket_Task.c:3258-3303: frames queued while the request is handled
        # go out before the reply, the handler's echo right after it.
        for action in actions.before:
            await action()
        await self._reply(conn, request, reply)
        for action in actions.after:
            await action()

    @staticmethod
    def _error(reply: dict[str, Any], text: str, code: int) -> None:
        reply["Status"] = "Error"
        reply["ErrorText"] = text
        reply["ErrorCode"] = code

    async def _reply(
        self, conn: _Connection, request: Mapping, reply: Mapping
    ) -> None:
        for rule in self._rules:
            if rule.active and rule.predicate(conn.number, request):
                if rule.action == "hold":
                    rule.held.append((conn, _frame(reply)))
                return
        if self.reply_delay:
            await asyncio.sleep(self.reply_delay)
        await self._send_message(conn, reply)

    def _handle_ListZones(self, conn, request, reply):  # noqa: N802
        reply["ZoneList"] = [{"ZID": zid} for zid in sorted(self.zones)]

    def _zone_or_error(self, request, reply) -> EmulatedZone | None:
        zid = request.get("ZID")
        if not isinstance(zid, int) or isinstance(zid, bool):
            self._error(reply, "Zone ID must be an integer", 5)
            return None
        zone = self.zones.get(zid)
        if zone is None:
            self._error(reply, f"Zone ID {zid} doesn't exist.", 6)
        return zone

    def _handle_ReportZoneProperties(self, conn, request, reply):  # noqa: N802
        """Sources/Socket_Task.c:6227-6283: ZID and PropertyList on success only.

        An error reply has ID, Service, Status, ErrorText and ErrorCode
        (BuildErrorResponse, Sources/Socket_Task.c:4885-4890): no ZID.
        """
        zone = self._zone_or_error(request, reply)
        if zone is not None:
            reply["ZID"] = zone.zid
            reply["PropertyList"] = zone.property_list()

    def _handle_SetZoneProperties(self, conn, request, reply):  # noqa: N802
        """Sources/Socket_Task.c:6291-6470 and Sources/RFM100_Tasks.c:2669-2800.

        The reply carries only ID, Service and Status (no ZID). A change in
        Power/PowerLevel is reported later by a ZonePropertiesChanged
        broadcast from the RF task, and only if the hub transmits.
        """
        zone = self._zone_or_error(request, reply)
        if zone is None:
            return None
        properties = request.get("PropertyList")
        if not isinstance(properties, dict):
            self._error(reply, "Invalid 'PropertyList'.", 7)
            return None
        target_power = zone.power
        target_level = zone.power_level
        transmit = False
        broadcast = False
        for name, value in properties.items():
            if name == "Power":
                if not isinstance(value, bool):
                    self._error(reply, "PropertyList, Power must be boolean.", 8)
                    return None
                target_power = value
                transmit = True
            elif name == "PowerLevel":
                if (
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or not 1 <= value <= MAX_POWER_LEVEL
                ):
                    self._error(reply, "PropertyList, Power Lvl must be 1 - 100.", 9)
                    return None
                if zone.device_type == SWITCH:
                    target_level = MAX_POWER_LEVEL
                    broadcast = True
                else:
                    target_level = value
                    transmit = True
            elif name == "RampRate":
                if not isinstance(value, int) or not 0 <= value <= 100:
                    self._error(reply, "PropertyList, Ramp Rate must be 0 - 100.", 10)
                    return None
                broadcast = True
            elif name == "Name":
                if not isinstance(value, str):
                    self._error(reply, "PropertyList, Name must be string.", 11)
                    return None
                broadcast = True
            else:
                self._error(reply, "Invalid Property' in List.", 12)
                return None
        zone.ramp_rate = properties.get("RampRate", DEFAULT_RAMP_RATE)
        if "Name" in properties:
            zone.name = properties["Name"]
        actions = _Actions()
        if broadcast:
            # Sources/Socket_Task.c:6436-6462: a copy of the request, sent after the
            # reply (Sources/Socket_Task.c:3300-3303), without Power.
            echo = copy.deepcopy(request)
            echo_properties = echo["PropertyList"]
            if not transmit and zone.device_type == SWITCH:
                echo_properties["PowerLevel"] = MAX_POWER_LEVEL
            else:
                echo_properties.pop("PowerLevel", None)
            echo_properties.pop("Power", None)
            echo.update({"ID": 0, "Status": "Success", "Service": "ZonePropertiesChanged"})

            async def send_echo() -> None:
                await self.broadcast(echo)

            actions.after.append(send_echo)
        if transmit:

            async def ramp() -> None:
                if self.rf_broadcast_delay:
                    await asyncio.sleep(self.rf_broadcast_delay)
                await self._ramp(zone, target_power, target_level, "json", conn.number)

            if self.broadcast_before_reply and not self.rf_broadcast_delay:
                actions.before.append(ramp)
            else:
                actions.after.append(ramp)
        return actions

    async def _ramp(
        self,
        zone: EmulatedZone,
        power: bool,
        level: int,
        source: str,
        connection: int | None = None,
    ) -> None:
        """Sources/RFM100_Tasks.c:2669-2800 HandleTransmitTaskMessage().

        The decision is taken against the hub's belief: on at the same level
        or off and staying off sends no RF (:2712-2735); off with a new level
        stores and broadcasts it (:2736-2749).
        """
        transmit = True
        level_broadcast = False
        if zone.power == power:
            if power:
                # "next=ON powerLevel matches targetPowerLevel": no RF.
                transmit = zone.power_level != level
            else:
                # "No need to send a ramp command" when off and staying off,
                # but a new level is still stored and broadcast.
                transmit = False
                level_broadcast = zone.power_level != level
        self.rf_log.append(RFEvent(zone.zid, power, level, transmit, source, connection))
        if transmit:
            zone.lamp_on = power
            zone.lamp_level = level
        if transmit or level_broadcast:
            zone.power = power
            zone.power_level = level
            await self.broadcast_zone_changed(zone.zid)
        self._notify()

    def _handle_ReportSystemProperties(self, conn, request, reply):  # noqa: N802
        reply["PropertyList"] = self.system_properties()

    def _handle_SetSystemProperties(self, conn, request, reply):  # noqa: N802
        properties = request.get("PropertyList")
        if not isinstance(properties, dict):
            self._error(reply, "Invalid 'PropertyList'.", 7)
            return
        if "Keys" in properties:
            # Assumption (JSA_HandleKeysProperty not read): Keys is the hex of
            # AES(old, old) + AES(old, new); the new key applies to later
            # connections.
            keys = bytes.fromhex(properties["Keys"])
            old = self.key or _md5(b"")
            if _decrypt(old, keys[:16]) != old:
                self._error(reply, "Keys invalid.", 13)
                return
            self.key = _decrypt(old, keys[16:32])
            self.auth = AUTH_CHALLENGE
        if "AddALight" in properties:
            self.add_a_light = bool(properties["AddALight"])

    def _handle_TriggerRampAllCommand(self, conn, request, reply):  # noqa: N802
        """Sources/Socket_Task.c:10930-11068: one RF multicast, then every zone.

        HandleTargetValueAll() runs inside the request handler, so its
        per-zone ZonePropertiesChanged frames (ID, Service, ZID, PropertyList
        with PowerLevel and Power, Status) precede the reply. Only named
        switches and dimmers: a switch is on above 49, a dimmer above 0 and
        it takes the level only at 100. The multicast is sent whatever the
        hub believes, so every lamp follows. Assumption (the device firmware
        is not in the tree): a lamp ends at the level the hub stores, also
        for a level between 1 and 99.
        """
        # Sources/Socket_Task.c:10946-10973.
        if "PowerLevel" not in request:
            self._error(reply, "No PowerLevel field", 14)
            return None
        level = request["PowerLevel"]
        if not isinstance(level, int) or isinstance(level, bool):
            self._error(reply, "PowerLevel is not an integer", 15)
            return None
        if not 0 <= level <= MAX_POWER_LEVEL:
            self._error(reply, "Power Level must be between 0 - 100.", 16)
            return None

        async def ramp_all() -> None:
            for zid in sorted(self.zones):
                zone = self.zones[zid]
                if not zone.name or zone.device_type not in (SWITCH, DIMMER):
                    continue
                if zone.device_type == SWITCH:
                    zone.power = level > 49
                    if zone.power:
                        zone.power_level = MAX_POWER_LEVEL
                else:
                    zone.power = level > 0
                    if level == MAX_POWER_LEVEL:
                        zone.power_level = level
                zone.lamp_on = zone.power
                zone.lamp_level = zone.power_level
                self.rf_log.append(
                    RFEvent(
                        zid, zone.power, zone.power_level, True, "ramp_all", conn.number
                    )
                )
                await self.broadcast(
                    {
                        "ID": 0,
                        "Service": "ZonePropertiesChanged",
                        "ZID": zid,
                        "PropertyList": {
                            "PowerLevel": zone.power_level,
                            "Power": zone.power,
                        },
                        "Status": "Success",
                    }
                )

        return _Actions(before=[ramp_all])

    def system_properties(self) -> dict[str, Any]:
        """PropertyList of ReportSystemProperties (Sources/Socket_Task.c:8172-8351)."""
        return {
            "AddALight": self.add_a_light,
            "TimeZone": self.time_zone,
            "EffectiveTimeZone": self.effective_time_zone,
            "DaylightSavingTime": self.daylight_saving_time,
            "LocationInfo": self.location_info,
            "Configured": True,
            "CurrentTime": self.current_time(),
        }

    # ---- reply controls ----

    def hold_replies(
        self, predicate: Callable[[int, Mapping[str, Any]], bool] | None = None
    ) -> ReplyRule:
        """Hold the replies to matching requests until release_replies()."""
        rule = ReplyRule(predicate or (lambda _c, _r: True), "hold")
        self._rules.append(rule)
        return rule

    def drop_replies(
        self, predicate: Callable[[int, Mapping[str, Any]], bool] | None = None
    ) -> ReplyRule:
        """Never answer matching requests (they are still processed)."""
        rule = ReplyRule(predicate or (lambda _c, _r: True), "drop")
        self._rules.append(rule)
        return rule

    async def release_replies(self, rule: ReplyRule) -> None:
        """Stop the rule and send what it held to connections still open."""
        rule.active = False
        held, rule.held = rule.held, []
        for conn, data in held:
            await self._write(conn, data)

    # ---- zone and broadcast controls ----

    def set_zone(
        self,
        zid: int,
        *,
        power: bool | None = None,
        power_level: int | None = None,
        lamp: bool = True,
    ) -> None:
        """Change a zone with no broadcast (e.g. while no client is connected)."""
        zone = self.zones[zid]
        if power is not None:
            zone.power = power
            if lamp:
                zone.lamp_on = power
        if power_level is not None and zone.device_type == DIMMER:
            zone.power_level = power_level
            if lamp:
                zone.lamp_level = power_level

    async def wall_switch(
        self, zid: int, power: bool, power_level: int | None = None
    ) -> None:
        """Someone used the wall switch: lamp, hub table and a broadcast."""
        zone = self.zones[zid]
        level = zone.power_level if power_level is None else power_level
        self.rf_log.append(RFEvent(zid, power, level, True, "wall"))
        self.set_zone(zid, power=power, power_level=level)
        await self.broadcast_zone_changed(zid)

    async def broadcast(self, message: Mapping[str, Any]) -> None:
        """Send a frame to every connection that is in JSON mode."""
        for conn in self.connections:
            if conn.open and conn.json_enabled:
                await self._send_message(conn, message)

    async def broadcast_zone_changed(self, zid: int) -> None:
        """Sources/RFM100_Tasks.c:2766-2786: ZID, PropertyList, ID, Service, Status."""
        zone = self.zones[zid]
        await self.broadcast(
            {
                "ZID": zid,
                "PropertyList": {"PowerLevel": zone.power_level, "Power": zone.power},
                "ID": 0,
                "Service": "ZonePropertiesChanged",
                "Status": "Success",
            }
        )

    async def broadcast_zone_added(self, zid: int) -> None:
        await self.broadcast(
            {"ID": 0, "Service": "ZoneAdded", "ZID": zid, "Status": "Success"}
        )

    def memory_message(self, **overrides: Any) -> dict[str, Any]:
        """Sources/Event_Task.c:265-306 broadcastMemoryUse().

        The frame is built (and its Seqno taken) whether or not a client is
        connected.
        """
        self._allocate()
        seqno = self._next_seqno()
        message: dict[str, Any] = {
            "ID": 0,
            "Service": "BroadcastMemory",
            "FreeMemory:": self.free_memory,
            "FreeMemLowWater:": self.free_memory_low_water,
            "Malloc_Count:": self.malloc_count,
            "Free_Count:": self.free_count,
            "JsonConnections:": sum(
                1 for conn in self.connections if conn.open and conn.json_enabled
            ),
            "StaticRamUsage:": 100000,
            "PeakRamUsage:": 200000,
            "CurrentTime": self.current_time(),
            "uSec": 0,
            "Seqno": seqno,
            "Status": "Success",
        }
        message.update(overrides)
        return message

    def diagnostics_message(self, **overrides: Any) -> dict[str, Any]:
        """Sources/Event_Task.c:314-489 broadcastDiagnostics().

        It takes the next Seqno too (:486), so a minute tick advances the
        shared sequence by two.
        """
        self._allocate()
        seqno = self._next_seqno()
        message: dict[str, Any] = {
            "ID": 0,
            "Service": "BroadcastDiagnostics",
            "FirmwareVersion": self.firmware_version,
            "firstSystemTime": self.first_system_time,
            "MACAddress": ":".join(
                self.mac[i : i + 2] for i in range(6, 12, 2)
            ),
            "MCUID": self.mcuid,
            "connectionSequenceNum": self.connection_sequence_num,
            "FirstTimeRecorded": "Undefined",
            "AuthExempt": "Yes" if self.auth == AUTH_NONE else "No",
        }
        for key in DIAGNOSTIC_COUNTERS:
            if self.diagnostic_counters.get(key):
                message[key] = self.diagnostic_counters[key]
        message |= {
            "task_heartbeat_bitmask:": 0,
            "CurrentTime": self.current_time(),
            "uSec": 0,
            "Seqno": seqno,
            "Status": "Success",
        }
        message.update(overrides)
        return message

    def debug_message(
        self, number: int, service: str | None, data: str
    ) -> dict[str, Any]:
        """Sources/Event_Task.c:146-192 broadcastDebug(): no Service and no Status.

        Context counts the debug frames of this boot (a static int, :150),
        an empty text becomes "null-string" (:172-182).
        """
        context = f"{self.debug_count:06d}Debug"
        if service:
            context += f" {service}"
        self.debug_count += 1
        self._allocate()
        seqno = self._next_seqno()
        return {
            "ID": 0,
            "Context": context,
            "DebugStr": data or "null-string",
            "CurrentTime": self.current_time(),
            "uSec": 0,
            "Seqno": seqno,
            "Number": number,
        }

    async def broadcast_memory(self, **overrides: Any) -> dict[str, Any]:
        message = self.memory_message(**overrides)
        await self.broadcast(message)
        return message

    async def broadcast_diagnostics(self, **overrides: Any) -> dict[str, Any]:
        message = self.diagnostics_message(**overrides)
        await self.broadcast(message)
        return message

    async def broadcast_debug(
        self,
        number: int = 0,
        service: str | None = "Watchdog:",
        data: str = "Task has stalled - REBOOT",
    ) -> dict[str, Any]:
        """Default: what Sources/RFM100_Tasks.c:1711-1716 sends before a reset."""
        message = self.debug_message(number, service, data)
        await self.broadcast(message)
        return message

    async def broadcast_watchdog_reboot(
        self, task: int = TASK_ELIOT_MQTT
    ) -> dict[str, Any]:
        """The third stall since boot: this frame, 1 s, then a reset.

        Sources/RFM100_Tasks.c:1711-1716; Number is the stalled task.
        """
        return await self.broadcast_debug(
            task, "Watchdog:", "Task has stalled - REBOOT"
        )

    async def broadcast_task_counters_normal(self) -> dict[str, Any]:
        """A 5-minute watchdog pass with no stall.

        Sources/RFM100_Tasks.c:1723-1730.
        """
        return await self.broadcast_debug(
            0, "Watchdog:", "All task counters are normal"
        )

    async def broadcast_system_restart(self, remaining_ms: int = 900) -> dict[str, Any]:
        """Sources/Socket_Task.c:2640-2644: while 0 < restartSystemTimer < 1000 ms.

        SystemRestart and ClearFlash set the timer to 1000 (Sources/Socket_Task.c
        :1561-1566, 4631-4638), a firmware install to 2000 (:3986); Number
        is the time left.
        """
        return await self.broadcast_debug(remaining_ms, "Socket_Task", "SYSTEM RESTART")

    async def broadcast_firmware_install(self) -> list[dict[str, Any]]:
        """UPDATE_COMMAND_INSTALL_FIRMWARE, Sources/Socket_Task.c:3959-3963."""
        context = "UPDATE_COMMAND_INSTALL_FIRMWARE"
        return [
            await self.broadcast_debug(0, context, text)
            for text in (
                "Entering InstallFirmwareToFlash()",
                "InstallFirmwareToFlash() returned code",
            )
        ]

    async def broadcast_forced_restart(self) -> dict[str, Any]:
        """The restart timer did not fire: reset 1 s later.

        Sources/Socket_Task.c:3988-3991.
        """
        return await self.broadcast_debug(
            0, "restartSystemTimer failed - Forcing restart...", ""
        )

    async def announce_restart(self, kind: str) -> list[dict[str, Any]]:
        """Send the debug frames that precede a reset of this kind."""
        frames: list[dict[str, Any]] = []
        if kind == ANNOUNCE_WATCHDOG:
            frames.append(await self.broadcast_watchdog_reboot())
        elif kind in (ANNOUNCE_FIRMWARE_INSTALL, ANNOUNCE_FORCED_RESTART):
            frames.extend(await self.broadcast_firmware_install())
        elif kind != ANNOUNCE_SYSTEM_RESTART:
            raise ValueError(kind)
        if kind == ANNOUNCE_FORCED_RESTART:
            frames.append(await self.broadcast_forced_restart())
        elif kind != ANNOUNCE_WATCHDOG:
            # The socket task repeats the frame until the reset.
            for remaining_ms in (900, 600, 300):
                frames.append(await self.broadcast_system_restart(remaining_ms))
        return frames

    def time_change_message(self) -> dict[str, Any]:
        """Sources/Event_Task.c:243-260 broadcastTimeChange(): no Seqno."""
        self._allocate()
        return {
            "ID": 0,
            "Service": "SystemPropertiesChanged",
            # BuildSystemPropertiesObject(NEW_TIME), Sources/Socket_Task.c:8327-8337.
            "PropertyList": {"CurrentTime": self.current_time()},
            "Status": "Success",
        }

    async def broadcast_time_change(self) -> dict[str, Any]:
        message = self.time_change_message()
        await self.broadcast(message)
        return message

    async def minute(self) -> None:
        """HandleMinuteChange(), Sources/Event_Task.c:556-645, as a client sees it.

        A sync attempt while unsynced (:572-587), then SystemPropertiesChanged
        with CurrentTime (:597), BroadcastMemory and BroadcastDiagnostics
        (:642-643). The hub pushes nothing when a client connects: these
        come only with the minute tick.
        """
        if not self.synced:
            self.sync()
        await self.broadcast_time_change()
        await self.broadcast_memory()
        await self.broadcast_diagnostics()

    async def ping(self, connection: int | None = None) -> None:
        """Sources/Socket_Task.c:3343-3359: PingSeq counts per connection."""
        for conn in self.connections:
            if conn.open and conn.json_enabled and connection in (None, conn.number):
                conn.ping_seq += 1
                await self._send_message(
                    conn,
                    {
                        "ID": 0,
                        "Service": "ping",
                        "CurrentTime": self.current_time(),
                        "PingSeq": conn.ping_seq,
                        "Status": "Success",
                    },
                )

    def current_time(self) -> int:
        """CurrentTime of every frame: the MQX clock minus the offset.

        mqxTime.SECONDS - effectiveGmtOffsetSeconds in pings and
        ReportSystemProperties (Sources/Socket_Task.c:3355, 8336) and in debug,
        memory and diagnostics frames (Sources/Event_Task.c:188, 301, 484).
        Unsynced: DEFAULT_SYSTEM_TIME + uptime - EffectiveTimeZone; after a
        sync: UTC.
        """
        return self.mqx_seconds() - self.effective_time_zone

    # ---- queries and waits ----

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _notify(self) -> None:
        self._changed.set()

    @property
    def current(self) -> _Connection | None:
        """The most recent open connection."""
        for conn in reversed(self.connections):
            if conn.open:
                return conn
        return None

    def requests(
        self,
        service: str | None = None,
        *,
        connection: int | None = None,
        zid: int | None = None,
    ) -> list[ReceivedFrame]:
        """JSON requests received, filtered."""
        return [
            frame
            for frame in self.received
            if frame.phase == "json"
            and isinstance(frame.message, dict)
            and (service is None or frame.message.get("Service") == service)
            and (connection is None or frame.connection == connection)
            and (zid is None or frame.message.get("ZID") == zid)
        ]

    def rf(self, zid: int | None = None, **match: Any) -> list[RFEvent]:
        return [
            event
            for event in self.rf_log
            if (zid is None or event.zid == zid)
            and all(getattr(event, k) == v for k, v in match.items())
        ]

    async def wait_for(
        self, predicate: Callable[[], Any], timeout: float = 2.0, what: str = ""
    ) -> Any:
        """Wait until predicate() is truthy; return its value."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            value = predicate()
            if value:
                return value
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise EmulatorTimeout(what or repr(predicate))
            self._changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), min(remaining, 0.01))

    async def wait_request(
        self,
        service: str,
        *,
        connection: int | None = None,
        zid: int | None = None,
        count: int = 1,
        timeout: float = 2.0,
    ) -> ReceivedFrame:
        frames = await self.wait_for(
            lambda: (
                found
                if len(found := self.requests(service, connection=connection, zid=zid))
                >= count
                else None
            ),
            timeout,
            f"{count} x {service} (connection {connection}, zid {zid})",
        )
        return frames[count - 1]

    async def wait_connection(self, number: int, timeout: float = 2.0) -> _Connection:
        return await self.wait_for(
            lambda: len(self.connections) >= number and self.connections[number - 1],
            timeout,
            f"connection {number}",
        )

    async def wait_authenticated(
        self, number: int, timeout: float = 2.0
    ) -> _Connection:
        conn = await self.wait_connection(number, timeout)
        await self.wait_for(
            lambda: conn.authenticated_at is not None,
            timeout,
            f"connection {number} authenticated",
        )
        return conn
