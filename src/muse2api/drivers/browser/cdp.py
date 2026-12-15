"""Minimal asyncio Chrome DevTools Protocol client."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

log = logging.getLogger(__name__)


class CDPError(RuntimeError):
    pass


class CDPTimeout(CDPError):
    pass


class CDPSession:
    def __init__(self, ws: ClientConnection, *, evaluate_timeout: Callable[[], float] | None = None) -> None:
        self._ws = ws
        self._evaluate_timeout = evaluate_timeout
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._listeners: dict[str, list[Callable[[dict[str, Any]], None]]] = defaultdict(list)
        self._reader = asyncio.create_task(self._read_loop())

    @classmethod
    async def connect(
        cls, ws_url: str, *, evaluate_timeout: Callable[[], float] | None = None,
    ) -> CDPSession:
        try:
            ws = await connect(ws_url, max_size=None, ping_interval=None, open_timeout=15)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise CDPTimeout("Chromium did not open the DevTools connection within 15s") from exc
        return cls(ws, evaluate_timeout=evaluate_timeout)

    @property
    def closed(self) -> bool:
        return self._reader.done()

    def _resolve_pending(self, msg: dict[str, Any]) -> None:
        fut = self._pending.pop(msg["id"], None)
        if not fut or fut.done():
            return
        if "error" in msg:
            fut.set_exception(CDPError(msg["error"].get("message", "cdp error")))
        else:
            fut.set_result(msg.get("result", {}))
    def _dispatch_event(self, method: str, msg: dict[str, Any]) -> None:
        params = msg.get("params", {})
        for cb in self._listeners.get(method, ()):
            self._safe_callback(cb, method, params)

    def _safe_callback(self, cb: Callable[[dict[str, Any]], None],
                       method: str, params: dict[str, Any]) -> None:
        try:
            cb(params)
        except Exception:
            log.exception("cdp listener for %s failed", method)

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                msg: dict[str, Any] = json.loads(raw)
                if "id" in msg:
                    self._resolve_pending(msg)
                elif method := msg.get("method"):
                    self._dispatch_event(method, msg)
        except Exception as exc:  # noqa: BLE001 - reader exit is logged and finalised below
            log.debug("cdp reader stopped: %s", exc)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CDPError("cdp connection closed"))
            self._pending.clear()

    def on(self, method: str, callback: Callable[[dict[str, Any]], None]) -> None:
        self._listeners[method].append(callback)

    async def send(self, method: str, params: dict[str, Any] | None = None,
                   timeout: float = 30.0) -> dict[str, Any]:
        if self.closed:
            message = "cdp connection closed"
            raise CDPError(message)
        msg_id = next(self._ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut

        async def exchange() -> dict[str, Any]:
            await self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            return await fut

        try:
            return await asyncio.wait_for(exchange(), timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise CDPTimeout(f"Chromium did not answer {method} within {timeout:g}s") from exc
        except ConnectionClosed as exc:
            raise CDPError(f"Chromium closed the DevTools connection during {method}") from exc
        finally:
            self._pending.pop(msg_id, None)
            if not fut.cancel() and not fut.cancelled():
                fut.exception()

    async def evaluate(self, expression: str, *, await_promise: bool = False,
                       timeout: float | None = None) -> Any:
        if timeout is None:
            timeout = self._evaluate_timeout() if self._evaluate_timeout else 30.0
        res: dict[str, Any] = await self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
            timeout=timeout,
        )
        if exc := res.get("exceptionDetails"):
            text = exc.get("exception", {}).get("description") or exc.get("text", "js error")
            raise CDPError(text)
        return res.get("result", {}).get("value")

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._ws.close()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader
