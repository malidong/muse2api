"""Test the MCP protocol against Muse2API's existing mock driver."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from threading import Event
from typing import Any

import httpx
import pytest
from anyio import CancelScope
from fastapi.testclient import TestClient

from muse2api.core.prompt import flatten_messages, followup_text, message_turns

pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from muse2api.mcp_client import ChatTurn, MuseAPI  # noqa: E402
from muse2api.mcp_history import ConversationStore, ReservedTurn  # noqa: E402
from muse2api.mcp_server import create_http_app, create_server  # noqa: E402

_MCP_HEADERS = {
    "Authorization": "Bearer mcp-test-token",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}


def _rpc(client: TestClient, method: str, **params: Any) -> dict[str, Any]:
    response = client.post(
        "/mcp", headers=_MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _call(client: TestClient, name: str, **arguments: Any) -> dict[str, Any]:
    result = _rpc(client, "tools/call", name=name, arguments=arguments)
    assert not result.get("isError"), result
    return result


def _wait(client: TestClient, task: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = _call(
            client, "muse_task_status", kind=task["kind"], task_id=task["id"]
        )["structuredContent"]
        if result["status"] not in {"queued", "running"}:
            assert result["status"] == "succeeded", result
            return result
        time.sleep(0.02)
    pytest.fail(f"Task did not finish: {task['id']}")


def test_http_mcp_tools_run_against_gateway(
    client: TestClient, auth: dict[str, str], admin: dict[str, str], tmp_path: Path
) -> None:
    chat_requests = []
    access_unavailable = False

    async def call_upstream(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == auth["Authorization"]
        if request.url.path == "/mcp/status" and access_unavailable:
            return httpx.Response(503)
        if request.url.path == "/v1/chat/completions":
            chat_requests.append(json.loads(request.content))
        response = await asyncio.to_thread(
            client.request, request.method, request.url.raw_path.decode(),
            headers=request.headers, content=request.content,
        )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    upstream = httpx.AsyncClient(
        base_url="http://testserver", headers=auth, transport=httpx.MockTransport(call_upstream)
    )
    server = create_server(
        MuseAPI(upstream, "https://media.example.test"),
        ConversationStore(tmp_path / "history.db", "test"),
    )
    app = create_http_app(server, "mcp-test-token")
    with TestClient(app, base_url="http://127.0.0.1:18611") as mcp:
        assert mcp.post("/mcp").status_code == 401
        assert mcp.post(
            "/mcp", headers={**_MCP_HEADERS, "Origin": "https://example.test"}, json={},
        ).status_code == 403
        info = _rpc(
            mcp, "initialize", protocolVersion="2025-11-25", capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
        assert "tools" in info["capabilities"]
        tools = {tool["name"] for tool in _rpc(mcp, "tools/list")["tools"]}
        assert tools == {
            "muse_chat", "muse_analyze_image", "muse_generate_image",
            "muse_edit_image", "muse_generate_video", "muse_task_status",
        }
        client.put("/admin/mcp", headers=admin, json={"enabled": False}).raise_for_status()
        blocked = _rpc(mcp, "tools/call", name="muse_chat", arguments={"prompt": "Should be blocked"})
        assert blocked["isError"]
        assert "disabled in the Muse2API dashboard" in blocked["content"][0]["text"]
        assert {tool["name"] for tool in _rpc(mcp, "tools/list")["tools"]} == tools
        assert chat_requests == []

        client.put("/admin/mcp", headers=admin, json={"enabled": True}).raise_for_status()
        access_unavailable = True
        blocked = _rpc(mcp, "tools/call", name="muse_chat", arguments={"prompt": "Should also be blocked"})
        assert blocked["isError"]
        assert "Could not check Muse MCP access" in blocked["content"][0]["text"]
        assert chat_requests == []
        access_unavailable = False
        _call(mcp, "muse_chat", prompt="independent")
        text = _call(mcp, "muse_chat", prompt="hello", user="test-conversation", history=[])
        assert "hello" in str(text["content"])
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": text["structuredContent"]["result"]},
        ]
        task = _call(mcp, "muse_generate_image", prompt="a red circle")["structuredContent"]
        assert task["status"] in {"queued", "running"}
        image = _wait(mcp, task)["artifacts"][0]
        assert image["url"].startswith("https://media.example.test/v1/media/img_")
        vision = _call(
            mcp, "muse_analyze_image", prompt="Describe it",
            image=image["image_ref"], user="test-conversation", history=history,
        )
        assert "with 1 image(s)" in str(vision["content"])
        history += [
            {"role": "user", "content": "Describe it", "image": image["image_ref"]},
            {"role": "assistant", "content": vision["structuredContent"]["result"]},
        ]
        _call(
            mcp, "muse_chat", prompt="What color did you see?",
            user="test-conversation", history=history,
        )
        assert "user" not in chat_requests[0]
        assert [body["user"] for body in chat_requests[1:]] == ["test-conversation"] * 3
        one_off, first, second, third = (body["messages"] for body in chat_requests)
        assert one_off == [{"role": "user", "content": "independent"}]
        assert [len(first), len(second), len(third)] == [1, 3, 5]
        assert followup_text(message_turns(first), message_turns(second)) == "Describe it"
        assert followup_text(message_turns(second), message_turns(third)) == "What color did you see?"
        assert third[:len(second)] == second
        second_images = flatten_messages(second).images
        assert len(second_images) == 1
        assert flatten_messages(third).images == second_images
        edit = _call(
            mcp, "muse_edit_image", prompt="make it blue", images=[image["image_ref"]]
        )["structuredContent"]
        edited = _wait(mcp, edit)["artifacts"][0]
        video = _call(
            mcp, "muse_generate_video", prompt="the circle moves", first_frame=edited["image_ref"]
        )["structuredContent"]
        assert _wait(mcp, video)["artifacts"][0]["mime"] == "video/mp4"
        rejected = _rpc(
            mcp, "tools/call", name="muse_task_status",
            arguments={"kind": "image", "task_id": "../admin/accounts"},
        )
        assert rejected["isError"]
    asyncio.run(upstream.aclose())


@pytest.mark.asyncio
async def test_configured_search_uses_separate_client(tmp_path: Path) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        assert request.url.path == "/search"
        assert dict(request.url.params) == {"q": "Muse", "format": "json"}
        return httpx.Response(200, json={"results": [
            {"title": "Muse", "url": "https://example.test/", "content": "Caption"},
            {"title": "Local file", "url": "file:///etc/passwd"},
        ]})

    async with (
        httpx.AsyncClient(headers={"Authorization": "Bearer muse-secret"}) as upstream,
        httpx.AsyncClient(
            base_url="https://search.example.test", transport=httpx.MockTransport(search)
        ) as searxng,
    ):
        mcp = create_server(
            MuseAPI(upstream), ConversationStore(tmp_path / "history.db", "test"), search=searxng,
        )
        assert "muse_web_search" in {tool.name for tool in await mcp.list_tools()}
        result = await mcp.call_tool("muse_web_search", {"query": "Muse", "limit": 2})
        assert not result.is_error and result.content
        assert result.structured_content == {"result": [
            {"title": "Muse", "url": "https://example.test/", "snippet": "Caption"},
        ]}


def _reply(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


@pytest.mark.asyncio
async def test_managed_conversation_serializes_turns_and_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    requests = []
    started = asyncio.Event()
    release = asyncio.Event()
    image = "data:image/png;base64,YQ=="

    async def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            started.set()
            await release.wait()
            return _reply("I see a circle.")
        return _reply("Muse reply")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        muse = MuseAPI(client)
        server = create_server(muse, ConversationStore(path, "test"), sync_limit=2)
        first = asyncio.create_task(server.call_tool(
            "muse_analyze_image", {"user": "demo", "prompt": "What do you see?", "image": image},
        ))
        await asyncio.wait_for(started.wait(), 5)
        second = asyncio.create_task(server.call_tool("muse_chat", {"user": "demo", "prompt": "Color?"}))
        try:
            other_process = create_server(muse, ConversationStore(path, "test"))
            with pytest.raises(ToolError, match="unfinished or uncertain turn"):
                await other_process.call_tool("muse_chat", {"user": "demo", "prompt": "Duplicate"})
            await server.call_tool("muse_chat", {"user": "other", "prompt": "An unrelated call"})
            assert len(requests) == 2
            assert requests[1]["user"] != requests[0]["user"]
            assert len(requests[1]["messages"]) == 1
            assert not second.done()
        finally:
            release.set()
            await asyncio.gather(first, second)

        restarted = create_server(muse, ConversationStore(path, "test"))
        await restarted.call_tool("muse_chat", {"user": "demo", "prompt": "Shape?"})
        isolated = create_server(muse, ConversationStore(path, "another-key"))
        await isolated.call_tool("muse_chat", {"user": "demo", "prompt": "New credential"})

    first_request, _, second_request, third_request, isolated_request = requests
    assert first_request["user"] == second_request["user"] == third_request["user"]
    assert isolated_request["user"] != first_request["user"]
    first_messages = first_request["messages"]
    second_messages = second_request["messages"]
    third_messages = third_request["messages"]
    assert second_messages == [
        *first_messages,
        {"role": "assistant", "content": "I see a circle."},
        {"role": "user", "content": "Color?"},
    ]
    assert third_messages == [
        *second_messages,
        {"role": "assistant", "content": "Muse reply"},
        {"role": "user", "content": "Shape?"},
    ]
    assert isolated_request["messages"] == [{"role": "user", "content": "New credential"}]


@pytest.mark.asyncio
async def test_sync_queue_timeout_does_not_block_task_status(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    posts = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "task_abcd", "status": "queued", "progress": 0})
        posts.append(json.loads(request.content))
        if len(posts) == 1:
            started.set()
            await release.wait()
        return _reply("OK")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        server = create_server(
            MuseAPI(client), ConversationStore(tmp_path / "history.db", "test"), queue_timeout=0.05
        )
        first = asyncio.create_task(server.call_tool("muse_chat", {"prompt": "Slow call"}))
        await asyncio.wait_for(started.wait(), 5)
        try:
            with pytest.raises(ToolError, match="request did not start"):
                await server.call_tool("muse_chat", {"user": "queued", "prompt": "Reject while busy"})
            status = await server.call_tool("muse_task_status", {"kind": "image", "task_id": "task_abcd"})
            assert status.structured_content["status"] == "queued"
        finally:
            release.set()
            await first
        await server.call_tool("muse_chat", {"user": "queued", "prompt": "Now accepted"})

    assert [body["messages"][0]["content"] for body in posts] == ["Slow call", "Now accepted"]


@pytest.mark.asyncio
async def test_uncertain_chat_blocks_replay_and_known_rejection_clears_reservation(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    requests = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        prompt = body["messages"][-1]["content"]
        if prompt == "Timeout":
            raise httpx.ReadTimeout("no reply", request=request)
        if prompt == "Rejected":
            return httpx.Response(400)
        return _reply("OK")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        muse = MuseAPI(client)
        server = create_server(muse, ConversationStore(path, "test"))
        with pytest.raises(ToolError, match="outcome is unknown"):
            await server.call_tool("muse_chat", {"user": "uncertain", "prompt": "Timeout"})
        restarted = create_server(muse, ConversationStore(path, "test"))
        with pytest.raises(ToolError, match="unfinished or uncertain turn"):
            await restarted.call_tool("muse_chat", {"user": "uncertain", "prompt": "Timeout"})
        with pytest.raises(ToolError, match="HTTP 400"):
            await restarted.call_tool("muse_chat", {"user": "rejected", "prompt": "Rejected"})
        await restarted.call_tool("muse_chat", {"user": "rejected", "prompt": "Try again"})

    assert [body["messages"] for body in requests] == [
        [{"role": "user", "content": "Timeout"}],
        [{"role": "user", "content": "Rejected"}],
        [{"role": "user", "content": "Try again"}],
    ]


@pytest.mark.asyncio
async def test_confirmed_capacity_rejection_does_not_block_conversation(tmp_path: Path) -> None:
    responses = [
        _reply("OK"),
        httpx.Response(503, json={"error": {"code": "no_account_available", "retry_safe": True}}),
        httpx.Response(503, json={"error": {"code": "no_account_available", "retry_safe": True}}),
        httpx.Response(504, json={"error": {"code": "upstream_timeout", "retry_safe": True}}),
        _reply("Continued"),
        httpx.Response(503, json={"error": {"code": "no_account_available"}}),
    ]

    def upstream(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        mcp = create_server(MuseAPI(client), ConversationStore(tmp_path / "history.db", "test"))
        await mcp.call_tool("muse_chat", {"prompt": "First", "user": "demo"})
        with pytest.raises(ToolError, match="HTTP 503") as rejection:
            await mcp.call_tool("muse_chat", {"prompt": "Second", "user": "demo"})
        assert "unknown" not in str(rejection.value)
        continued = await mcp.call_tool("muse_chat", {"prompt": "Second", "user": "demo"})
        assert continued.structured_content == {"result": "Continued"}
        with pytest.raises(ToolError, match="outcome is unknown"):
            await mcp.call_tool("muse_chat", {"prompt": "Third", "user": "demo"})
        with pytest.raises(ToolError, match="unfinished or uncertain"):
            await mcp.call_tool("muse_chat", {"prompt": "Third", "user": "demo"})
    assert responses == []


@pytest.mark.asyncio
@pytest.mark.parametrize("use_cancel_scope", [False, True])
async def test_cancelled_reservation_releases_before_dispatch(
    tmp_path: Path, use_cancel_scope: bool
) -> None:
    claimed, resume = Event(), Event()
    posts = []

    class SlowStore(ConversationStore):
        def begin(self, user, key):
            reservation = super().begin(user, key)
            claimed.set()
            assert resume.wait(5)
            return reservation

    def upstream(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return _reply("Recovered")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        mcp = create_server(MuseAPI(client), SlowStore(tmp_path / "history.db", "test"))
        scope = CancelScope()

        async def chat():
            if use_cancel_scope:
                with scope:
                    await mcp.call_tool("muse_chat", {"prompt": "Cancelled", "user": "demo"})
            else:
                await mcp.call_tool("muse_chat", {"prompt": "Cancelled", "user": "demo"})

        call = asyncio.create_task(chat())
        try:
            assert await asyncio.to_thread(claimed.wait, 5)
            if use_cancel_scope:
                scope.cancel()
            else:
                call.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        if use_cancel_scope:
            await call
            assert scope.cancelled_caught
        else:
            with pytest.raises(asyncio.CancelledError):
                await call
        assert posts == []
        await mcp.call_tool("muse_chat", {"prompt": "New turn", "user": "demo"})
    assert posts[0]["messages"] == [{"role": "user", "content": "New turn"}]


@pytest.mark.asyncio
async def test_managed_public_image_is_fetched_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.test/photo.png"
    downloads = []
    requests = []

    async def download(reference: str) -> tuple[bytes, str]:
        downloads.append(reference)
        return b"original content", "image/png"

    monkeypatch.setattr("muse2api.mcp_client.load_image_ref", download)

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return _reply("OK")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        mcp = create_server(MuseAPI(client), ConversationStore(tmp_path / "history.db", "test"))
        await mcp.call_tool("muse_analyze_image", {"user": "demo", "prompt": "Look", "image": url})
        await mcp.call_tool("muse_chat", {"user": "demo", "prompt": "Describe it"})
    assert downloads == [url]
    assert requests[0]["messages"][0] == requests[1]["messages"][0]
    assert requests[1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;")


@pytest.mark.asyncio
async def test_managed_images_survive_expiry_and_legacy_history_can_continue(tmp_path: Path) -> None:
    image_ref = "muse-media:img_0123456789abcdef.png"
    now_expired = False
    posts = []
    reads = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        if request.method == "GET":
            reads += 1
            if now_expired:
                return httpx.Response(404)
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"test image")
        posts.append(json.loads(request.content))
        return _reply("OK")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        path = tmp_path / "history.db"
        store = ConversationStore(path, "test")
        mcp = create_server(MuseAPI(client), store)
        await mcp.call_tool("muse_analyze_image", {"prompt": "Look", "image": image_ref, "user": "demo"})
        reservation = store.begin("legacy", None)
        assert isinstance(reservation, ReservedTurn)
        store.finish("legacy", reservation.upstream_user, [
            ChatTurn(role="user", content="Legacy image", image=image_ref),
            ChatTurn(role="assistant", content="Legacy answer"),
        ], None, "Legacy answer")

        now_expired = True
        restarted = create_server(MuseAPI(client), ConversationStore(path, "test"))
        await restarted.call_tool("muse_chat", {"prompt": "Describe it", "user": "demo"})
        assert reads == 1
        assert posts[1]["messages"][0] == posts[0]["messages"][0]
        assert posts[1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;")

        await restarted.call_tool("muse_chat", {"prompt": "Continue", "user": "legacy"})
        assert reads == 2
        assert posts[2]["messages"][0]["content"].startswith("Legacy image")
        assert "expired" in posts[2]["messages"][0]["content"]
        await restarted.call_tool("muse_chat", {"prompt": "Continue again", "user": "legacy"})
        assert reads == 2


@pytest.mark.asyncio
async def test_request_id_replays_saved_answer_without_adding_a_turn(tmp_path: Path) -> None:
    posts = []

    def upstream(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return _reply(f"Answer {len(posts)}")

    async with httpx.AsyncClient(
        base_url="http://muse", transport=httpx.MockTransport(upstream)
    ) as client:
        path = tmp_path / "history.db"
        mcp = create_server(MuseAPI(client), ConversationStore(path, "test"))
        first = {"prompt": "First", "user": "demo", "request_id": "one"}
        await mcp.call_tool("muse_chat", first)
        await mcp.call_tool("muse_chat", {"prompt": "Second", "user": "demo", "request_id": "two"})
        restarted = create_server(MuseAPI(client), ConversationStore(path, "test"))
        replayed = await restarted.call_tool("muse_chat", first)
        assert replayed.structured_content == {"result": "Answer 1"}
        with pytest.raises(ToolError, match="different chat input"):
            await restarted.call_tool("muse_chat", {**first, "prompt": "Different"})
        await restarted.call_tool("muse_chat", {"prompt": "Third", "user": "demo"})
        assert [message["content"] for message in posts[-1]["messages"]] == [
            "First", "Answer 1", "Second", "Answer 2", "Third",
        ]
        assert len(posts) == 3
