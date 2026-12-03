"""Send a Telegram request again when its connection could not be opened.

aiogram never repeats a failed request: a handler whose reply fails loses the
update, and the user gets no answer. A failure to connect (TCP or the TLS
handshake: aiohttp's ClientConnectorError) means nothing reached Telegram, so
sending again cannot deliver a message twice. Every other network error may
have reached Telegram (a timeout, a connection dropped mid-request) and is
raised as before. getUpdates is left to the polling loop, which reconnects on
its own.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods.base import TelegramMethod, TelegramType
from aiohttp import ClientConnectorError

log = structlog.get_logger(__name__)

# The pause before each retry: three retries, 3.5 s at most.
DEFAULT_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0)


def _never_connected(exc: TelegramNetworkError) -> bool:
    # aiogram keeps the aiohttp error on `.original` and raises `from None`, as
    # its text can hold the token; older releases chained it as __cause__.
    cause = getattr(exc, "original", None) or exc.__cause__
    return isinstance(cause, ClientConnectorError)


class ConnectRetryMiddleware(BaseRequestMiddleware):
    def __init__(self, delays: tuple[float, ...] = DEFAULT_DELAYS) -> None:
        self._delays = delays

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Any,
        method: TelegramMethod[TelegramType],
    ) -> Any:
        if method.__api_method__ == "getUpdates":
            return await make_request(bot, method)
        for attempt, delay in enumerate(self._delays, start=1):
            try:
                return await make_request(bot, method)
            except TelegramNetworkError as exc:
                if not _never_connected(exc):
                    raise
                log.warning("telegram_connect_retry", method=type(method).__name__, attempt=attempt)
            await asyncio.sleep(delay)
        return await make_request(bot, method)
