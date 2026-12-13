"""Gateway: runs driver calls on pooled accounts with automatic failover."""

from __future__ import annotations

import logging
import time
import types
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from functools import wraps
from typing import Any, TypeVar, cast

from anyio.lowlevel import checkpoint

from ..accounts.model import Account
from ..accounts.pool import AccountPool, Lease
from ..drivers.base import ChatRequest, ImageRequest, MediaResult, MuseDriver, VideoRequest
from ..errors import NoAccountAvailable, UpstreamError, UpstreamTimeout
from .request_log import current_record, note_account

log = logging.getLogger(__name__)
T = TypeVar("T")

_ANONYMOUS = Account(id="anonymous", label="driver without accounts")


_T = TypeVar("_T")


class _AsyncContextManager(AbstractAsyncContextManager[_T]):
    """Compact async-context-manager decorator (stdlib-compatible semantics)."""

    def __init__(self, func: Callable[..., AsyncIterator[_T]], args: tuple[Any, ...],
                 kwargs: dict[str, Any]) -> None:
        self._func = func
        self._args = args
        self._kwargs = kwargs
        self._agen: AsyncGenerator[_T, Any] | None = None

    async def __aenter__(self) -> _T:
        agen = self._func(*self._args, **self._kwargs)
        self._agen = cast(AsyncGenerator[_T, Any], agen)
        return await self._agen.__anext__()

    async def __aexit__(self, typ: type[BaseException] | None,
                        value: BaseException | None,
                        traceback: types.TracebackType | None) -> bool:
        if self._agen is None:
            return False
        try:
            if typ is not None:
                await self._agen.athrow(cast(BaseException, value))
            else:
                await self._agen.__anext__()
        except StopAsyncIteration:
            return False
        except BaseException as exc:
            if typ is not None and issubclass(typ, type(exc)):
                return False
            raise
        return False


def _asynccontextmanager(
    func: Callable[..., AsyncIterator[_T]],
) -> Callable[..., _AsyncContextManager[_T]]:
    @wraps(func)
    def helper(*args: Any, **kwargs: Any) -> _AsyncContextManager[_T]:
        return _AsyncContextManager(func, args, kwargs)

    return helper


class Gateway:
    def __init__(self, pool: AccountPool, driver: MuseDriver, *, max_failover: int = 2) -> None:
        self.pool = pool
        self.driver = driver
        self.max_failover = max_failover

    @_asynccontextmanager
    async def _lease(self, exclude: list[str], hint: str | None,
                     kind: str | None = None, *, previous: UpstreamError | None = None,
                     queue_timeout: float | None = None) -> AsyncIterator[Lease]:
        if not self.driver.requires_account and not self.pool.all():
            note_account(_ANONYMOUS.id)
            yield Lease(_ANONYMOUS)
            return
        acquired = False
        queued_at = time.monotonic()
        request_id = (current_record.get() or {}).get("request_id", "-")
        try:
            async with self.pool.lease(exclude=exclude, hint=hint, kind=kind, queue_timeout=queue_timeout) as lease:
                acquired = True
                note_account(lease.account.id)
                queue_ms = (time.monotonic() - queued_at) * 1000
                if queue_ms >= 1000:
                    log.info("browser_admitted request_id=%s account=%s queue_ms=%d",
                             request_id, lease.account.id, queue_ms)
                yield lease
        except NoAccountAvailable as exc:
            if not acquired:
                log.warning("browser_admission_failed request_id=%s queue_ms=%d reason=%s",
                            request_id, (time.monotonic() - queued_at) * 1000, exc.message)
                if previous is not None:
                    log.warning("Failover account unavailable (%s); retaining upstream error: %s", exc, previous)
                    raise previous from exc
                exc.retry_safe = True
            raise
        except UpstreamTimeout as exc:
            log.warning("browser_timeout request_id=%s retry_safe=%s reason=%s",
                        request_id, exc.retry_safe, exc.message)
            raise

    @staticmethod
    def _preserve_retry_safety(exc: UpstreamError, previous: UpstreamError | None) -> None:
        if isinstance(exc, UpstreamTimeout) and previous is not None and not getattr(previous, "retry_safe", False):
            exc.retry_safe = False

    def _should_retry(self, exc: UpstreamError, attempt: int, tried: list[str],
                      kind: str | None = None) -> bool:
        # With no other account to switch to, a retry would only replace the real
        # error with "no usable account in pool".
        return (exc.retryable and attempt < self.max_failover
                and self.pool.has_alternative(tried, kind))

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        tried: list[str] = []
        previous = None
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, req.conversation_hint, previous=previous) as lease:
                emitted = False
                try:
                    async for delta in self.driver.chat_stream(lease.account, req):
                        emitted = True
                        yield delta
                except UpstreamError as exc:
                    self._preserve_retry_safety(exc, previous)
                    previous = exc
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    # Once text reached the client we cannot transparently switch accounts.
                    if emitted or not self._should_retry(exc, attempt, tried):
                        raise
                    log.warning("chat failed on %s (%s), failing over", lease.account.id, exc)
                    continue
                return

    async def chat_complete(self, req: ChatRequest) -> str:
        """Non-streaming chat: the driver's final reply text, with failover."""
        return await self._run(lambda acc: self.driver.chat_complete(acc, req),
                               hint=req.conversation_hint)

    async def _run(self, fn: Callable[[Account], Awaitable[T]], hint: str | None = None,
                   kind: str | None = None, *,
                   queue_timeout: float | None = None, on_start: Callable[[], None] | None = None) -> T:
        tried: list[str] = []
        previous = None
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, hint, kind, previous=previous,
                                   queue_timeout=queue_timeout if attempt == 0 else None) as lease:
                # A disconnect and a newly available account can wake on the same loop turn.
                await checkpoint()
                if attempt == 0 and on_start is not None:
                    on_start()
                try:
                    return await fn(lease.account)
                except UpstreamError as exc:
                    self._preserve_retry_safety(exc, previous)
                    previous = exc
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    if not self._should_retry(exc, attempt, tried, kind):
                        raise
                    log.warning("call failed on %s (%s), failing over", lease.account.id, exc)
        message = "unreachable"
        raise AssertionError(message)

    async def generate_image(
        self, req: ImageRequest, *, queue_timeout: float | None = None, on_start: Callable[[], None] | None = None,
    ) -> list[MediaResult]:
        return await self._run(lambda acc: self.driver.generate_image(acc, req),
                               queue_timeout=queue_timeout, on_start=on_start)

    async def generate_video(
        self, req: VideoRequest, *, queue_timeout: float | None = None, on_start: Callable[[], None] | None = None,
    ) -> MediaResult:
        return await self._run(lambda acc: self.driver.generate_video(acc, req), kind="video",
                               queue_timeout=queue_timeout, on_start=on_start)
