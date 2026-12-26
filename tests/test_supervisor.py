"""Reconnect ownership, as agreed in the review of the design."""

import asyncio
import contextlib
import logging
import socket
import struct
from collections.abc import AsyncIterator
from typing import Self

import pytest
import pytest_asyncio
from roombapy.roomba import RoombaClient, TransportOptions

from tests.conftest import ROOMBA_HOST, ROOMBA_PASSWORD, ROOMBA_USERNAME


async def _drop_session(client: RoombaClient) -> None:
    """Tear the transport out from under the supervisor."""
    transport = client._client
    assert transport is not None
    await transport.__aexit__(None, None, None)


@pytest_asyncio.fixture
async def client() -> AsyncIterator[RoombaClient]:
    """Yield a connected client, torn down afterwards."""
    instance = RoombaClient(
        address=ROOMBA_HOST, blid=ROOMBA_USERNAME, password=ROOMBA_PASSWORD
    )
    await instance.connect()
    yield instance
    await instance.disconnect()


@pytest.mark.asyncio
async def test_auth_failure_after_connect_does_not_retry() -> None:
    """A rejected credential is not transient; retrying would never end.

    The guard on the first connect is not enough: a robot that is
    re-provisioned mid-session rejects the old password on the next
    reconnect, and before this the supervisor backed off and tried forever.
    """
    client = RoombaClient(ROOMBA_HOST, ROOMBA_USERNAME, ROOMBA_PASSWORD)
    await client.connect()

    # Rotate the credential the way a re-provisioned robot would, then drop
    # the session so the supervisor reconnects with the stale password.
    client.password = "wrong"
    await _drop_session(client)

    async with asyncio.timeout(15):
        while client.auth_error is None:
            await asyncio.sleep(0.1)

    assert not client.connected
    # Give the supervisor time to loop again if it were going to.
    await asyncio.sleep(3)
    assert not client.connected
    assert client._task is None or client._task.done()

    await client.disconnect()


@pytest.mark.asyncio
async def test_connection_state_callback_reports_both_directions(
    client: RoombaClient,
) -> None:
    """A caller marking an entity unavailable needs both transitions."""
    seen: list[tuple[str, str | None]] = []
    client.register_on_connection_state_callback(
        lambda state, error: seen.append((state, error))
    )

    await _drop_session(client)

    async with asyncio.timeout(20):
        while [s for s, _ in seen] != ["disconnected", "connected"]:
            await asyncio.sleep(0.1)

    assert seen[0][0] == "disconnected"
    assert seen[0][1] is not None
    assert seen[1] == ("connected", None)


@pytest.mark.asyncio
async def test_state_callback_unsubscribes(client: RoombaClient) -> None:
    """The detach handle works here too."""
    seen: list[str] = []
    unsubscribe = client.register_on_connection_state_callback(
        lambda state, _error: seen.append(state)
    )
    unsubscribe()

    await _drop_session(client)
    await asyncio.sleep(3)

    assert seen == []


class _ResettingProxy:
    """Passes a session through to the broker until told to reset it."""

    def __init__(self) -> None:
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, ROOMBA_HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.append(writer)
        broker_reader, broker_writer = await asyncio.open_connection(
            ROOMBA_HOST, 8883
        )
        await asyncio.gather(
            self._pump(reader, broker_writer),
            self._pump(broker_reader, writer),
        )

    @staticmethod
    async def _pump(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(4096):
                writer.write(data)
                await writer.drain()
        writer.close()

    def reset(self) -> None:
        """Close the robot's side with a TCP reset rather than a FIN."""
        for writer in self._writers:
            writer.get_extra_info("socket").setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            writer.transport.abort()
        self._writers.clear()


@pytest.mark.asyncio
async def test_a_reset_connection_is_a_warning_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A robot changing access points resets the session and comes back.

    paho logged that as an error although the supervisor deals with it and
    logs its own warning. Python 3.12 may read the reset as an ordinary end
    of the stream, which paho never logged; 3.13 and later report it.
    """
    async with _ResettingProxy() as proxy:
        client = RoombaClient(
            ROOMBA_HOST,
            ROOMBA_USERNAME,
            ROOMBA_PASSWORD,
            transport=TransportOptions(port=proxy.port),
        )
        seen: list[str] = []
        client.register_on_connection_state_callback(
            lambda state, _error: seen.append(state)
        )
        await client.connect()

        proxy.reset()
        async with asyncio.timeout(20):
            while seen != ["connected", "disconnected", "connected"]:
                await asyncio.sleep(0.1)
        await client.disconnect()

    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in problems] == [logging.WARNING]
    assert "connection lost" in problems[0].getMessage()


def test_only_the_lost_socket_is_demoted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cause of a drop stays at debug; other errors stay errors."""
    caplog.set_level(logging.DEBUG, logger="roombapy.roomba")
    paho_logger = logging.getLogger("roombapy.mqtt")

    paho_logger.error("failed to receive on socket: %s", "reset by peer")
    paho_logger.error("Caught exception in on_message: %s", "boom")

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.DEBUG, "failed to receive on socket: reset by peer"),
        (logging.ERROR, "Caught exception in on_message: boom"),
    ]
