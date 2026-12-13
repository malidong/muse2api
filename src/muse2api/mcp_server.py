"""Standalone MCP service for a Muse2API deployment."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Any

import httpx
import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

from .core.mcp_config import CHAT_TIMEOUT, SYNC_QUEUE_TIMEOUT
from .core.mcp_history_models import HistoryQuery, HistoryRetention
from .log import setup_logging
from .mcp_client import ChatTurn, MediaKind, MediaTask, MuseAPI, SearchHit, search_searxng
from .mcp_history import ChatCoordinator, ConversationStore

_READ = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
_SUBMIT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_HISTORY_ADMIN_PATH = "/admin/history"
_PRUNE_INTERVAL = 60
log = logging.getLogger(__name__)
_Prompt = Annotated[str, Field(min_length=1)]
_ImageRef = Annotated[str, Field(min_length=1, description="Public image URL, data URL, or Muse image_ref.")]
_User = Annotated[str, Field(
    min_length=1, description="Conversation ID. Reuse the same value for follow-up turns in this conversation."
)]
_History = Annotated[list[ChatTurn], Field(
    description="To manage history yourself, pass all earlier turns with replies and images, or [] on "
    "the first call. Omit this field with user to let MCP save the history."
)]
_RequestId = Annotated[str, Field(
    min_length=1, max_length=128,
    description="For a managed conversation, use a unique ID per turn and reuse it on retries of that turn."
)]


def create_server(
    muse: MuseAPI,
    store: ConversationStore,
    *,
    search: httpx.AsyncClient | None = None,
    sync_limit: int = 1,
    queue_timeout: float = SYNC_QUEUE_TIMEOUT,
) -> MCPServer:
    chat = ChatCoordinator(muse, store, sync_limit, queue_timeout)

    async def check_tool_access(
        ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call" and ctx.request_id is not None:
            try:
                await muse.require_tool_access()
            except ToolError as exc:
                return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
        return await call_next(ctx)

    server = MCPServer(
        "muse2api",
        middleware=[check_tool_access],
        instructions=(
            "Use Muse for text and image analysis, image generation and reference redraws, "
            "and video generation. Media submissions return immediately. Save kind and id, "
            "then call muse_task_status for progress and artifact URLs. Pass an artifact's "
            "image_ref to reuse a generated image. For saved text or vision conversations, reuse user "
            "and send the new turn in prompt. Give each managed turn a request_id and reuse it only "
            "when retrying that turn. When supplying your own history, send all prior turns with their replies and images."
        ),
    )

    @server.tool(annotations=_SUBMIT)
    async def muse_chat(
        prompt: _Prompt,
        model: str | None = None,
        user: _User | None = None,
        history: _History | None = None,
        request_id: _RequestId | None = None,
    ) -> str:
        """Ask Muse to summarize, rewrite, translate, or otherwise process a text prompt."""
        return await chat.chat(prompt, model=model, user=user, history=history, request_id=request_id)

    @server.tool(annotations=_SUBMIT)
    async def muse_analyze_image(
        prompt: _Prompt,
        image: _ImageRef,
        model: str | None = None,
        user: _User | None = None,
        history: _History | None = None,
        request_id: _RequestId | None = None,
    ) -> str:
        """Answer a question about an image using Muse vision."""
        return await chat.chat(
            prompt, model=model, image=image, user=user, history=history, request_id=request_id
        )

    @server.tool(annotations=_SUBMIT)
    async def muse_generate_image(prompt: _Prompt, size: str | None = None) -> MediaTask:
        """Submit text-to-image generation. Size can be an aspect ratio like 1:1 or 16:9."""
        return await muse.submit_image(prompt, size)

    @server.tool(annotations=_SUBMIT)
    async def muse_edit_image(
        prompt: _Prompt,
        images: Annotated[list[_ImageRef], Field(min_length=1, max_length=4)],
        size: str | None = None,
    ) -> MediaTask:
        """Submit a redraw using one to four reference images. This generates a new image."""
        return await muse.submit_image(prompt, size, references=images)

    @server.tool(annotations=_SUBMIT)
    async def muse_generate_video(
        prompt: _Prompt,
        duration: Annotated[int, Field(ge=1, le=60)] = 5,
        size: str = "16:9",
        first_frame: _ImageRef | None = None,
    ) -> MediaTask:
        """Submit video generation from text or from a reference image as the first frame."""
        return await muse.submit_video(prompt, duration, size, first_frame)

    @server.tool(annotations=_READ)
    async def muse_task_status(kind: MediaKind, task_id: str) -> MediaTask:
        """Get the status, progress, and artifacts for a submitted Muse image or video task."""
        return await muse.task_status(kind, task_id)

    if search is not None:
        search_client = search

        @server.tool(annotations=_READ)
        async def muse_web_search(
            query: _Prompt, limit: Annotated[int, Field(ge=1, le=10)] = 5
        ) -> list[SearchHit]:
            """Search the web through the configured SearXNG instance and return source links."""
            return await search_searxng(search_client, query, limit)

    return server


class RequireBearer:
    """Require a separate static token on every HTTP MCP request."""

    def __init__(self, app: ASGIApp, token: str, history_admin_token: str = "") -> None:
        self.app = app
        self.expected = token.encode()
        self.admin_expected = history_admin_token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            expected = self.expected
            if get_route_path(scope).rstrip("/") == _HISTORY_ADMIN_PATH:
                expected = self.admin_expected
                if not expected:
                    await Response(status_code=404)(scope, receive, send)
                    return
            auth = Headers(scope=scope).get("authorization", "")
            scheme, _, credentials = auth.partition(" ")
            if scheme.lower() != "bearer" or not compare_digest(credentials.encode(), expected):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_http_app(
    server: MCPServer, token: str, *, store: ConversationStore | None = None,
    history_admin_token: str = "",
) -> ASGIApp:
    if not token:
        raise ValueError("MUSE_MCP_TOKEN is required for HTTP transport.")
    if history_admin_token and compare_digest(history_admin_token.encode(), token.encode()):
        raise ValueError("MUSE_MCP_ADMIN_TOKEN must differ from MUSE_MCP_TOKEN.")
    security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "muse-mcp:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )
    app = server.streamable_http_app(
        json_response=True, stateless_http=True, transport_security=security
    )
    if store is not None and history_admin_token:
        async def history_admin(request: Request) -> Response:
            headers = {"Cache-Control": "no-store"}
            try:
                if request.method == "PUT":
                    retention = HistoryRetention.model_validate(await request.json())
                    await asyncio.to_thread(store.set_retention, retention.retention_days)
                    return JSONResponse(retention.model_dump(), headers=headers)
                query = HistoryQuery.model_validate(dict(request.query_params))
                page = await asyncio.to_thread(store.list_conversations, offset=query.offset, limit=query.limit)
                return JSONResponse(page.model_dump(), headers=headers)
            except ValueError:
                return JSONResponse({"error": "Invalid history settings."}, status_code=400, headers=headers)
            except sqlite3.Error:
                log.exception("Could not manage MCP history")
                return JSONResponse({"error": "History storage unavailable."}, status_code=503, headers=headers)

        app.add_route(_HISTORY_ADMIN_PATH, history_admin, methods=["GET", "PUT"])
    return RequireBearer(app, token, history_admin_token)


def _base_url(value: str) -> str:
    url = httpx.URL(value)
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError("Service URLs must be HTTP(S) base URLs without credentials, query, or fragment.")
    return str(url).rstrip("/")


async def _prune_history(store: ConversationStore) -> None:
    while True:
        await asyncio.sleep(_PRUNE_INTERVAL)
        try:
            await asyncio.to_thread(store.prune)
        except sqlite3.Error:
            log.warning("Could not remove expired MCP history", exc_info=True)


async def _run(args: argparse.Namespace, api_key: str, token: str) -> None:
    muse_url = _base_url(os.environ.get("MUSE2API_URL", "http://127.0.0.1:18610"))
    media_base = os.environ.get("MUSE_MCP_MEDIA_BASE_URL")
    search_url = os.environ.get("MUSE_MCP_SEARXNG_URL")
    scope = sha256(f"{muse_url}\0{api_key}".encode()).hexdigest()
    store = await asyncio.to_thread(ConversationStore, args.history_path, scope)
    async with (
        httpx.AsyncClient(
            base_url=muse_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(120.0, connect=5.0),
            trust_env=False,
        ) as client,
        httpx.AsyncClient(
            base_url=_base_url(search_url) if search_url else "",
            timeout=15.0,
            trust_env=False,
        ) as search,
    ):
        server = create_server(
            MuseAPI(client, _base_url(media_base) if media_base else None, chat_timeout=args.chat_timeout),
            store,
            search=search if search_url else None,
            sync_limit=args.sync_limit,
            queue_timeout=args.queue_timeout,
        )
        prune = asyncio.create_task(_prune_history(store))
        try:
            if args.transport == "stdio":
                await server.run_stdio_async()
            else:
                app = create_http_app(
                    server, token, store=store,
                    history_admin_token=os.environ.get("MUSE_MCP_ADMIN_TOKEN", "").strip(),
                )
                await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()
        finally:
            prune.cancel()
            with suppress(asyncio.CancelledError):
                await prune


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18611)
    args = parser.parse_args()
    setup_logging(os.environ.get("MUSE_MCP_LOG_LEVEL", "INFO"))
    api_key = os.environ.get("MUSE2API_API_KEY", "").strip()
    token = os.environ.get("MUSE_MCP_TOKEN", "").strip()
    if not api_key:
        parser.error("MUSE2API_API_KEY is required.")
    if args.transport == "streamable-http" and not token:
        parser.error("MUSE_MCP_TOKEN is required for HTTP transport.")
    try:
        args.sync_limit = int(os.environ.get("MUSE_MCP_SYNC_CONCURRENCY", "1"))
        args.queue_timeout = float(os.environ.get("MUSE_MCP_SYNC_QUEUE_TIMEOUT", SYNC_QUEUE_TIMEOUT))
        args.chat_timeout = float(os.environ.get("MUSE_MCP_CHAT_TIMEOUT", CHAT_TIMEOUT))
    except ValueError:
        parser.error("Set MCP concurrency to an integer and queue and chat timeouts to seconds.")
    if args.sync_limit < 1 or not all(0 < timeout < float("inf") for timeout in (args.queue_timeout, args.chat_timeout)):
        parser.error("MCP concurrency and queue and chat timeouts must be positive and finite.")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    args.history_path = Path(
        os.environ.get("MUSE_MCP_HISTORY_DB") or state_home / "muse-mcp" / "history.sqlite3"
    ).expanduser()
    asyncio.run(_run(args, api_key, token))


if __name__ == "__main__":
    main()
