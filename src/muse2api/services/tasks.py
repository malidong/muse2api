"""Background task manager for long-running jobs (video generation, batch images, ...)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..errors import Muse2APIError
from .request_log import current_record

log = logging.getLogger(__name__)

Runner = Callable[[Callable[[int], None], Callable[[], None]], Awaitable[dict[str, Any]]]


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Task(BaseModel):
    id: str = Field(default_factory=lambda: "task_" + uuid.uuid4().hex[:16])
    kind: str
    status: TaskStatus = TaskStatus.QUEUED
    progress: int = 0
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    request: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @property
    def finished(self) -> bool:
        return self.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED)


class TaskManager:
    def __init__(self, path: Path, *, max_kept: int = 500,
                 on_finish: Callable[[Task], Awaitable[None]] | None = None) -> None:
        self.path = path
        self.max_kept = max_kept
        # Runs in the task's own context, so it still sees the submitting request's state.
        self.on_finish = on_finish
        self._tasks: dict[str, Task] = {}
        self._running: dict[str, asyncio.Task[None]] = {}

    async def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            items = json.loads(self.path.read_text(encoding="utf-8") or "[]")
        except json.JSONDecodeError:
            log.warning("tasks file corrupted, starting empty")
            return
        for item in items:
            task = Task.model_validate(item)
            if not task.finished:
                task.status = TaskStatus.FAILED
                task.error = {"message": "interrupted by server restart", "code": "interrupted"}
            self._tasks[task.id] = task

    def _persist(self) -> None:
        active = [task for task in self._tasks.values() if not task.finished]
        recent = sorted((task for task in self._tasks.values() if task.finished),
                        key=lambda task: task.updated_at, reverse=True)[:self.max_kept]
        tasks = active + recent
        self._tasks = {t.id: t for t in tasks}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([t.model_dump(mode="json") for t in tasks], ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def list(self, limit: int = 100) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)[:limit]

    def submit(self, kind: str, request: dict[str, Any], runner: Runner) -> Task:
        task = Task(kind=kind, request=request)
        self._tasks[task.id] = task
        self._persist()
        log.info("media_queued task_id=%s kind=%s request_id=%s", task.id, kind,
                 (current_record.get() or {}).get("request_id", "-"))
        self._running[task.id] = asyncio.create_task(self._run(task, runner))
        return task

    async def _run(self, task: Task, runner: Runner) -> None:
        def start() -> None:
            task.status = TaskStatus.RUNNING
            task.updated_at = time.time()
            log.info("media_started task_id=%s kind=%s queue_ms=%d", task.id, task.kind,
                     (task.updated_at - task.created_at) * 1000)

        def progress(p: int) -> None:
            task.progress = max(task.progress, min(99, p))
            task.updated_at = time.time()

        try:
            task.result = await runner(progress, start)
            task.status = TaskStatus.SUCCEEDED
            task.progress = 100
        except asyncio.CancelledError:
            task.status = TaskStatus.CANCELLED
        except Muse2APIError as exc:
            task.status = TaskStatus.FAILED
            task.error = {"message": exc.message, "code": exc.code}
        except Exception as exc:
            log.exception("task %s crashed", task.id)
            task.status = TaskStatus.FAILED
            task.error = {"message": str(exc), "code": "internal_error"}
        finally:
            await self._finish(task)

    async def _finish(self, task: Task) -> None:
        task.updated_at = time.time()
        self._running.pop(task.id, None)
        self._persist()
        log.log(logging.WARNING if task.status == TaskStatus.FAILED else logging.INFO,
                "media_finished task_id=%s kind=%s status=%s code=%s elapsed_ms=%d",
                task.id, task.kind, task.status.value, (task.error or {}).get("code", "-"),
                (task.updated_at - task.created_at) * 1000)
        if self.on_finish:
            try:
                await self.on_finish(task)
            except Exception:
                log.exception("on_finish hook failed for task %s", task.id)

    async def cancel(self, task_id: str) -> bool:
        running = self._running.get(task_id)
        if running is None:
            return False
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await self._finish_if_not_started(task_id)
        return True

    async def _finish_if_not_started(self, task_id: str) -> None:
        # A coroutine cancelled before its first turn never reaches its finally block.
        if task_id in self._running:
            task = self._tasks[task_id]
            task.status = TaskStatus.CANCELLED
            await self._finish(task)

    async def shutdown(self) -> None:
        running = self._running.copy()
        for task in running.values():
            task.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)
        for task_id in running:
            await self._finish_if_not_started(task_id)
