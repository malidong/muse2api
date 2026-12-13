"""MCP history expiry, migration, and administration."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette

pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from muse2api.api.routes import mcp as dashboard_api  # noqa: E402
from muse2api.app import create_app  # noqa: E402
from muse2api.config import Settings  # noqa: E402
from muse2api.drivers.mock import MockDriver  # noqa: E402
from muse2api.mcp_client import ChatTurn, MuseAPI  # noqa: E402
from muse2api.mcp_history import ConversationStore, RequestKey, ReservedTurn  # noqa: E402
from muse2api.mcp_server import create_http_app, create_server  # noqa: E402

DAY = 86400


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [100.0 * DAY]
    monkeypatch.setattr("muse2api.mcp_history.time", lambda: now[0])
    return now


def _reserve(store: ConversationStore, user: str, key: RequestKey | None = None) -> ReservedTurn:
    result = store.begin(user, key)
    assert isinstance(result, ReservedTurn)
    return result


def test_prune_retained_history_and_cached_replies_atomically(tmp_path: Path, clock: list[float]) -> None:
    path = tmp_path / "history.db"
    first = ConversationStore(path, "first")
    second = ConversationStore(path, "second")
    key = RequestKey("one", "test")
    old = _reserve(first, "expire", key)
    first.finish("expire", old.upstream_user, [ChatTurn(role="assistant", content="old")], key, "old")
    same_name = _reserve(second, "expire", key)
    second.finish("expire", same_name.upstream_user, [], key, "separate")

    clock[0] += 6 * DAY
    assert second.begin("expire", key) == "separate"
    clock[0] += DAY
    assert first.prune() == 0
    clock[0] += 1
    assert first.prune() == 1
    assert first.list_conversations(offset=0, limit=10).total == 0
    assert second.list_conversations(offset=0, limit=10).total == 1
    renewed = _reserve(first, "expire", key)
    assert renewed.upstream_user != old.upstream_user and renewed.history == []
    first.finish("expire", renewed.upstream_user, [], key, "new")
    assert first.begin("expire", key) == "new"


def test_legacy_rows_get_one_retention_window_and_policy_persists(tmp_path: Path, clock: list[float]) -> None:
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE conversations (
              scope TEXT, user TEXT, upstream_user TEXT, history TEXT, pending INTEGER, PRIMARY KEY (scope, user)
            );
            INSERT INTO conversations VALUES ('test', 'old-session', 'legacy-id', '[]', 1);
        """)
    store = ConversationStore(path, "test")
    page = store.list_conversations(offset=0, limit=25)
    assert page.retention_days == 7
    assert page.conversations[0].last_used == clock[0]
    assert page.conversations[0].pending
    clock[0] += 2 * DAY
    assert store.set_retention(0) == 0
    assert ConversationStore(path, "test").list_conversations(offset=0, limit=25).retention_days == 0
    assert store.set_retention(1) == 1
    assert ConversationStore(path, "test").list_conversations(offset=0, limit=25).total == 0


def test_active_turn_refreshes_last_use_and_expired_worker_cannot_commit(
    tmp_path: Path, clock: list[float],
) -> None:
    store = ConversationStore(tmp_path / "history.db", "test")
    store.set_retention(1)
    active = _reserve(store, "session")
    clock[0] += DAY / 2
    store.touch("session", active.upstream_user)
    clock[0] += DAY / 2 + 1
    assert store.prune() == 0
    clock[0] += DAY
    assert store.prune() == 1
    new = _reserve(store, "session")
    with pytest.raises(ToolError, match="expired"):
        store.finish("session", active.upstream_user, [], None, "Late reply")
    store.release("session", active.upstream_user)
    assert store.list_conversations(offset=0, limit=25).conversations[0].pending
    store.finish("session", new.upstream_user, [], None, "Current reply")
    assert not store.list_conversations(offset=0, limit=25).conversations[0].pending


@pytest.mark.asyncio
async def test_history_routes_require_separate_admin_credential(tmp_path: Path, clock: list[float]) -> None:
    store = ConversationStore(tmp_path / "history.db", "test")
    _reserve(store, "older")
    clock[0] += 1
    _reserve(store, "newer")
    headers = {"Authorization": "Bearer history-admin"}
    async with httpx.AsyncClient() as client:
        server = create_server(MuseAPI(client), store)
        app = create_http_app(server, "tool-token", store=store, history_admin_token="history-admin")
        with TestClient(app) as sidecar:
            assert sidecar.get("/admin/history").status_code == 401
            assert sidecar.get("/admin/history", headers={"Authorization": "Bearer tool-token"}).status_code == 401
            page = sidecar.get("/admin/history?limit=1", headers=headers).json()
            assert page["retention_days"] == 7 and page["total"] == 2
            assert [row["user"] for row in page["conversations"]] == ["newer"]
            page = sidecar.get("/admin/history?limit=1&offset=1", headers=headers).json()
            assert [row["user"] for row in page["conversations"]] == ["older"]
            assert "history" not in page["conversations"][0]
            assert sidecar.put("/admin/history", headers=headers, json={"retention_days": -1}).status_code == 400
            clock[0] += 2 * DAY
            result = sidecar.put("/admin/history", headers=headers, json={"retention_days": 1})
            assert result.json() == {"retention_days": 1}
            assert sidecar.get("/admin/history", headers=headers).json()["total"] == 0

    mounted = Starlette()
    mounted.mount("/companion", app)
    with TestClient(mounted) as sidecar:
        path = "/companion/admin/history"
        tool_headers = {"Authorization": "Bearer tool-token"}
        assert sidecar.get(path, headers=tool_headers).status_code == 401
        assert sidecar.put(path, headers=tool_headers, json={"retention_days": 0}).status_code == 401
        assert sidecar.get(path, headers=headers).json()["retention_days"] == 1


def test_dashboard_proxies_only_admin_requests(
    settings: Settings, admin: dict[str, str], auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def sidecar(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "PUT":
            return httpx.Response(200, json={"retention_days": 4})
        return httpx.Response(200, json={"retention_days": 7, "total": 0, "conversations": []})

    def make_client(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(sidecar), **kwargs)

    monkeypatch.setattr(dashboard_api, "AsyncClient", make_client)
    with TestClient(create_app(settings, MockDriver(delay=0))) as gateway:
        assert gateway.get("/admin/mcp/history", headers=auth).status_code == 401
        assert gateway.get("/admin/mcp/history", headers=admin).status_code == 503
        settings.mcp_admin_url = "http://muse-mcp:18611"
        settings.mcp_admin_token = "private-token"
        result = gateway.get("/admin/mcp/history?offset=25&limit=25", headers=admin)
        assert result.json() == {"retention_days": 7, "total": 0, "conversations": []}
        assert result.headers["Cache-Control"] == "no-store"
        assert gateway.put("/admin/mcp/history", headers=auth, json={"retention_days": 4}).status_code == 401
        assert gateway.put("/admin/mcp/history", headers=admin, json={"retention_days": 4}).json() == {
            "retention_days": 4
        }

    assert len(seen) == 2
    assert str(seen[0].url) == "http://muse-mcp:18611/admin/history?offset=25&limit=25"
    assert all(request.headers["Authorization"] == "Bearer private-token" for request in seen)
    assert seen[1].content == b'{"retention_days":4}'
