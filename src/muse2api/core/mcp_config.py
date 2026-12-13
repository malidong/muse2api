"""Default timeout budgets shared by the MCP companion and client downloads."""

SYNC_QUEUE_TIMEOUT = 300
CHAT_TIMEOUT = 600
CLIENT_TOOL_TIMEOUT = SYNC_QUEUE_TIMEOUT + CHAT_TIMEOUT + 60
