"""Exercise browser admission with accepted jobs and disconnected clients."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from muse2api.accounts import Account
from muse2api.app import create_app
from muse2api.drivers.mock import MockDriver


def test_api_diagnostics_include_request_id_and_error_code(client, auth, caplog):
    request_id = "a" * 32
    response = client.post(
        "/v1/chat/completions",
        headers={**auth, "X-Request-ID": request_id},
        json={"model": "muse-video", "messages": [{"role": "user", "content": "private-test-content"}]},
    )
    assert response.status_code >= 400
    assert response.headers["X-Request-ID"] == request_id
    assert f"request_id={request_id}" in caplog.text
    assert f"status={response.status_code}" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "private-test-content" not in caplog.text


class _ControlledDriver(MockDriver):
    requires_account = True

    def __init__(self):
        super().__init__(delay=0)
        self.video_started = asyncio.Event()
        self.release_video = asyncio.Event()
        self.video_calls = 0
        self.chat_calls = 0

    async def generate_video(self, account, req):
        self.video_calls += 1
        self.video_started.set()
        await self.release_video.wait()
        return await super().generate_video(account, req)

    async def chat_complete(self, account, req):
        self.chat_calls += 1
        return "reply"


async def test_accepted_video_remains_queued_past_the_foreground_wait(settings, auth):
    settings.driver = "browser"
    settings.pool_acquire_timeout = 0.03
    settings.media_queue_timeout = 2
    driver = _ControlledDriver()
    app = create_app(settings, driver)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=auth,
    ) as client:
        await app.state.services.pool.upsert(Account(id="account"))
        first = (await client.post("/v1/videos", json={"prompt": "first"})).json()
        await asyncio.wait_for(driver.video_started.wait(), 1)
        second = (await client.post("/v1/videos", json={"prompt": "second"})).json()
        try:
            await asyncio.sleep(0.08)
            assert (await client.get(f"/v1/videos/{first['id']}")).json()["status"] == "running"
            assert (await client.get(f"/v1/videos/{second['id']}")).json()["status"] == "queued"
            assert driver.video_calls == 1
        finally:
            driver.release_video.set()
        for _ in range(100):
            result = (await client.get(f"/v1/videos/{second['id']}")).json()
            if result["status"] in ("succeeded", "failed"):
                break
            await asyncio.sleep(0.01)
        assert result["status"] == "succeeded"
        assert driver.video_calls == 2


@pytest.mark.parametrize("path, payload", [
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "queued"}]}),
    ("/v1/responses", {"input": "queued"}),
])
async def test_disconnect_cancels_a_foreground_request_waiting_for_capacity(settings, monkeypatch, path, payload):
    settings.driver = "browser"
    driver = _ControlledDriver()
    app = create_app(settings, driver)
    pool = app.state.services.pool
    queued = asyncio.Event()
    original_acquire = pool.acquire
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False})
    sent = []

    async def record(message):
        sent.append(message)

    async def observe_acquire(**kwargs):
        queued.set()
        return await original_acquire(**kwargs)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "headers": [(b"authorization", f"Bearer {settings.api_key}".encode()), (b"content-type", b"application/json")],
    }
    async with app.router.lifespan_context(app):
        await pool.upsert(Account(id="account"))
        async with pool.lease():
            monkeypatch.setattr(pool, "acquire", observe_acquire)
            route = asyncio.create_task(app(scope, messages.get, record))
            try:
                await asyncio.wait_for(queued.wait(), 1)
                messages.put_nowait({"type": "http.disconnect"})
                await asyncio.wait_for(route, 1)
            finally:
                route.cancel()
                await asyncio.gather(route, return_exceptions=True)
        assert driver.chat_calls == 0 and pool.stats()["inflight"] == 0
        assert any(message.get("status") == 499 for message in sent)
