"""Stop foreground work when the client closes the HTTP connection."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from starlette.requests import Request

from ..errors import ClientDisconnected

_T = TypeVar("_T")


async def _cancel_on_disconnect(request: Request, operation: asyncio.Future[_T]) -> None:
    # The route has already consumed and validated the request body.
    while (await request.receive())["type"] != "http.disconnect":
        pass
    operation.cancel()


async def while_connected(request: Request, work: Awaitable[_T]) -> _T:
    operation = asyncio.ensure_future(work)
    watcher = asyncio.create_task(_cancel_on_disconnect(request, operation))
    try:
        done, _ = await asyncio.wait((watcher, operation), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            watcher.result()
            await asyncio.gather(operation, return_exceptions=True)
            raise ClientDisconnected("The client closed the HTTP connection.")
        return operation.result()
    finally:
        for task in (watcher, operation):
            if not task.done():
                task.cancel()
        await asyncio.gather(watcher, operation, return_exceptions=True)
