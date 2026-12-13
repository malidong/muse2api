"""Dashboard control and admission status for the Muse MCP companion."""

from __future__ import annotations

import json
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Depends, Query, Response
from httpx import AsyncClient, HTTPError, InvalidURL
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, StrictBool

from ...core.mcp_history_models import HISTORY_PAGE_SIZE, HistoryPage, HistoryRetention
from ...errors import InvalidRequest, Muse2APIError
from ...services.container import Services
from ..deps import get_services, require_admin_key, require_api_key

router = APIRouter(tags=["mcp"])
_HistoryResponse = TypeVar("_HistoryResponse", HistoryPage, HistoryRetention)


class HistoryUnavailable(Muse2APIError):
    status_code = 503
    code = "mcp_history_unavailable"


class MCPAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class MCPClientConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: AnyHttpUrl
    connection: Literal["direct", "litellm"] = "direct"
    alias: str = Field(default="muse", pattern=r"^[A-Za-z0-9_-]{1,64}$")


async def _history_request(
    svc: Services, method: str, schema: type[_HistoryResponse],
    *, params: dict[str, int] | None = None, json_body: dict[str, int] | None = None,
) -> _HistoryResponse:
    settings = svc.settings
    if not (settings.mcp_admin_url and settings.mcp_admin_token):
        raise HistoryUnavailable("Set MUSE2API_MCP_ADMIN_URL and MUSE2API_MCP_ADMIN_TOKEN to manage MCP history.")
    try:
        async with AsyncClient(
            base_url=settings.mcp_admin_url,
            headers={"Authorization": f"Bearer {settings.mcp_admin_token}"},
            timeout=10.0,
            trust_env=False,
        ) as client:
            upstream = await client.request(method, "/admin/history", params=params, json=json_body)
            upstream.raise_for_status()
            return schema.model_validate(upstream.json())
    except (HTTPError, InvalidURL, ValueError):
        raise HistoryUnavailable("Could not reach the MCP history service. Check the internal URL and admin token.") from None


@router.get("/admin/mcp/history", dependencies=[Depends(require_admin_key)])
async def list_history(
    svc: Annotated[Services, Depends(get_services)], response: Response,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = HISTORY_PAGE_SIZE,
) -> HistoryPage:
    response.headers["Cache-Control"] = "no-store"
    return await _history_request(svc, "GET", HistoryPage, params={"offset": offset, "limit": limit})


@router.put("/admin/mcp/history", dependencies=[Depends(require_admin_key)])
async def set_history_retention(
    body: HistoryRetention, svc: Annotated[Services, Depends(get_services)], response: Response,
) -> HistoryRetention:
    response.headers["Cache-Control"] = "no-store"
    return await _history_request(svc, "PUT", HistoryRetention, json_body={"retention_days": body.retention_days})


@router.post("/admin/mcp/config/{client}", dependencies=[Depends(require_admin_key)])
def download_config(
    client: Literal["claude", "antigravity", "codex"], body: MCPClientConfig,
) -> Response:
    url = body.endpoint
    if any(value is not None for value in (url.username, url.password, url.query, url.fragment)):
        raise InvalidRequest("Use an MCP endpoint without credentials, a query string, or a fragment.")
    gateway = body.connection == "litellm"
    auth_header = f"x-mcp-{body.alias}-authorization"
    filename = f"muse-{client}.json"
    media_type = "application/json"
    if client == "codex":
        lines = ["[mcp_servers.muse]", f"url = {json.dumps(str(url))}", "tool_timeout_sec = 130"]
        if gateway:
            lines += [
                "", "[mcp_servers.muse.env_http_headers]",
                '"x-litellm-api-key" = "MUSE_LITELLM_AUTHORIZATION"',
                f'"{auth_header}" = "MUSE_UPSTREAM_AUTHORIZATION"',
            ]
        else:
            lines.append('bearer_token_env_var = "MUSE_MCP_TOKEN"')
        content = "\n".join(lines) + "\n"
        filename = "muse-codex.toml"
        media_type = "application/toml"
    else:
        entry: dict[str, str | int]
        if client == "claude":
            entry = {"type": "http", "url": str(url)}
            headers = (
                {"x-litellm-api-key": "${MUSE_LITELLM_AUTHORIZATION}",
                 auth_header: "${MUSE_UPSTREAM_AUTHORIZATION}"}
                if gateway else {"Authorization": "Bearer ${MUSE_MCP_TOKEN}"}
            )
        else:
            entry = {"serverUrl": str(url), "timeoutSeconds": 130}
            headers = (
                {"x-litellm-api-key": "Bearer REPLACE_WITH_YOUR_LITELLM_KEY",
                 auth_header: "Bearer REPLACE_WITH_YOUR_MCP_TOKEN"}
                if gateway else {"Authorization": "Bearer REPLACE_WITH_YOUR_MCP_TOKEN"}
            )
        content = json.dumps({"mcpServers": {"muse": {**entry, "headers": headers}}}, indent=2) + "\n"
    return Response(
        content, media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


def _access_path(svc: Services) -> Path:
    return svc.settings.data_dir / "mcp-access.json"


@router.get("/mcp/status", dependencies=[Depends(require_api_key)])
@router.get("/admin/mcp", dependencies=[Depends(require_admin_key)])
def get_access(svc: Annotated[Services, Depends(get_services)], response: Response) -> MCPAccess:
    response.headers["Cache-Control"] = "no-store"
    try:
        return MCPAccess.model_validate_json(_access_path(svc).read_bytes())
    except FileNotFoundError:
        return MCPAccess(enabled=True)
    except (ValueError, OSError):
        raise Muse2APIError("Could not read MCP access settings.", code="mcp_access_unavailable") from None


@router.put("/admin/mcp", dependencies=[Depends(require_admin_key)])
def set_access(
    body: MCPAccess, svc: Annotated[Services, Depends(get_services)], response: Response
) -> MCPAccess:
    path = _access_path(svc)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(body.model_dump_json())
        temporary.replace(path)
    except OSError:
        raise Muse2APIError("Could not save MCP access settings.", code="mcp_access_unavailable") from None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    response.headers["Cache-Control"] = "no-store"
    return body
