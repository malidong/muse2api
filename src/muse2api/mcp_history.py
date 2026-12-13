"""Persist managed Muse conversations and schedule synchronous calls."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4
from weakref import WeakValueDictionary

from anyio import CancelScope, fail_after
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from .core.mcp_history_models import DEFAULT_RETENTION_DAYS, HistoryPage, SavedConversation
from .mcp_client import ChatTurn, MuseAPI, MuseChatOutcomeUnknown, MuseImageExpired

_TRANSCRIPT = TypeAdapter(list[ChatTurn])
_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    scope TEXT NOT NULL,
    user TEXT NOT NULL,
    upstream_user TEXT NOT NULL,
    history TEXT NOT NULL DEFAULT '[]',
    pending INTEGER NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, user)
);
CREATE TABLE IF NOT EXISTS chat_replies (
    scope TEXT NOT NULL,
    user TEXT NOT NULL,
    request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    answer TEXT NOT NULL,
    PRIMARY KEY (scope, user, request_id)
);
CREATE TABLE IF NOT EXISTS history_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    retention_days INTEGER NOT NULL
);
"""
_SECONDS_PER_DAY = 86400
_HEARTBEAT_INTERVAL = 60
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequestKey:
    id: str
    fingerprint: str


@dataclass(frozen=True)
class ReservedTurn:
    upstream_user: str
    history: list[ChatTurn]


class ConversationStore:
    def __init__(self, path: Path, scope: str) -> None:
        self.path = path
        self.scope = scope
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if not any(col[1] == "last_used" for col in db.execute("PRAGMA table_info(conversations)")):
                db.execute("ALTER TABLE conversations ADD COLUMN last_used REAL NOT NULL DEFAULT 0")
            # Earlier versions did not record when a conversation was last used.
            db.execute("UPDATE conversations SET last_used = ? WHERE last_used = 0", (time(),))
            db.execute("CREATE INDEX IF NOT EXISTS conversations_by_use ON conversations(last_used)")
            self._expire(db, time())

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            yield db

    @staticmethod
    def _retention_days(db: sqlite3.Connection) -> int:
        row = db.execute("SELECT retention_days FROM history_settings WHERE id = 1").fetchone()
        return row[0] if row else DEFAULT_RETENTION_DAYS

    def _expire(self, db: sqlite3.Connection, now: float, user: str | None = None) -> int:
        retention = self._retention_days(db)
        if not retention:
            return 0
        condition = "last_used < ?"
        parameters: tuple[float | str, ...] = (now - retention * _SECONDS_PER_DAY,)
        if user is not None:
            condition += " AND scope = ? AND user = ?"
            parameters += (self.scope, user)
        db.execute(
            "DELETE FROM chat_replies WHERE (scope, user) IN "
            f"(SELECT scope, user FROM conversations WHERE {condition})",
            parameters,
        )
        return db.execute(f"DELETE FROM conversations WHERE {condition}", parameters).rowcount

    def prune(self) -> int:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._expire(db, time())

    def set_retention(self, days: int) -> int:
        with self._connection() as db:
            db.execute(
                "INSERT INTO history_settings(id, retention_days) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET retention_days = excluded.retention_days",
                (days,),
            )
            return self._expire(db, time())

    def list_conversations(self, *, offset: int, limit: int) -> HistoryPage:
        self.prune()
        with self._connection() as db:
            db.execute("BEGIN")
            total = db.execute(
                "SELECT count(*) FROM conversations WHERE scope = ?", (self.scope,)
            ).fetchone()[0]
            rows = db.execute(
                "SELECT user, last_used, pending FROM conversations WHERE scope = ? "
                "ORDER BY last_used DESC, user LIMIT ? OFFSET ?",
                (self.scope, limit, offset),
            )
            return HistoryPage(
                retention_days=self._retention_days(db),
                total=total,
                conversations=[
                    SavedConversation(user=user, last_used=last_used, pending=bool(pending))
                    for user, last_used, pending in rows
                ],
            )

    def begin(self, user: str, key: RequestKey | None) -> ReservedTurn | str:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            self._expire(db, now, user)
            db.execute(
                "INSERT INTO conversations(scope, user, upstream_user, last_used) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(scope, user) DO NOTHING",
                (self.scope, user, f"mcp-{uuid4().hex}", now),
            )
            if key is not None:
                cached = db.execute(
                    "SELECT fingerprint, answer FROM chat_replies "
                    "WHERE scope = ? AND user = ? AND request_id = ?",
                    (self.scope, user, key.id),
                ).fetchone()
                if cached is not None:
                    fingerprint, answer = cached
                    if fingerprint != key.fingerprint:
                        raise ToolError("This request_id was already used for different chat input.")
                    db.execute(
                        "UPDATE conversations SET last_used = ? WHERE scope = ? AND user = ?",
                        (now, self.scope, user),
                    )
                    return answer
            updated = db.execute(
                "UPDATE conversations SET pending = 1, last_used = ? "
                "WHERE scope = ? AND user = ? AND pending = 0",
                (now, self.scope, user),
            ).rowcount
            if not updated:
                raise ToolError(
                    "This conversation has an unfinished or uncertain turn. "
                    "If it does not finish, use a new user value to continue with known history."
                )
            row = db.execute(
                "SELECT upstream_user, history FROM conversations WHERE scope = ? AND user = ?",
                (self.scope, user),
            ).fetchone()
            assert row is not None
            upstream_user, history = row
            return ReservedTurn(upstream_user, _TRANSCRIPT.validate_json(history))

    def touch(self, user: str, upstream_user: str) -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE conversations SET last_used = ? "
                "WHERE scope = ? AND user = ? AND upstream_user = ? AND pending = 1",
                (time(), self.scope, user, upstream_user),
            )

    def release(self, user: str, upstream_user: str) -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE conversations SET pending = 0, last_used = ? "
                "WHERE scope = ? AND user = ? AND upstream_user = ?",
                (time(), self.scope, user, upstream_user),
            )

    def finish(
        self, user: str, upstream_user: str, history: list[ChatTurn], key: RequestKey | None, answer: str
    ) -> None:
        with self._connection() as db:
            updated = db.execute(
                "UPDATE conversations SET pending = 0, history = ?, last_used = ? "
                "WHERE scope = ? AND user = ? AND upstream_user = ? AND pending = 1",
                (_TRANSCRIPT.dump_json(history).decode(), time(), self.scope, user, upstream_user),
            ).rowcount
            if not updated:
                raise ToolError("The conversation expired before this reply could be saved.")
            if key is not None:
                db.execute(
                    "INSERT INTO chat_replies(scope, user, request_id, fingerprint, answer) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (self.scope, user, key.id, key.fingerprint, answer),
                )


@asynccontextmanager
async def _reserve(
    resource: asyncio.Lock | asyncio.Semaphore, deadline: float
) -> AsyncIterator[None]:
    try:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        with fail_after(remaining):
            await resource.acquire()
    except TimeoutError:
        log.warning("mcp_chat_queue_timeout")
        raise ToolError("Muse MCP is busy. The request did not start. Try again later.") from None
    try:
        yield
    finally:
        resource.release()


class ChatCoordinator:
    def __init__(
        self, muse: MuseAPI, store: ConversationStore, sync_limit: int, queue_timeout: float
    ) -> None:
        self.muse = muse
        self.store = store
        self.queue_timeout = queue_timeout
        self._slots = asyncio.Semaphore(sync_limit)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def chat(
        self,
        prompt: str,
        *,
        model: str | None,
        user: str | None,
        history: list[ChatTurn] | None,
        image: str | None = None,
        request_id: str | None = None,
    ) -> str:
        if request_id is not None and (user is None or history is not None):
            raise ToolError("request_id requires a managed conversation with user and no explicit history.")
        deadline = asyncio.get_running_loop().time() + self.queue_timeout
        if user is None:
            async with _reserve(self._slots, deadline):
                return await self.muse.chat(prompt, model=model, image=image, history=history)

        lock = self._locks.get(user)
        if lock is None:
            lock = self._locks[user] = asyncio.Lock()
        async with _reserve(lock, deadline), _reserve(self._slots, deadline):
            if history is not None:
                return await self.muse.chat(prompt, model=model, image=image, user=user, history=history)
            key = (
                RequestKey(request_id, sha256(json.dumps([prompt, model, image]).encode()).hexdigest())
                if request_id is not None else None
            )
            return await self._managed_chat(user, prompt, model, image, key)

    async def _begin_turn(self, user: str, key: RequestKey | None) -> ReservedTurn | str:
        reservation = asyncio.create_task(asyncio.to_thread(self.store.begin, user, key))
        try:
            return await asyncio.shield(reservation)
        except asyncio.CancelledError:
            # The SQLite thread may still reserve the turn after cancellation.
            with CancelScope(shield=True):
                try:
                    result = await reservation
                except (ToolError, ValueError, sqlite3.Error):
                    pass
                else:
                    if isinstance(result, ReservedTurn):
                        await self._release(user, result.upstream_user)
            raise

    async def _release(self, user: str, upstream_user: str) -> None:
        with CancelScope(shield=True):
            await asyncio.shield(asyncio.to_thread(self.store.release, user, upstream_user))

    async def _heartbeat(self, user: str, upstream_user: str) -> None:
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL)
            try:
                await asyncio.to_thread(self.store.touch, user, upstream_user)
            except sqlite3.Error:
                log.warning("Could not refresh an active MCP history entry", exc_info=True)

    async def _snapshot_history(self, history: list[ChatTurn]) -> list[ChatTurn]:
        # Bring conversations from older versions forward even when an attachment is already gone.
        turns = []
        for turn in history:
            if turn.image is not None and not turn.image.startswith("data:image/"):
                try:
                    turn = turn.model_copy(update={"image": await self.muse.snapshot_image(turn.image)})
                except MuseImageExpired:
                    turn = turn.model_copy(update={
                        "image": None,
                        "content": f"{turn.content}\n[An image attached to this turn has expired.]",
                    })
            turns.append(turn)
        return turns

    async def _managed_chat(
        self, user: str, prompt: str, model: str | None, image: str | None, key: RequestKey | None
    ) -> str:
        reserved = await self._begin_turn(user, key)
        if isinstance(reserved, str):
            return reserved
        heartbeat = asyncio.create_task(self._heartbeat(user, reserved.upstream_user))
        try:
            return await self._complete_turn(user, prompt, model, image, key, reserved)
        finally:
            heartbeat.cancel()
            with CancelScope(shield=True), suppress(asyncio.CancelledError):
                await heartbeat

    async def _complete_turn(
        self, user: str, prompt: str, model: str | None, image: str | None,
        key: RequestKey | None, reserved: ReservedTurn,
    ) -> str:
        try:
            history = await self._snapshot_history(reserved.history)
            snapshot = await self.muse.snapshot_image(image) if image is not None else None
            payload = await self.muse.prepare_chat(
                prompt, model, snapshot, reserved.upstream_user, history
            )
        except (Exception, asyncio.CancelledError):
            # No chat POST has started, so releasing this turn is safe.
            await self._release(user, reserved.upstream_user)
            raise

        try:
            answer = await self.muse.send_chat(payload)
        except MuseChatOutcomeUnknown:
            # Keep the pending marker if Muse may already have received this turn.
            await asyncio.to_thread(self.store.touch, user, reserved.upstream_user)
            raise
        except ToolError:
            await self._release(user, reserved.upstream_user)
            raise
        history.extend((ChatTurn(role="user", content=prompt, image=snapshot),
                        ChatTurn(role="assistant", content=answer)))
        await asyncio.shield(asyncio.to_thread(
            self.store.finish, user, reserved.upstream_user, history, key, answer
        ))
        return answer
