"""ConnectRetryMiddleware: a request that never reached Telegram is sent again.

aiogram never repeats a failed request, so when a handler's reply fails the
update is dropped and the user gets no answer. Only a failure to connect (TCP
or the TLS handshake: aiohttp's ClientConnectorError) proves that nothing was
sent. Any other network error may have reached Telegram, and repeating it could
deliver a message twice.
"""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates, SendMessage
from aiogram.methods.base import TelegramMethod, TelegramType
from aiohttp import ClientConnectorError, ServerDisconnectedError

from app.bot.middlewares.connect_retry import ConnectRetryMiddleware

NO_WAIT = (0.0, 0.0, 0.0)


def _send() -> SendMessage:
    return SendMessage(chat_id=1, text="hi")


def _connect_failed(method: TelegramMethod[Any], *, chained: bool = False) -> TelegramNetworkError:
    """What aiogram raises when the connection to Telegram could not be opened.

    Current aiogram keeps the aiohttp error on `.original` and raises `from None`;
    older releases chained it as `__cause__`. Both must count.
    """
    key = SimpleNamespace(host="api.telegram.org", port=443, ssl=True)
    cause = ClientConnectorError(key, ConnectionResetError(104, "Connection reset by peer"))
    err = TelegramNetworkError(method=method, message=f"ClientConnectorError: {cause}")
    if chained:
        err.__cause__ = cause
    else:
        err.original = cause
    return err


async def test_retries_a_request_whose_connection_failed() -> None:
    method = _send()
    make_request = AsyncMock(side_effect=[_connect_failed(method), "sent"])

    result = await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert result == "sent"
    assert make_request.await_count == 2


async def test_connect_failure_chained_as_cause_counts_too() -> None:
    method = _send()
    make_request = AsyncMock(side_effect=[_connect_failed(method, chained=True), "sent"])

    result = await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert result == "sent"


async def test_gives_up_after_the_last_retry() -> None:
    method = _send()
    make_request = AsyncMock(side_effect=[_connect_failed(method) for _ in range(len(NO_WAIT) + 1)])

    with pytest.raises(TelegramNetworkError):
        await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert make_request.await_count == len(NO_WAIT) + 1


async def test_does_not_retry_a_timeout() -> None:
    # The request may have reached Telegram: sending it again could double a message.
    method = _send()
    make_request = AsyncMock(
        side_effect=TelegramNetworkError(method=method, message="Request timeout error")
    )

    with pytest.raises(TelegramNetworkError):
        await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert make_request.await_count == 1


async def test_does_not_retry_a_connection_dropped_mid_request() -> None:
    method = _send()
    err = TelegramNetworkError(
        method=method, message="ServerDisconnectedError: Server disconnected"
    )
    err.original = ServerDisconnectedError()
    make_request = AsyncMock(side_effect=err)

    with pytest.raises(TelegramNetworkError):
        await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert make_request.await_count == 1


async def test_leaves_get_updates_to_the_polling_loop() -> None:
    # Polling reconnects by itself, with its own backoff and log lines.
    method = GetUpdates()
    make_request = AsyncMock(side_effect=_connect_failed(method))

    with pytest.raises(TelegramNetworkError):
        await ConnectRetryMiddleware(NO_WAIT)(make_request, AsyncMock(), method)

    assert make_request.await_count == 1


# Against aiogram's real aiohttp session, so an aiogram upgrade that changes how
# it reports a failed connection breaks a test instead of silently ending retries.


class _CountingMiddleware(BaseRequestMiddleware):
    """Registered inside the retry: counts the requests that go to the network."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Any,
        method: TelegramMethod[TelegramType],
    ) -> Any:
        self.calls += 1
        return await make_request(bot, method)


def _bot(port: int) -> tuple[Bot, _CountingMiddleware]:
    session = AiohttpSession(api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}"))
    bot = Bot(token="123:fake-token", session=session)
    counter = _CountingMiddleware()
    bot.session.middleware(ConnectRetryMiddleware(NO_WAIT))
    bot.session.middleware(counter)
    return bot, counter


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


async def test_real_session_retries_a_refused_connection() -> None:
    bot, counter = _bot(_closed_port())
    try:
        with pytest.raises(TelegramNetworkError):
            await bot.get_me()
    finally:
        await bot.session.close()

    assert counter.calls == len(NO_WAIT) + 1


async def test_real_session_does_not_retry_once_the_request_was_sent() -> None:
    connections = 0

    async def drop_after_request(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal connections
        connections += 1
        await reader.read(65536)
        writer.transport.abort()

    server = await asyncio.start_server(drop_after_request, "127.0.0.1", 0)
    bot, counter = _bot(server.sockets[0].getsockname()[1])
    try:
        with pytest.raises(TelegramNetworkError):
            await bot.get_me()
    finally:
        await bot.session.close()
        server.close()
        await server.wait_closed()

    assert counter.calls == 1
    assert connections == 1
