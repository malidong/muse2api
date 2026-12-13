"""Shared response types for the MCP history management API."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 36500
HISTORY_PAGE_SIZE = 25


class HistoryRetention(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retention_days: Annotated[int, Field(strict=True, ge=0, le=MAX_RETENTION_DAYS)]


class SavedConversation(BaseModel):
    user: str
    last_used: float
    pending: bool


class HistoryPage(HistoryRetention):
    total: int
    conversations: list[SavedConversation]


class HistoryQuery(BaseModel):
    offset: int = Field(default=0, ge=0, le=2_147_483_647)
    limit: int = Field(default=HISTORY_PAGE_SIZE, ge=1, le=100)
