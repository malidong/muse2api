"""HTTP adapters used by the Muse MCP service."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .core.mcp_config import CHAT_TIMEOUT
from .core.media import load_image_ref
from .errors import InvalidRequest

log = logging.getLogger(__name__)

MediaKind = Literal["image", "video"]
_TASK_PATH = {"image": "/v1/images/generations", "video": "/v1/videos"}
_MEDIA_NAME = re.compile(r"(?:img|vid)_[a-f0-9]{16}\.[a-z0-9]+")
_IMAGE_NAME = re.compile(r"img_[a-f0-9]{16}\.(?:png|jpg|webp|gif)")
_MEDIA_REF = "muse-media:"
_MAX_IMAGE_BYTES = 20 * 1024 * 1024


class ChatTurn(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str
    image: str | None = Field(
        default=None, description="Original image URL, data URL, or Muse image_ref, if used in this turn."
    )


class MediaArtifact(BaseModel):
    url: str
    image_ref: str | None = None
    mime: str | None = None
    width: int | None = None
    height: int | None = None


class MediaTask(BaseModel):
    id: str
    kind: MediaKind
    status: str
    progress: float | None = None
    model: str | None = None
    artifacts: list[MediaArtifact]
    error: dict[str, Any] | None = None


class SearchHit(BaseModel):
    title: str
    url: str
    snippet: str


class MuseChatOutcomeUnknown(ToolError):
    """Muse might have received the chat turn even though the reply is unavailable."""


class _RejectedChat(ToolError):
    """The gateway confirmed that the browser did not submit a chat turn."""


class MuseImageExpired(ToolError):
    """A referenced image no longer exists."""


def _safe_chat_rejection(response: httpx.Response) -> bool:
    expected = {503: "no_account_available", 504: "upstream_timeout"}.get(response.status_code)
    if expected is None:
        return False
    try:
        error = response.json()["error"]
        return error["code"] == expected and error.get("retry_safe") is True
    except (ValueError, TypeError, KeyError):
        return False


class MuseAPI:
    def __init__(
        self, client: httpx.AsyncClient, media_base_url: str | None = None, *, chat_timeout: float = CHAT_TIMEOUT,
    ) -> None:
        self.client = client
        self.media_base_url = media_base_url
        self.chat_timeout = chat_timeout

    async def _request(
        self, method: str, path: str, *, chat: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        request_id = uuid4().hex
        if method == "POST":
            log.info("mcp_backend_submit request_id=%s route=%s", request_id, path)
        try:
            response = await self.client.request(method, path, headers={"X-Request-ID": request_id}, **kwargs)
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as exc:
            message = f"Muse2API returned HTTP {exc.response.status_code} for {method} {path}."
            safe_rejection = chat and _safe_chat_rejection(exc.response)
            log.warning("mcp_backend_http_error request_id=%s route=%s status=%s retry_safe=%s",
                        request_id, path, exc.response.status_code, safe_rejection)
            if safe_rejection:
                raise _RejectedChat(message) from None
            if chat and exc.response.status_code >= 500:
                raise MuseChatOutcomeUnknown(f"{message} The chat outcome is unknown.") from None
            raise ToolError(message) from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            log.warning("mcp_backend_transport_error request_id=%s route=%s type=%s",
                        request_id, path, type(exc).__name__)
            message = f"Could not connect to Muse2API for {method} {path}."
            raise ToolError(message) from None
        except httpx.RequestError as exc:
            log.warning("mcp_backend_transport_error request_id=%s route=%s type=%s",
                        request_id, path, type(exc).__name__)
            if chat:
                raise MuseChatOutcomeUnknown(
                    "Muse2API did not return a chat reply. The chat outcome is unknown."
                ) from None
            message = f"Muse2API request failed for {method} {path}."
            raise ToolError(message) from None
        except ValueError:
            log.warning("mcp_backend_invalid_json request_id=%s route=%s", request_id, path)
            if chat:
                raise MuseChatOutcomeUnknown(
                    "Muse2API returned invalid chat JSON. The chat outcome is unknown."
                ) from None
            raise ToolError("Muse2API returned invalid JSON.") from None
        except asyncio.CancelledError:
            if method == "POST":
                log.info("mcp_backend_cancelled request_id=%s route=%s", request_id, path)
            raise
        if not isinstance(result, dict):
            if chat:
                raise MuseChatOutcomeUnknown("Muse2API returned an unexpected chat response.")
            raise ToolError("Muse2API returned an unexpected response.")
        return result

    async def require_tool_access(self) -> None:
        try:
            status = await self._request("GET", "/mcp/status", timeout=5.0)
        except ToolError as exc:
            raise ToolError(f"Could not check Muse MCP access. {exc}") from None
        if status.get("enabled") is False:
            raise ToolError("Muse MCP tool access is disabled in the Muse2API dashboard.")
        if status.get("enabled") is not True:
            raise ToolError("Muse2API returned an invalid MCP access setting.")

    async def image_reference(self, reference: str) -> str:
        # Only our own artifact IDs cause a local fetch. Public URLs are resolved by Muse2API.
        if not reference.startswith(_MEDIA_REF):
            if reference.startswith(("https://", "http://", "data:image/")):
                return reference
            raise ToolError("Use a public image URL, an image data URL, or a Muse image_ref.")
        name = reference.removeprefix(_MEDIA_REF)
        if not _IMAGE_NAME.fullmatch(name):
            raise ToolError("Invalid Muse image_ref.")
        try:
            async with self.client.stream("GET", f"/v1/media/{name}") as response:
                response.raise_for_status()
                mime = response.headers.get("content-type", "").split(";", 1)[0]
                if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                    raise ToolError("Muse artifact is not a supported image.")
                image = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    image.extend(chunk)
                    if len(image) > _MAX_IMAGE_BYTES:
                        raise ToolError("Muse image exceeds 20 MiB.")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 410):
                raise MuseImageExpired("Could not read the Muse image artifact. It has expired.") from None
            raise ToolError("Could not read the Muse image artifact.") from None
        except httpx.RequestError:
            raise ToolError("Could not read the Muse image artifact. It may have expired.") from None
        return f"data:{mime};base64,{base64.b64encode(image).decode('ascii')}"

    async def snapshot_image(self, reference: str) -> str:
        """Store a self-contained copy of an image for managed chat history."""
        resolved = await self.image_reference(reference)
        if resolved.startswith("data:image/"):
            return resolved
        try:
            image, mime = await load_image_ref(resolved)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 410):
                raise MuseImageExpired("The public image is no longer available.") from None
            raise ToolError("Could not retrieve the public image.") from None
        except (httpx.RequestError, InvalidRequest):
            raise ToolError("Could not retrieve the public image.") from None
        if not re.fullmatch(r"image/[a-zA-Z0-9.+-]+", mime):
            raise ToolError("The public URL did not return an image.")
        return f"data:{mime};base64,{base64.b64encode(image).decode('ascii')}"

    async def _chat_message(self, turn: ChatTurn) -> dict[str, Any]:
        content: str | list[dict[str, Any]] = turn.content
        if turn.image is not None:
            content = [
                {"type": "text", "text": turn.content},
                {"type": "image_url", "image_url": {"url": await self.image_reference(turn.image)}},
            ]
        return {"role": turn.role, "content": content}

    async def chat(
        self,
        prompt: str,
        model: str | None = None,
        image: str | None = None,
        user: str | None = None,
        history: list[ChatTurn] | None = None,
    ) -> str:
        payload = await self.prepare_chat(prompt, model, image, user, history)
        return await self.send_chat(payload)

    async def prepare_chat(
        self, prompt: str, model: str | None, image: str | None, user: str | None,
        history: list[ChatTurn] | None,
    ) -> dict[str, Any]:
        messages = [await self._chat_message(turn) for turn in (history or ())]
        messages.append(await self._chat_message(ChatTurn(role="user", content=prompt, image=image)))
        payload: dict[str, Any] = {
            "model": model, "messages": messages, "stream": False,
        }
        if user:
            payload["user"] = user
        return payload

    async def send_chat(self, payload: dict[str, Any]) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.chat_timeout
        for attempt in range(2):
            remaining = deadline - loop.time()
            try:
                response = await asyncio.wait_for(
                    self._request(
                        "POST", "/v1/chat/completions", chat=True, json=payload,
                        timeout=httpx.Timeout(remaining, connect=min(5.0, remaining)),
                    ),
                    timeout=remaining,
                )
            except _RejectedChat:
                if attempt or deadline - loop.time() <= 1.0:
                    raise
                log.info("mcp_chat_retry reason=confirmed_pre_submit_rejection")
                continue
            except (TimeoutError, asyncio.TimeoutError):
                raise MuseChatOutcomeUnknown("Muse2API chat timed out. The chat outcome is unknown.") from None
            return self._chat_answer(response)
        raise AssertionError("chat retry loop exhausted")

    @staticmethod
    def _chat_answer(response: dict[str, Any]) -> str:
        try:
            answer = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise MuseChatOutcomeUnknown("Muse2API returned an unexpected chat response.") from None
        if not isinstance(answer, str) or not answer.strip():
            raise MuseChatOutcomeUnknown("Muse2API returned no chat text.")
        return answer

    def _artifact(self, item: dict[str, Any]) -> MediaArtifact:
        url = item["url"]
        _, media_path, name = urlsplit(url).path.rpartition("/v1/media/")
        owned = bool(media_path and _MEDIA_NAME.fullmatch(name))
        if owned and self.media_base_url:
            url = f"{self.media_base_url}{media_path}{name}"
        return MediaArtifact(
            url=url,
            image_ref=f"{_MEDIA_REF}{name}" if owned and _IMAGE_NAME.fullmatch(name) else None,
            mime=item.get("mime"),
            width=item.get("width"),
            height=item.get("height"),
        )

    def _task(self, kind: MediaKind, data: dict[str, Any]) -> MediaTask:
        result = data.get("result") or {}
        items = result.get("data", []) if kind == "image" else [result]
        return MediaTask(
            id=data["id"],
            kind=kind,
            status=data["status"],
            progress=data.get("progress"),
            model=data.get("model"),
            artifacts=[self._artifact(item) for item in items if item.get("url")],
            error=data.get("error"),
        )

    async def submit_image(
        self, prompt: str, size: str | None, references: list[str] | None = None
    ) -> MediaTask:
        payload: dict[str, Any] = {"prompt": prompt, "size": size, "async": True}
        if references:
            payload["image"] = [await self.image_reference(reference) for reference in references]
        return self._task("image", await self._request("POST", _TASK_PATH["image"], json=payload))

    async def submit_video(
        self, prompt: str, duration: int, size: str, first_frame: str | None
    ) -> MediaTask:
        payload = {"prompt": prompt, "duration": duration, "size": size}
        if first_frame is not None:
            payload["image"] = await self.image_reference(first_frame)
        return self._task("video", await self._request("POST", _TASK_PATH["video"], json=payload))

    async def task_status(self, kind: MediaKind, task_id: str) -> MediaTask:
        if not re.fullmatch(r"task_[a-f0-9]+", task_id):
            raise ToolError("Invalid Muse task ID.")
        data = await self._request("GET", f"{_TASK_PATH[kind]}/{task_id}")
        return self._task(kind, data)


async def search_searxng(client: httpx.AsyncClient, query: str, limit: int) -> list[SearchHit]:
    try:
        response = await client.get("/search", params={"q": query, "format": "json"})
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPStatusError as exc:
        message = f"SearXNG returned HTTP {exc.response.status_code}. Check that JSON search is enabled."
        raise ToolError(message) from None
    except (httpx.RequestError, ValueError):
        raise ToolError("Could not read SearXNG search results.") from None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise ToolError("SearXNG returned an unexpected response.")
    return [
        SearchHit(title=item.get("title") or item["url"], url=item["url"], snippet=item.get("content") or "")
        for item in results
        if isinstance(item, dict) and str(item.get("url", "")).startswith(("https://", "http://"))
    ][:limit]
