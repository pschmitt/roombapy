"""Prototype async Roomba client — vertical slice.

Not the finished v2. This exists to test whether the interface proposed in
the design document survives contact with an implementation. It covers one
path end to end: construct, connect, subscribe, receive, drive the state
machine, reconnect, disconnect.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import aiomqtt
import orjson

from roombapy import rrtp
from roombapy.schedules import (
    RobotSchedule,
    ScheduleEntry,
    ScheduleFormatError,
)
from roombapy.state import RoombaMessage, RoombaStateMachine
from roombapy.tls import generate_tls_context

if TYPE_CHECKING:
    import ssl

    from roombapy.const import ErrorCode, ErrorMessage, State
    from roombapy.types import ReportedState

__all__ = [
    "MAX_CONNECTION_RETRIES",
    "RoombaAuthError",
    "RoombaClient",
    "RoombaConnectionError",
    "RoombaError",
    "RoombaMessage",
    "RoombaScheduleError",
    "RoombaScopeError",
    "TransportOptions",
]

#: Fastest position poll a caller may ask for.
#:
#: 0.5 s is the only rate anyone has verified: 100 of 100 requests
#: answered on a moving i7+, latencies 0.24-0.78 s. That was a STRESS
#: TEST rather than a recommendation -- @Thonno picked it to see whether
#: the robot would hold up and whether a rate limit existed, and it is
#: the ceiling of what is known to work, not a suggestion.
#:
#: The floor keeps a caller from finding the real limit on somebody
#: else's hardware.
_MIN_POSITION_INTERVAL = 0.5

#: Default poll interval.
#:
#: 1 Hz rather than the 2 Hz that was tested, because the tested figure
#: was a stress test. Over a 77-minute mission that is ~4,600 requests
#: instead of ~9,200, and the resulting spacing is still around 125 mm
#: -- comparable to the 132 mm a 900-series publishes unprompted.
#:
#: Callers who want the denser trail can ask for it; the default should
#: not be the hardest thing the robot survived.
_DEFAULT_POSITION_INTERVAL = 1.0

#: How long to wait for the robot to publish a pose before asking for
#: one. Generous on purpose: whichever generation this is, it settles
#: the question in a couple of seconds, and getting it wrong the other
#: way means polling a robot that was already telling us.
_SHADOW_GRACE = 3.0

#: Silent replies before the stream declares the robot incapable.
#: Three rather than one, because a single miss can be a dropped
#: connection -- and three costs a second and a half rather than the
#: rest of a mission.
_UNSUPPORTED_AFTER = 3

MAX_CONNECTION_RETRIES = 3
# How long to wait for the robot to acknowledge the subscription before
# carrying on without its SUBACK. One that answers does so in milliseconds.
SUBSCRIBE_ACK_TIMEOUT = 3.0
RECONNECT_BACKOFF_MIN = 1.0
RECONNECT_BACKOFF_MAX = 60.0
# Without jitter every robot in a household comes back in lockstep after a
# router restart, which is the moment the network can least afford it.
RECONNECT_BACKOFF_JITTER = 0.25
# How long disconnect() waits for in-flight callbacks before cancelling.
CALLBACK_DRAIN_TIMEOUT = 5.0

# CONNACK codes meaning "your credentials are wrong": 4 and 5 in MQTT 3.1.1,
# 134 and 135 in MQTT 5.
AUTH_FAILURE_CODES = frozenset({4, 5, 134, 135})

# Whether a command is scoped to selected rooms is decided by one thing only:
# whether the `regions` array is present and non-empty. Null and empty are
# treated identically by the robot — the key is omitted and the robot cleans
# the whole house. `rid`/`region_id` are element fields inside the array, not
# a top-level scope gate, and `command_type`/`operatingMode` are orthogonal.
#
# Verified against MissionCommand::toPayload in the vendor app: the emit is
# gated on `regions != null && regions.length != 0`, and against field dumps
# (i7+ with region_ids populated versus i3+ with an empty list).
#
# The failure this guards against is not a wrong reply but a robot that
# leaves the dock and cleans an entire home when the caller asked for one
# room.
REGION_SCOPED_COMMANDS = frozenset({"start", "clean", "cleanRoom"})

MessageCallback = Callable[[RoombaMessage], Awaitable[None] | None]
ErrorCallback = Callable[[str | None], Awaitable[None] | None]
ConnectionState = Literal["connected", "disconnected"]
StateCallback = Callable[[ConnectionState, str | None], Awaitable[None] | None]
Unsubscribe = Callable[[], None]
RobotPreference = str | int | dict[str, int]


@dataclass(frozen=True, slots=True)
class TransportOptions:
    """Rarely-changed transport settings, kept out of the constructor."""

    port: int = 8883
    topic: str = "#"
    tls_context: ssl.SSLContext | None = None
    exclude: str = ""
    update_seconds: int = 300


class RoombaError(Exception):
    """Base class for errors raised by this client."""


class RoombaConnectionError(RoombaError):
    """The robot could not be reached."""


class RoombaAuthError(RoombaConnectionError):
    """The robot rejected the credentials."""


class RoombaScopeError(RoombaError, ValueError):
    """A room-scoped command would have run over the whole house."""


class RoombaScheduleError(RoombaError):
    """A schedule operation could not be completed on the robot."""


class RoombaClient:
    """Async client for a local Roomba MQTT connection."""

    def __init__(
        self,
        address: str,
        blid: str,
        password: str,
        *,
        transport: TransportOptions | None = None,
    ) -> None:
        """Store connection parameters; no I/O happens here."""
        self.log = logging.getLogger(__name__)
        self.address = address
        self.blid = blid
        self.password = password
        options = transport or TransportOptions()
        self.port = options.port
        self.topic = options.topic
        self.exclude = options.exclude
        self.update_seconds = options.update_seconds
        self._tls_context = options.tls_context or generate_tls_context()
        self._last_full_update = time.monotonic()

        self._state = RoombaStateMachine()
        self._client: aiomqtt.Client | None = None
        self._task: asyncio.Task[None] | None = None
        self._first_connect: asyncio.Future[None] | None = None
        self._connected = False
        self._closing = False
        self.client_error: str | None = None

        self._on_message: list[MessageCallback] = []
        self._on_disconnect: list[ErrorCallback] = []
        self._on_state: list[StateCallback] = []
        self.auth_error: RoombaAuthError | None = None
        self._pending_callbacks: set[asyncio.Task[None]] = set()
        self._watchers: set[asyncio.Queue[RoombaMessage]] = set()
        #: Outstanding position requests, matched by reqId.
        self._rrtp = rrtp.RrtpRequests()
        #: One poller feeds however many position watchers there are.
        #: Mapped to the interval each asked for, so the poller can drop
        #: back to a slower rate when a fast watcher leaves.
        self._position_watchers: dict[
            asyncio.Queue[rrtp.RobotPosition], float
        ] = {}
        self._position_poller: asyncio.Task[None] | None = None
        #: Set once a shadow pose arrives. Latching rather than
        #: re-checking: a robot that has published once will publish
        #: again, and this must survive a quiet moment mid-mission.
        self._shadow_publishes_pose = False
        #: Interval the shared poller currently runs at.
        self._position_interval = float("inf")
        #: Set once this robot has failed to answer position requests.
        #: Cleared on disconnect, because a firmware update that adds
        #: the capability brings a reconnect with it -- a permanent
        #: "cannot" would outlive the reason for it.
        self._position_unsupported = False
        self._closed_event = asyncio.Event()
        #: Serializes read-modify-write schedule operations on this client.
        self._schedule_lock = asyncio.Lock()
        #: Events set whenever a state message has been merged.
        self._state_waiters: set[asyncio.Event] = set()

    # ------------------------------------------------------------------
    # state
    # ------------------------------------------------------------------

    @property
    def master_state(self) -> RoombaMessage:
        """Accumulated reported state, same shape as the threaded client."""
        return self._state.master_state

    @property
    def reported(self) -> ReportedState:
        """Typed view of the reported state — the same dict, checked.

        Opt-in: ``master_state`` is unchanged and still ``dict[str, Any]``.
        Coverage is partial by design; see ``roombapy.types``.
        """
        state: Any = self._state.master_state.get("state", {})
        return cast("ReportedState", state.get("reported", {}))

    @property
    def connected(self) -> bool:
        """Whether a session is currently established."""
        return self._connected

    @property
    def current_state(self) -> State:
        """Derived mission state."""
        return self._state.current_state

    @property
    def co_ords(self) -> dict[str, Any]:
        """Last reported pose, in the threaded client's shape."""
        return self._state.co_ords

    @property
    def bin_full(self) -> bool:
        """Whether the bin last reported itself full."""
        return self._state.bin_full

    @property
    def cleanMissionStatus_phase(self) -> str:  # noqa: N802
        """Current mission phase, verbatim from the robot."""
        return self._state.cleanMissionStatus_phase

    @property
    def previous_cleanMissionStatus_phase(self) -> str:  # noqa: N802
        """Mission phase before the current one."""
        return self._state.previous_cleanMissionStatus_phase

    @property
    def error_code(self) -> ErrorCode | None:
        """Last reported error code."""
        return self._state.error_code

    @property
    def error_message(self) -> ErrorMessage | None:
        """Last reported error message."""
        return self._state.error_message

    # ------------------------------------------------------------------
    # subscriptions
    # ------------------------------------------------------------------

    def register_on_message_callback(
        self, callback: MessageCallback
    ) -> Unsubscribe:
        """Register a message callback; returns a detach handle."""
        self._on_message.append(callback)
        return _detacher(self._on_message, callback)

    def register_on_disconnect_callback(
        self, callback: ErrorCallback
    ) -> Unsubscribe:
        """Register a disconnect callback; returns a detach handle."""
        self._on_disconnect.append(callback)
        return _detacher(self._on_disconnect, callback)

    def register_on_connection_state_callback(
        self, callback: StateCallback
    ) -> Unsubscribe:
        """Register for connection-state changes; returns a detach handle.

        Fires on every transition, not only on loss, so a caller can mark an
        entity unavailable and available again without inferring the second
        half from the absence of the first.
        """
        self._on_state.append(callback)
        return _detacher(self._on_state, callback)

    async def watch(
        self, *, maxsize: int = 100
    ) -> AsyncIterator[RoombaMessage]:
        """Yield messages as they arrive.

        Each watcher gets its own queue, so a slow consumer cannot starve the
        others or stall delivery. When a watcher falls ``maxsize`` messages
        behind, its oldest message is dropped and the loss is logged — state
        is cumulative, so the newest message is always the more useful one.
        """
        queue: asyncio.Queue[RoombaMessage] = asyncio.Queue(maxsize=maxsize)
        self._watchers.add(queue)
        try:
            while True:
                get = asyncio.ensure_future(queue.get())
                closed = asyncio.ensure_future(self._closed_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {get, closed}, return_when=asyncio.FIRST_COMPLETED
                    )
                except BaseException:
                    get.cancel()
                    closed.cancel()
                    raise
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if get not in done:
                    return
                yield get.result()
        finally:
            self._watchers.discard(queue)

    def _forget_position_capabilities(self) -> None:
        """Drop what this connection learned about the robot.

        Both flags describe the robot as seen over one session: whether
        it publishes a pose, and whether it answered requests. A
        firmware update that changes either brings a reconnect with it,
        so neither verdict should outlive the connection that produced
        it.
        """
        self._rrtp.cancel_all()
        self._position_unsupported = False
        self._shadow_publishes_pose = False

    def _feed_position_watchers(self, pose: rrtp.RobotPosition) -> None:
        """Hand a position to everyone listening, whichever path found it."""
        for queue in self._position_watchers:
            _drop_oldest_if_full(queue)
            queue.put_nowait(pose)

    def _feed_watchers(self, message: RoombaMessage) -> None:
        for queue in self._watchers:
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                self.log.warning(
                    "Watcher for Roomba %s fell behind; dropped a message",
                    self.address,
                )
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(message)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Establish a session, or raise.

        Returns once the session is open and its subscription sent (see
        `_subscribe`). Losing the session afterwards is handled by
        the supervisor with backoff and does not surface here.

        Against an unreachable host this takes around 18 seconds: three
        attempts, each waiting out a TCP connect. Cancellation is clean, so
        a caller that needs a tighter bound — a config flow, say — can wrap
        this in ``asyncio.timeout`` and the client will tear itself down,
        including an attempt still waiting for the robot to answer.
        """
        if self._task is not None and not self._task.done():
            msg = (
                f"Already connected to Roomba at {self.address}. "
                f"Call disconnect() first if you need to reconnect."
            )
            raise RoombaError(msg)

        if self._task is not None:
            # The supervisor has ended on its own — the auth path returns
            # rather than retrying. Reconnecting is exactly what a caller
            # should do after re-provisioning the robot, so clear the stale
            # task instead of refusing. Retrieving the exception keeps
            # asyncio from warning that it was never consumed.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                self._task.exception()
            self._task = None
            self.auth_error = None
            self.client_error = None

        loop = asyncio.get_running_loop()
        self._closing = False
        self._closed_event = asyncio.Event()
        self._first_connect = loop.create_future()
        self._task = loop.create_task(self._supervise())

        try:
            await self._first_connect
        except BaseException:
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        """Tear the session down and stop reconnecting."""
        self._closing = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._connected = False
        # PENDING REQUESTS DIE WITH THE CONNECTION. A caller awaiting a
        # position when the client shuts down would otherwise sit on a
        # future nothing can ever resolve.
        self._forget_position_capabilities()
        self._closed_event.set()

        # Give callbacks already in flight a chance to finish. A consumer
        # persisting state from one would otherwise lose it on unload.
        pending = list(self._pending_callbacks)
        if pending:
            _finished, unfinished = await asyncio.wait(
                pending, timeout=CALLBACK_DRAIN_TIMEOUT
            )
            for stuck in unfinished:
                stuck.cancel()
            if unfinished:
                await asyncio.gather(*unfinished, return_exceptions=True)
                self.log.warning(
                    "%d Roomba callback(s) did not finish within %.0fs and "
                    "were cancelled",
                    len(unfinished),
                    CALLBACK_DRAIN_TIMEOUT,
                )

    async def __aenter__(self) -> Self:
        """Connect on entry."""
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Disconnect on exit."""
        await self.disconnect()

    # ------------------------------------------------------------------
    # supervisor
    # ------------------------------------------------------------------

    async def _subscribe(self, client: aiomqtt.Client) -> None:
        """Subscribe to the robot's topics without needing its SUBACK.

        Some firmware never answers SUBSCRIBE: 3.5.x on a Roomba 671, 675
        and 694 (#624). Those robots publish their state to a connected
        client regardless, which is all the subscription is for here.
        roombapy 1.x subscribed without waiting for the acknowledgement;
        2.x waited, gave up after aiomqtt's 10 s with "Operation timed
        out" and dropped a session that was working, then did the same on
        every reconnect.

        A robot that acknowledges does so within milliseconds, so the
        wait costs time only on the ones that never will. Anything else
        the subscription raises still ends the session. The bound is
        asyncio's, not aiomqtt's, so a timeout is told apart without
        reading an error message.
        """
        try:
            async with asyncio.timeout(SUBSCRIBE_ACK_TIMEOUT):
                await client.subscribe(self.topic, timeout=math.inf)
        except TimeoutError:
            self.log.debug(
                "Roomba %s did not acknowledge the subscription within %.0fs; "
                "carrying on without it",
                self.address,
                SUBSCRIBE_ACK_TIMEOUT,
            )

    async def _supervise(self) -> None:
        """Hold a session open, reconnecting with backoff when it drops."""
        backoff = RECONNECT_BACKOFF_MIN
        attempt = 0

        while not self._closing:
            try:
                async with _open_session(
                    aiomqtt.Client(
                        hostname=self.address,
                        port=self.port,
                        identifier=self.blid,
                        username=self.blid,
                        password=self.password,
                        tls_context=self._tls_context,
                        tls_insecure=True,
                    )
                ) as client:
                    self._client = client
                    await self._subscribe(client)
                    self._connected = True
                    self.client_error = None
                    self.auth_error = None
                    backoff = RECONNECT_BACKOFF_MIN
                    attempt = 0
                    self._resolve_first_connect(None)
                    await self._notify_state(connected=True, error=None)
                    self.log.info("Connected to Roomba %s", self.address)

                    async for message in client.messages:
                        self._handle_message(
                            str(message.topic), bytes(message.payload or b"")
                        )
            except asyncio.CancelledError:
                raise
            except aiomqtt.MqttError as err:
                attempt += 1
                error = self._classify(err, attempt)
                was_connected, self._connected = self._connected, False
                if was_connected:
                    await self._notify_state(connected=False, error=str(err))

                if isinstance(error, RoombaAuthError):
                    # Credentials do not fix themselves. Retrying here would
                    # hammer the robot forever, and on some brokers repeated
                    # bad logins are worth avoiding on their own.
                    self.auth_error = error
                    if not self._resolve_first_connect(error):
                        # Not .exception(): the traceback adds nothing to
                        # "the password is wrong", and this is a state the
                        # user must act on, not a defect to report.
                        self.log.error(  # noqa: TRY400
                            "Roomba %s rejected the credentials; not "
                            "retrying. Re-provision and reconnect.",
                            self.address,
                        )
                        await self._notify_auth_failure(
                            error, was_connected=was_connected
                        )
                    return

                if error is not None and self._resolve_first_connect(error):
                    return
                if was_connected:
                    # Only report a loss of something that existed. During
                    # the initial connect these attempts are retries, not
                    # disconnections, and a consumer would otherwise mark an
                    # entity unavailable that had never been available.
                    await self._notify_disconnect(str(err))
                self.log.warning(
                    "Roomba %s connection lost (%s), retrying in %.0fs",
                    self.address,
                    err,
                    backoff,
                )
            except Exception:
                # Anything that is not a transport error — a malformed
                # payload the state machine chokes on, a synchronous
                # callback that raises — would otherwise escape this task
                # and end it for good: no reconnect, no disconnect
                # callback, and the exception sitting unretrieved until
                # someone awaits the task. Treat it like a lost connection
                # and come back.
                was_connected, self._connected = self._connected, False
                self.log.exception(
                    "Unexpected error handling Roomba %s, reconnecting "
                    "in %.0fs",
                    self.address,
                    backoff,
                )
                if was_connected:
                    await self._notify_state(
                        connected=False, error="internal error"
                    )
                    await self._notify_disconnect("internal error")
            finally:
                self._connected = False
                # Same on an unexpected drop: the reply for anything
                # in flight was going to arrive on a socket that no
                # longer exists.
                self._forget_position_capabilities()
                self._client = None

            if self._closing:
                return
            await asyncio.sleep(
                backoff * (1 + random.random() * RECONNECT_BACKOFF_JITTER)  # noqa: S311
            )
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)

    def _classify(
        self, err: aiomqtt.MqttError, attempt: int
    ) -> RoombaConnectionError | None:
        """Turn a transport error into the exception connect() should raise."""
        text = str(err)
        self.client_error = text
        if self._is_auth_failure(err):
            return RoombaAuthError(
                f"Roomba at {self.address} rejected the credentials"
            )
        if attempt >= MAX_CONNECTION_RETRIES:
            return RoombaConnectionError(
                f"Unable to connect to Roomba at {self.address}: {text}"
            )
        return None

    @staticmethod
    def _is_auth_failure(err: aiomqtt.MqttError) -> bool:
        """Recognise a credential rejection from the broker's reason code.

        MQTT 3.1.1 answers CONNACK 4 (bad username or password) or 5 (not
        authorised); MQTT 5 answers 134 or 135. aiomqtt carries the code on
        ``MqttCodeError.rc``, which is checked first — the string fallback
        only covers transports that raise a bare ``MqttError``.
        """
        code = getattr(err, "rc", None)
        value = getattr(code, "value", code)
        if isinstance(value, int):
            return value in AUTH_FAILURE_CODES
        return "not authorized" in str(err).lower()

    def _resolve_first_connect(self, error: BaseException | None) -> bool:
        """Settle the future connect() is waiting on. True if it gave up."""
        future = self._first_connect
        if future is None or future.done():
            return False
        if error is None:
            future.set_result(None)
            return False
        future.set_exception(error)
        return True

    # ------------------------------------------------------------------
    # inbound
    # ------------------------------------------------------------------

    def _handle_message(self, topic: str, raw_payload: bytes) -> None:
        """Decode one payload, advance state, then fan out to callbacks."""
        if self.exclude and self.exclude in topic:
            return

        decoded = _decode_payload(raw_payload)
        if decoded is None:
            self.log.warning(
                "Got malformed message from %s: %r", self.address, raw_payload
            )
            return

        # A REPLY IS NOT STATE, and this has to come before apply().
        #
        # The rrtp response carries `reportType`, `reqId` and `data` at
        # the top level. dict_merge would file them alongside `state`,
        # where every consumer reading master_state would see them --
        # briefly, until the next shadow update, which is long enough to
        # be read as robot state.
        if topic == rrtp.RESPONSE_TOPIC:
            self._rrtp.resolve(decoded)
            return

        # A SHADOW POSE FEEDS THE SAME STREAM. A 900-series publishes
        # its position rather than answering for it, and a consumer
        # should not have to know which generation it has -- that is the
        # whole point of RobotPosition carrying `source`.
        # NOT gated on there being watchers: the flag has to be set
        # whether or not anyone is listening yet, or a stream opened
        # later starts a poller for a robot that has been publishing
        # all along.
        reported = (decoded.get("state") or {}).get("reported") or {}
        raw_pose = reported.get("pose")
        if isinstance(raw_pose, dict):
            pose = rrtp.pose_from_shadow(raw_pose)
            if pose is not None:
                self._shadow_publishes_pose = True
                # A poller that started before the first shadow message
                # has its answer now.
                if self._position_poller is not None:
                    self._position_poller.cancel()
                    self._position_poller = None
                self._feed_position_watchers(pose)

        self._state.apply(decoded)
        for waiter in self._state_waiters:
            waiter.set()

        # Periodically re-derive everything from the accumulated state, as the
        # threaded client does. Deltas only carry what changed, so some
        # derived values would otherwise never be revisited.
        now = time.monotonic()
        if now - self._last_full_update > self.update_seconds:
            self.log.debug("Republishing master_state %s", self.address)
            self._state.republish_all()
            self._last_full_update = now

        self._feed_watchers(decoded)

        for callback in list(self._on_message):
            self._dispatch(callback, decoded)

    async def _notify_state(
        self, *, connected: bool, error: str | None
    ) -> None:
        """Tell subscribers the connection state changed."""
        state: ConnectionState = "connected" if connected else "disconnected"
        for callback in list(self._on_state):
            self._dispatch_two(callback, state, error)

    def _dispatch_two(
        self, callback: Callable[..., Any], state: str, error: str | None
    ) -> None:
        """Two-argument variant of _dispatch, for state callbacks."""
        self._dispatch(lambda _ignored: callback(state, error), None)

    async def _notify_disconnect(self, error: str | None) -> None:
        for callback in list(self._on_disconnect):
            self._dispatch(callback, error)

    async def _notify_auth_failure(
        self, error: RoombaAuthError, *, was_connected: bool
    ) -> None:
        """Notify subscribers once for a terminal auth-failure teardown.

        ``was_connected`` reflects the state at the moment the failure was
        caught. If it was True, ``_supervise`` already sent the state
        change for this transition, so only the disconnect notice is new
        here. If it was False, nothing was connected to lose, so only the
        state change — the first notice of this failure — is sent.
        """
        if not was_connected:
            await self._notify_state(connected=False, error=str(error))
        if was_connected:
            await self._notify_disconnect(str(error))

    def _dispatch(self, callback: Callable[..., Any], payload: Any) -> None:
        """Run a callback on the event loop.

        An ``async def`` callback is dispatched as a task, so it yields at its
        await points and the read loop carries on. A synchronous one runs
        inline, because wrapping it in a task would change nothing: it never
        yields, so it blocks the loop either way. Isolating it would need an
        executor, which would break the guarantee that callbacks run on the
        loop.
        """
        try:
            result = callback(payload)
        except Exception:
            self.log.exception("Error in Roomba callback")
            return
        if inspect.isawaitable(result):
            task = asyncio.get_running_loop().create_task(
                _guard(result, self.log)
            )
            # Keep a reference so the task is not garbage collected.
            self._pending_callbacks.add(task)
            task.add_done_callback(self._pending_callbacks.discard)

    # ------------------------------------------------------------------
    # outbound
    # ------------------------------------------------------------------

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> None:
        """Send a command to the Roomba.

        Raises ``RoombaScopeError`` if ``params`` carries a ``regions`` key
        that is null or empty. Such a payload does not mean "no rooms" to the
        robot, it means "every room" — see ``REGION_SCOPED_COMMANDS``.
        """
        _check_region_scope(command, params)
        roomba_command: dict[str, Any] = {
            "command": command,
            "time": int(datetime.timestamp(datetime.now())),
            "initiator": "localApp",
        }
        roomba_command.update(params or {})
        payload = orjson.dumps(
            roomba_command, option=orjson.OPT_NON_STR_KEYS
        ).decode("utf-8")
        await self._publish("cmd", payload)

    @staticmethod
    def _coerce(setting: RobotPreference) -> RobotPreference:
        """Turn the strings "true"/"false" into booleans, case-insensitively.

        Callers have passed str(True) here for years.

        The return type does NOT need `| bool`. `bool` is a subclass of
        `int`, so it is already inside `RobotPreference`; spelling it
        out reads as though it were not, which is the opposite of what
        it does.
        """
        if isinstance(setting, str):
            if setting.lower() == "true":
                return True
            if setting.lower() == "false":
                return False
        return setting

    async def set_preference(
        self, preference: str, setting: RobotPreference
    ) -> None:
        """Set a single preference on the Roomba.

        NOT EVERY PREFERENCE CAN BE SET ON ITS OWN. Some are read by one
        firmware handler that needs its whole group present and ignores
        the message otherwise -- see set_preferences(), which is the
        right call for those.
        """
        await self.set_preferences({preference: setting})

    async def set_preferences(
        self, preferences: Mapping[str, RobotPreference]
    ) -> None:
        """Set several preferences in a SINGLE delta message.

        WHY THIS EXISTS RATHER THAN CALLING set_preference() TWICE.
        Several settings are grouped in the firmware: one handler reads
        every key of the group, and the value reads only happen once all
        of them have been found. A message carrying half a group takes
        an early exit -- no error, no echo, no disconnect, nothing on
        the wire at all. Sent one at a time, those settings do nothing.

        MEASURED ON THE WIRE, not inferred. A field series on an i3
        flipped and restored each key with every send confirmed: single
        keys produced nothing at all -- no error, no echo, no
        disconnect -- while the pair came back in 0.65 s. dorita980,
        the oldest client for these robots, has never sent them any
        other way and offers no single-key setter for them.

        Firmware analysis found handlers that read both keys together
        and resolve them to one three-state value (lewis:
        `ctv_common_get_num_passes_flags`; ruby:
        `ctv_common_get_pass_preference`). Those sit on the command
        callback path rather than provably on the delta path, so they
        show the grouping is real for these keys without proving it is
        what rejects a half-written delta. The measurement is the
        evidence; the handlers explain it.

        The two known groups::

            {"noAutoPasses": ..., "twoPass": ...}     cleaning passes
            {"carpetBoost": ..., "vacHigh": ...}      suction mode

        Both resolve to one three-state value, which is why half a group
        has nothing to resolve. Others may exist; grouping is not
        visible in the shadow, and these two were found by trying
        combinations rather than by reading a specification.

        Preferences that are NOT grouped -- `binPause` has its own
        handler, for instance -- work either way, and set_preference()
        stays the natural call for them.
        """
        payload = orjson.dumps(
            {"state": {k: self._coerce(v) for k, v in preferences.items()}}
        ).decode("utf-8")
        await self._publish("delta", payload)

    @property
    def schedule(self) -> RobotSchedule | None:
        """The robot's reported cleaning schedule in typed form.

        Returns ``None`` when the robot has reported neither schedule
        field nor a known schedule capability.
        """
        return RobotSchedule.from_reported(self.reported)

    async def set_schedule(
        self,
        schedule: RobotSchedule,
        *,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> RobotSchedule:
        """Write a complete schedule and wait for the robot to report it.

        The write is serialized with other schedule edits on this client.
        Raises ``RoombaScheduleError`` when the robot does not confirm the
        write before ``timeout`` seconds.
        """
        async with self._schedule_lock:
            return await self._write_schedule(schedule, timeout=timeout)

    async def create_schedule_entry(
        self,
        entry: ScheduleEntry,
        *,
        replace: bool = False,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> RobotSchedule:
        """Create one schedule entry and wait for the robot's report."""
        async with self._schedule_lock:
            schedule = self._require_schedule()
            updated = schedule.create_entry(entry, replace=replace)
            return await self._write_schedule(updated, timeout=timeout)

    async def update_schedule_entry(
        self,
        entry: ScheduleEntry,
        updated: ScheduleEntry,
        *,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> RobotSchedule:
        """Update one schedule entry and wait for the robot's report.

        The entry must still match exactly one entry in the fresh report.
        """
        async with self._schedule_lock:
            schedule = self._require_schedule()
            next_schedule = schedule.update_entry(entry, updated)
            return await self._write_schedule(next_schedule, timeout=timeout)

    async def delete_schedule_entry(
        self,
        entry: ScheduleEntry,
        *,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> RobotSchedule:
        """Delete one schedule entry and wait for the robot's report.

        The entry must still match exactly one entry in the fresh report.
        """
        async with self._schedule_lock:
            schedule = self._require_schedule()
            next_schedule = schedule.delete_entry(entry)
            return await self._write_schedule(next_schedule, timeout=timeout)

    async def set_schedule_entry_enabled(
        self,
        entry: ScheduleEntry,
        *,
        enabled: bool,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> RobotSchedule:
        """Enable or disable one schedule entry and wait for the report.

        The entry must still match exactly one entry in the fresh report.
        """
        async with self._schedule_lock:
            schedule = self._require_schedule()
            next_schedule = schedule.set_entry_enabled(entry, enabled=enabled)
            return await self._write_schedule(next_schedule, timeout=timeout)

    def _require_schedule(self) -> RobotSchedule:
        schedule = self.schedule
        if schedule is None:
            msg = f"Robot at {self.address} does not report a schedule"
            raise RoombaScheduleError(msg)
        return schedule

    async def _write_schedule(
        self,
        schedule: RobotSchedule,
        *,
        timeout: float,  # noqa: ASYNC109
    ) -> RobotSchedule:
        current = self.schedule
        if current is not None and current.format is not schedule.format:
            msg = (
                f"Robot at {self.address} reports {current.key}, "
                f"not {schedule.key}"
            )
            raise ScheduleFormatError(msg)
        key = schedule.key
        payload = orjson.dumps(
            {"state": {key: schedule.to_wire_value()}}
        ).decode("utf-8")
        waiter = asyncio.Event()
        self._state_waiters.add(waiter)
        try:
            await self._publish("delta", payload)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                reported = self.schedule
                if reported is not None and reported == schedule:
                    return reported
                remaining = deadline - loop.time()
                if remaining <= 0:
                    msg = (
                        f"Robot at {self.address} did not confirm the "
                        f"{key} write within {timeout:g}s"
                    )
                    raise RoombaScheduleError(msg)
                waiter.clear()
                reported = self.schedule
                if reported is not None and reported == schedule:
                    return reported
                try:
                    await asyncio.wait_for(waiter.wait(), remaining)
                except TimeoutError as err:
                    msg = (
                        f"Robot at {self.address} did not confirm the "
                        f"{key} write within {timeout:g}s"
                    )
                    raise RoombaScheduleError(msg) from err
        finally:
            self._state_waiters.discard(waiter)

    async def get_position(
        self,
        *,
        # A ROBOT-SHAPED DEADLINE, not a caller-shaped one. Silence here
        # means the generation does not implement the request, so the
        # value is protocol knowledge rather than caller preference --
        # same reasoning as discovery's timeouts.
        timeout: float = 5.0,  # noqa: ASYNC109
    ) -> rrtp.RobotPosition | None:
        """Ask the robot where it is.

        Returns None when the robot answered but has no fix -- a real
        state, not a failure. Raises TimeoutError when nothing comes
        back, which on this protocol means the robot does not implement
        the request rather than that it was busy: field captures show
        100 of 100 answered at 2 Hz on a moving robot.

        DO NOT gate this on `cap.pose`. Neither the firmware nor the
        vendor app ever compares that value; lewis hard-codes it to 2.
        Support is established by asking and handling silence.
        """
        # THE SHADOW FIRST, if there is one. A 900-series publishes its
        # position and never answers a request -- asking anyway would
        # hand the caller a TimeoutError for data already in hand.
        #
        # `watch_position()` gets this right by listening before it
        # polls; a single call has no such window, so it reads what has
        # already arrived.
        reported = self.master_state.get("state", {}).get("reported", {})
        raw_pose = reported.get("pose")
        if isinstance(raw_pose, dict):
            pose = rrtp.pose_from_shadow(raw_pose)
            if pose is not None:
                return pose

        req_id, future = self._rrtp.new_request()
        payload = orjson.dumps(rrtp.build_request(req_id)).decode("utf-8")
        try:
            await self._publish(rrtp.REQUEST_TOPIC, payload)
            async with asyncio.timeout(timeout):
                return await future
        except BaseException:
            # EVERY failure, not just timeout and cancellation. A
            # `_publish` that raises -- not connected, broker gone --
            # would otherwise leave the request in `_pending` for the
            # lifetime of the client, and a poller retrying once a
            # second would accumulate them.
            self._rrtp.abandon(req_id)
            raise

    async def watch_position(
        self,
        *,
        interval: float = _DEFAULT_POSITION_INTERVAL,
        timeout: float = 5.0,  # noqa: ASYNC109
        maxsize: int = 10,
    ) -> AsyncIterator[rrtp.RobotPosition]:
        """Yield the robot's position for as long as anyone is listening.

        THE INTERVAL BELONGS HERE, not to the caller. The robot accepts
        one local connection, and two callers running their own loops
        would double the load without either noticing. One poller feeds
        every watcher, and the last one to leave stops it.

        The default is 1 Hz. 2 Hz was verified -- 100 of 100 requests
        answered on a moving i7+ -- but that was a stress test rather
        than a recommendation, and a 77-minute mission at that rate is
        roughly 9,200 requests against 4,600 at 1 Hz.

        At 1 Hz the spacing works out around 125 mm between points,
        comparable to the 132 mm a 900-series publishes unprompted. Ask
        for 0.5 if you want the denser trail and have decided the
        traffic is worth it.

        NOT measured across a whole mission at any rate. The longest
        verified run was fifty seconds.

        Poses with no fix are skipped rather than yielded as None: a
        stream of positions should carry positions, and a Braava jet m6
        produced nothing else for a whole run.

        Raises RrtpUnsupportedError after repeated silence, so a
        consumer finds out rather than watching an empty map.
        """
        if interval < _MIN_POSITION_INTERVAL:
            msg = (
                f"interval {interval}s is below the {_MIN_POSITION_INTERVAL}s "
                f"floor; no robot has been tested faster than 2 Hz"
            )
            raise ValueError(msg)

        if self._position_unsupported:
            # ASKED AND ANSWERED. Without this, a dashboard opening and
            # closing a map view would spend three requests and a grace
            # period each time, against a robot already known not to
            # answer.
            msg = (
                f"{self.address} did not answer position requests "
                f"earlier in this connection"
            )
            raise rrtp.RrtpUnsupportedError(msg)

        queue: asyncio.Queue[rrtp.RobotPosition] = asyncio.Queue(
            maxsize=maxsize
        )
        self._position_watchers[queue] = interval
        # THE FASTEST REQUEST WINS. One poller serves every watcher, so
        # a second caller asking for a shorter interval would otherwise
        # be silently given the first caller's slower one -- and would
        # see a sparser trail than it asked for with nothing to explain
        # why.
        #
        # Restarting is cheap: the existing watchers keep their queues,
        # and the new poller feeds all of them.
        wanted = min(self._position_watchers.values())
        faster = wanted < self._position_interval
        self._position_interval = wanted
        stale = self._position_poller is None or self._position_poller.done()
        if stale or faster:
            if self._position_poller is not None:
                self._position_poller.cancel()
            self._position_poller = asyncio.ensure_future(
                self._run_position_poller(timeout)
            )
        try:
            async for pose in self._drain_positions(queue, timeout):
                yield pose
        finally:
            self._position_watchers.pop(queue, None)
            if not self._position_watchers:
                if self._position_poller is not None:
                    # AWAITED, NOT JUST CANCELLED. `cancel()` only
                    # requests it; the task stays pending until the
                    # loop gets round to it, so a caller that closes a
                    # stream and then tears down its event loop leaves
                    # a task behind.
                    #
                    # Five tests had to clean this up by hand, which is
                    # the library asking its callers to finish a job it
                    # started.
                    poller, self._position_poller = (
                        self._position_poller,
                        None,
                    )
                    poller.cancel()
                    with contextlib.suppress(
                        asyncio.CancelledError, Exception
                    ):
                        await poller
                # Reset, or the next stream inherits a rate nobody asked
                # for from a caller that has long gone.
                self._position_interval = float("inf")
            else:
                # A FAST WATCHER LEAVING SHOULD SLOW THE POLLER BACK
                # DOWN. Otherwise one caller asking for 0.5 s leaves
                # everyone else paying for that rate after it has gone.
                self._position_interval = min(self._position_watchers.values())

    def _restart_poller(
        self,
        stale: asyncio.Task[None],
        timeout: float,
    ) -> None:
        """Start a replacement poller, unless another watcher already did.

        TWO WATCHERS WAKE ON THE SAME DEAD POLLER. Both would assign to
        `_position_poller`, the second overwriting the first -- whose
        task keeps running unreferenced. That is two pollers asking the
        same robot twice as often, which is the exact thing one shared
        poller exists to prevent.

        Comparing against the task the caller saw makes the second
        caller a no-op.
        """
        if self._position_poller is not stale:
            return
        self._position_poller = asyncio.ensure_future(
            self._run_position_poller(timeout)
        )

    def _poller_ended_recoverably(self, poller: asyncio.Task[None]) -> bool:
        """Decide whether the stream carries on after the poller stopped.

        Two ways a poller ends without anything being wrong: the robot
        turned out to publish, so the shadow feeds the stream instead;
        or the connection dropped and `_supervise` is rebuilding it.

        Returning True for the second is what keeps a reconnect from
        looking like a completed mission.
        """
        if not poller.cancelled():
            poller.result()  # re-raises whatever it hit
        if self._shadow_publishes_pose:
            return True
        return self._connected or not self._closed_event.is_set()

    async def _drain_positions(
        self,
        queue: asyncio.Queue[rrtp.RobotPosition],
        timeout: float,  # noqa: ASYNC109
    ) -> AsyncIterator[rrtp.RobotPosition]:
        """Yield from the queue while watching the poller for failures.

        Split out of `watch_position` so the setup and the loop can be
        read separately; the cleanup stays with the caller.
        """
        while True:
            # RACE THE POLLER, do not just wait on the queue.
            #
            # A bare `await queue.get()` hangs forever when the
            # poller raises: the exception dies inside the task and
            # the consumer waits for a position that will never
            # come. RrtpUnsupportedError exists precisely so a
            # consumer finds out, and swallowing it here would
            # defeat the whole point.
            poller = self._position_poller
            if poller is None or poller.done():
                if poller is None or not self._poller_ended_recoverably(
                    poller
                ):
                    return
                if self._shadow_publishes_pose:
                    yield await queue.get()
                    continue
                self._restart_poller(poller, timeout)
                continue
            getter = asyncio.ensure_future(queue.get())
            try:
                done, _pending = await asyncio.wait(
                    {getter, poller},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except BaseException:
                # THE GETTER OUTLIVES A CANCELLED CONSUMER OTHERWISE.
                # `asyncio.wait` does not cancel what it was waiting
                # on, so a consumer cancelled mid-await leaves a
                # queue.get() pending on the event loop forever.
                getter.cancel()
                raise
            if getter in done:
                yield getter.result()
                continue
            getter.cancel()
            # SAME DECISION AS ABOVE. This branch used to return
            # unconditionally, so a reconnect ended the stream here even
            # after the other path learned not to.
            if not self._poller_ended_recoverably(poller):
                return
            if not self._shadow_publishes_pose:
                self._restart_poller(poller, timeout)

    async def _run_position_poller(
        self,
        timeout: float,  # noqa: ASYNC109
    ) -> None:
        """Ask repeatedly, feed every watcher, stop when nobody listens."""
        # LISTEN BEFORE ASKING. A 900-series publishes its position, and
        # `_handle_message` already feeds those into the same stream --
        # so polling one would add traffic for data arriving for free,
        # and would then raise RrtpUnsupportedError and kill a stream
        # that was working.
        #
        # Waiting decides on what ARRIVES rather than on `cap.pose`,
        # which is a compile-time constant on lewis and has never been
        # compared against anything by either the firmware or the app.
        # A robot that publishes does so within a second or two; this
        # costs one delayed first point per stream.
        await asyncio.sleep(_SHADOW_GRACE)
        if self._shadow_publishes_pose:
            return

        misses = 0
        while self._position_watchers:
            try:
                pose = await self.get_position(timeout=timeout)
            except TimeoutError:
                misses += 1
                # THREE SILENT REQUESTS ARE NOT A HICCUP. Across 100
                # consecutive requests on a moving robot there was not
                # one miss -- a robot answers or it never does.
                #
                # Without this the stream would poll a generation that
                # cannot answer every half second until the mission ends.
                if misses >= _UNSUPPORTED_AFTER:
                    self._position_unsupported = True
                    for queue in self._position_watchers:
                        _drop_oldest_if_full(queue)
                    msg = (
                        f"{self.address} did not answer "
                        f"{_UNSUPPORTED_AFTER} position requests; this "
                        f"robot does not implement rrtp position"
                    )
                    raise rrtp.RrtpUnsupportedError(msg) from None
                continue
            else:
                misses = 0
            if pose is not None:
                self._feed_position_watchers(pose)
            # Re-read each pass: a watcher joining or leaving changes
            # the shared rate, and the poller should follow rather than
            # keep the value it was started with.
            await asyncio.sleep(self._position_interval)

    async def _publish(self, topic: str, payload: str) -> None:
        client = self._client
        if client is None or not self._connected:
            msg = f"Not connected to Roomba at {self.address}"
            raise RoombaConnectionError(msg)
        self.log.debug("Publishing to %s: %s", topic, payload)
        try:
            await client.publish(topic, payload)
        except aiomqtt.MqttError as err:
            # The check above is only a pre-check: the session can drop
            # between it and the publish. Without this, aiomqtt's own
            # exception type escapes a caller who was told to catch
            # RoombaError, and arrives as an unhandled error instead.
            msg = f"Failed to send to Roomba at {self.address}: {err}"
            raise RoombaConnectionError(msg) from err


# Connect attempts a caller stopped waiting for, until each is closed.
_ABANDONED: set[asyncio.Future[Any]] = set()


@contextlib.asynccontextmanager
async def _open_session(
    client: aiomqtt.Client,
) -> AsyncIterator[aiomqtt.Client]:
    """Enter ``client`` without leaving a socket behind when that fails.

    aiomqtt does not close paho's socket when ``__aenter__`` fails: on its
    own CONNACK timeout it raises with the socket still open, and a
    cancellation leaves the connect running in an executor thread, which
    opens the socket after the caller has gone. Nothing reads from that
    socket again, yet paho keeps it alive, and if the CONNACK arrives late
    the session stays up for good.

    A robot accepts one local client at a time. Every abandoned attempt
    therefore held the slot the next attempt needed: one slow answer, or a
    config flow giving up, kept the robot locked out for at least a
    keepalive period, and for good once a late CONNACK arrived.

    A cancelled caller returns at once; the attempt it leaves runs on and
    is closed when it finishes, which aiomqtt's own timeout bounds.
    """
    entering = asyncio.ensure_future(client.__aenter__())
    try:
        # wait(), not shield(): a cancelled caller must not cancel the
        # attempt, and shield() would log the attempt's own timeout.
        await asyncio.wait({entering})
    except asyncio.CancelledError:
        # The loop holds tasks weakly; keep the attempt alive until closed.
        _ABANDONED.add(entering)
        entering.add_done_callback(lambda done: _close_abandoned(client, done))
        raise
    try:
        entering.result()
    except BaseException:
        _close_socket(client)
        raise
    try:
        yield client
    finally:
        await client.__aexit__(None, None, None)


def _close_abandoned(
    client: aiomqtt.Client, entering: asyncio.Future[Any]
) -> None:
    """Close an attempt its caller stopped waiting for.

    Its outcome is retrieved first: nobody else will, and asyncio would
    otherwise log a timeout nobody asked about as never retrieved.
    """
    _ABANDONED.discard(entering)
    if not entering.cancelled():
        entering.exception()
    _close_socket(client)


def _close_socket(client: aiomqtt.Client) -> None:
    """Close the socket of a client whose session will never be used.

    Called once the enter has finished one way or the other. Reaching into
    paho is the only way: aiomqtt offers no close for a client that never
    entered, and its ``__aexit__`` waits for a DISCONNECT acknowledgement a
    broker that never answered CONNACK will not send. ``_sock_close`` also
    runs aiomqtt's socket-close hook, so the reader and the keepalive task
    go with the socket.
    """
    with contextlib.suppress(Exception):
        client._client._sock_close()  # noqa: SLF001


def _check_region_scope(command: str, params: dict[str, Any] | None) -> None:
    """Refuse a room-scoped command whose region list would vanish.

    The robot omits an absent or empty ``regions`` key and falls back to
    cleaning everything. A caller that built an empty list — no rooms
    selected, a filter that matched nothing, a lookup that failed — almost
    certainly did not mean that, and there is no way to tell afterwards.
    """
    if params is None or "regions" not in params:
        return
    if command not in REGION_SCOPED_COMMANDS:
        return
    regions = params["regions"]
    if regions:
        return
    msg = (
        f"{command!r} carries an empty 'regions' list. The robot omits the "
        f"key and cleans the whole house. Pass a non-empty list of "
        f"{{'rid'|'region_id', 'type'}} elements, or drop the key entirely "
        f"if a whole-house run is what you want."
    )
    raise RoombaScopeError(msg)


def _detacher(
    registry: list[Any], callback: Callable[..., Any]
) -> Unsubscribe:
    """Build an unsubscribe handle that is safe to call more than once.

    These end up in ``finally`` blocks and teardown paths, where raising
    ``ValueError`` because the callback was already removed turns tidy-up
    into a second failure.
    """

    def detach() -> None:
        with contextlib.suppress(ValueError):
            registry.remove(callback)

    return detach


async def _guard(awaitable: Awaitable[Any], log: logging.Logger) -> None:
    try:
        await awaitable
    except Exception:
        log.exception("Error in Roomba callback")


def _drop_oldest_if_full(queue: asyncio.Queue[Any]) -> None:
    """Make room in a full queue, oldest first.

    Same policy as watch(): a slow consumer loses the stalest position
    rather than stalling the poller for everyone else.
    """
    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()


def _decode_payload(raw_payload: bytes) -> RoombaMessage | None:
    try:
        message = orjson.loads(raw_payload.decode())
    except (UnicodeDecodeError, orjson.JSONDecodeError):
        return None
    if not isinstance(message, dict):
        return None
    return message
