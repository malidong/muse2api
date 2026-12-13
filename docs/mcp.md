# Muse MCP

Muse MCP is a separate process that calls the existing Muse2API HTTP service
with a regular client API key. Codex and Claude Code can use their own main
model while calling Muse tools. Antigravity can connect to the same endpoint.

## Dashboard access switch

Sign in to the Muse2API dashboard and open **Overview → MCP tool access**.
The switch is enabled by default and its state is saved in
`data/mcp-access.json` inside the Muse2API data volume. Changes apply to new
tool calls over both stdio and Streamable HTTP. Clients can stay connected
and calls already admitted can finish. The switch controls the companion's
tool access and the companion is started with the commands below.

Update both Muse2API and the companion before using the switch. The companion
checks `GET /mcp/status` with its regular Muse2API key for each call. Admin
clients use `GET /admin/mcp` and `PUT /admin/mcp` with
`{"enabled":false}` using the dashboard admin key.

In the same panel, **Client configuration** lets you choose a direct or
LiteLLM connection, enter the client-reachable endpoint, and set the LiteLLM
server alias when applicable. The panel remembers your export settings in
the browser. Download the Codex, Claude Code, or Antigravity file and merge
its Muse entry into your existing client configuration. The files contain
environment-variable references or placeholders for credentials. Concurrency,
the companion token, and SearXNG remain part of the companion deployment
configuration.

| Tool | Operation |
| --- | --- |
| `muse_chat` | Process text through Muse Chat Completions. |
| `muse_analyze_image` | Ask Muse a question about an image. |
| `muse_generate_image` | Submit text-to-image generation. |
| `muse_edit_image` | Submit a redraw conditioned on one to four reference images. |
| `muse_generate_video` | Submit text-to-video generation, optionally with a first frame. |
| `muse_task_status` | Query a submitted job using its `kind` and `id`. |
| `muse_web_search` | Search the web when a SearXNG instance is configured. |

## Conversations and concurrency

For a saved conversation, give `muse_chat` or `muse_analyze_image` a unique
`user` value, then reuse it with a new `prompt` each turn. The MCP server
loads earlier messages from SQLite, sends the complete `messages` array to
Muse2API, and saves the new user message and Muse reply together on success.
Muse2API can use that history to continue an existing browser thread.

```json
{
  "user": "demo-conversation",
  "request_id": "demo-turn-2",
  "prompt": "What did I ask you to remember?"
}
```

Use a fresh `user` for a new conversation. Omit both `user` and `history`
for a one-off call. For caller-managed history, send `history: []` on the
first call and all previous turns on every follow-up, including the exact
Muse replies and each prior image as `image` on its original turn. SQLite
stores the history only for managed conversations. Managed and manual calls
use separate upstream threads even when their tool arguments share the same
`user` string.

Give each managed turn a unique `request_id` within its conversation and
reuse it when retrying the same prompt, model, and image. Once the reply and
history are saved, a retry with that ID returns the saved reply without
sending a second turn. Caller-managed history and one-off calls omit
`request_id`.

A cancelled turn can be retried when the MCP server knows it never sent the
chat request. A capacity error is also retryable when Muse2API confirms that
it rejected the request before a browser attempt. This confirmation requires
the updated Muse2API gateway. If Muse may have received the turn and its
result is unknown, the managed conversation stays unresolved. Use a fresh
`user` to start over or explicitly supply the history you can confirm.

Managed conversations store an image copy with the turn. Later requests
continue to use that copy after the generated file or public URL expires.
When an image from older history has already expired, the original text is
preserved with an expired-image marker.

### Saved conversations and retention

The dashboard's **Overview → MCP tool access → Saved conversations** lists
the conversation ID, last used time, and whether a turn is pending. It shows
managed conversations for the companion's configured Muse2API URL and key.
Conversations expire after **7 days** without use by default. Set **Keep
after last use (days)** to another value, or use **0** to keep them
indefinitely. Saving a shorter period immediately removes expired
conversations and their saved retry replies. The companion also checks for
expired conversations on startup and every minute while it runs. An active
turn refreshes its activity timestamp. History from earlier releases receives
a last used timestamp at migration because those releases did not record it.

To connect the dashboard to the companion's history API, generate a separate
token such as with `openssl rand -hex 32`. Set it in the companion's
`.env.mcp` and in Muse2API's `.env` as shown below. Use the internal address
that Muse2API can reach. The default Compose setup shares a Docker network
with the companion.

```dotenv
# Companion .env.mcp
MUSE_MCP_ADMIN_TOKEN=REPLACE_WITH_A_SEPARATE_HISTORY_ADMIN_TOKEN
```

```dotenv
# Muse2API .env
MUSE2API_MCP_ADMIN_URL=http://muse-mcp:18611
MUSE2API_MCP_ADMIN_TOKEN=REPLACE_WITH_THE_SAME_HISTORY_ADMIN_TOKEN
```

Recreate both services to read the new settings. The history admin token is
used between services. MCP clients keep using their existing tool-access
token. The retention policy limits the history held by the companion's
SQLite database, including old credential scopes stored in the same volume.
Standalone stdio processes also expire history. To view their conversations
in the dashboard, the HTTP companion must use the same history database,
backend URL, and key as those stdio processes.

### Concurrency and media jobs

The server serializes calls with the same `user` and permits one text or
vision call in flight per MCP process by default. Set
`MUSE_MCP_SYNC_CONCURRENCY` to adjust the limit and
`MUSE_MCP_SYNC_QUEUE_TIMEOUT` to adjust the total time allowed to wait for a
slot and the conversation lock. The default wait is five seconds. A second
MCP process using the same SQLite file receives a busy error for a managed
conversation that is already in progress. Search,
media submission and media status calls run independently of those slots.

In a live smoke test, wait for each media job to finish before submitting the
next one so it does not compete for the same browser account.

Image and video submissions return immediately. Use `muse_task_status` every
few seconds while a task is `queued` or `running`. Success includes artifact
URLs. Failure includes the upstream task error. Submit again only if a new
generation is intended.

Image inputs accept a public HTTP(S) URL, an image data URL, or the
`image_ref` returned with a Muse image artifact. An `image_ref` lets Muse pass
an existing image to analysis, redraw, or video tools without giving the agent
access to the Docker network. Video tooling covers generation. Audio,
editing a video file, and analyzing a video file need their own backend.

## Run locally over stdio

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[mcp]'
.venv/bin/muse-mcp
```

Export `MUSE2API_API_KEY` to the process launching the MCP server.
`MUSE2API_URL` defaults to `http://127.0.0.1:18610`. The SQLite file defaults to
`$XDG_STATE_HOME/muse-mcp/history.sqlite3`, or
`~/.local/state/muse-mcp/history.sqlite3` if `XDG_STATE_HOME` is unset. Set
`MUSE_MCP_HISTORY_DB` to use another path.

### Codex over stdio

Add this entry to `~/.codex/config.toml`:

```toml
[mcp_servers.muse]
command = "/absolute/path/to/muse_mcp/.venv/bin/muse-mcp"
env_vars = ["MUSE2API_API_KEY"]
tool_timeout_sec = 130
```

### Claude Code over stdio

Run this from a shell that has `MUSE2API_API_KEY` exported:

```sh
claude mcp add --transport stdio muse -- /absolute/path/to/muse_mcp/.venv/bin/muse-mcp
```

### Antigravity over stdio

Add this entry to your personal `mcp_config.json`. The
[Antigravity configuration guide](https://antigravity.google/docs/mcp/?tab=ide)
shows how to open this file from the app.

```json
{
  "mcpServers": {
    "muse": {
      "command": "/absolute/path/to/muse_mcp/.venv/bin/muse-mcp",
      "env": {
        "MUSE2API_API_KEY": "REPLACE_WITH_YOUR_MUSE2API_CLIENT_KEY"
      }
    }
  }
}
```

## Streamable HTTP beside the existing deployment

Create a local `.env.mcp` in the checkout with the following settings.
Use a regular Muse2API client key and generate an independent MCP token,
for example with `openssl rand -hex 32`.

```dotenv
MUSE2API_API_KEY=
MUSE_MCP_TOKEN=
MUSE_MCP_MEDIA_BASE_URL=http://127.0.0.1:18610
```

```sh
docker compose --env-file .env.mcp -f compose.mcp.yml up -d --build
```

The companion container joins the existing `muse2api_default` Docker network
and publishes `http://127.0.0.1:18611/mcp` on the host. Its SQLite history lives
in the Compose `history` volume and survives container replacement. The
history is scoped to the configured Muse2API URL and API key. Clients sharing
the MCP bearer token share access to that history, so use separate keys and
service instances when clients require separate access. Override
`MUSE2API_NETWORK` or `MUSE2API_URL` for a differently named deployment.
HTTP clients send `Authorization: Bearer <MUSE_MCP_TOKEN>`. For agents on
other machines, set `MUSE_MCP_MEDIA_BASE_URL` to a Muse2API or media-proxy base
address they can reach. Muse2API media URLs act as download links.

## Connect MCP clients

The examples use the companion's default host endpoint
`http://127.0.0.1:18611/mcp`. Run the client on that host, use an SSH tunnel,
or configure the LiteLLM gateway below for clients on another machine. Use
the companion's `MUSE_MCP_TOKEN` as the HTTP bearer token.

To use the same local URL from another machine, open this tunnel on the client:

```sh
ssh -N -L 127.0.0.1:18611:127.0.0.1:18611 user@your-muse-host
```

### Codex

Add this entry to `~/.codex/config.toml` and export `MUSE_MCP_TOKEN` in the
environment that launches Codex. Use `codex mcp list` or `/mcp` to check the
connection. [Codex MCP documentation](https://developers.openai.com/codex/mcp)

```toml
[mcp_servers.muse]
url = "http://127.0.0.1:18611/mcp"
bearer_token_env_var = "MUSE_MCP_TOKEN"
tool_timeout_sec = 130
```

### Claude Code

Add this entry to the project's `.mcp.json` and export `MUSE_MCP_TOKEN` in
the environment that launches Claude Code. Use `/mcp` to check the
connection. [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "muse": {
      "type": "http",
      "url": "http://127.0.0.1:18611/mcp",
      "headers": {
        "Authorization": "Bearer ${MUSE_MCP_TOKEN}"
      }
    }
  }
}
```

### Antigravity

Open **MCP Servers → Manage MCP Servers → View raw config** in the IDE, or
use **Copy Config File Path** in the app's MCP Servers section. Merge the
following entry into your personal `mcp_config.json` and reload the server
configuration. If your current Antigravity entry launches
`muse_mcp_server.py`, replace that entry with this companion connection to
use the dashboard switch. [Antigravity MCP documentation](https://antigravity.google/docs/mcp/?tab=ide)

```json
{
  "mcpServers": {
    "muse": {
      "serverUrl": "http://127.0.0.1:18611/mcp",
      "headers": {
        "Authorization": "Bearer REPLACE_WITH_YOUR_MCP_TOKEN"
      },
      "timeoutSeconds": 130
    }
  }
}
```

### Through LiteLLM

The existing host-networked LiteLLM can register the companion endpoint with
a separate upstream token. Example showing only the Muse server entry:

```yaml
mcp_servers:
  muse:
    url: http://127.0.0.1:18611/mcp
    transport: http
    auth_type: bearer_token
```

Clients connect to the LiteLLM server-specific URL `/muse/mcp`, using a
LiteLLM key with access to that server. For any of the clients above, point
the entry at `https://<litellm-host>/muse/mcp` and use these two headers in
place of the direct companion authorization. Keep the appropriate URL
property for each client. [LiteLLM MCP authentication](https://docs.litellm.ai/docs/mcp_config_reference)

```text
x-litellm-api-key: Bearer <LITELLM_KEY>
x-mcp-muse-authorization: Bearer <MUSE_MCP_TOKEN>
```

In Codex, remove `bearer_token_env_var` for the gateway entry and use
`env_http_headers`:

```toml
[mcp_servers.muse.env_http_headers]
"x-litellm-api-key" = "MUSE_LITELLM_AUTHORIZATION"
"x-mcp-muse-authorization" = "MUSE_UPSTREAM_AUTHORIZATION"
```

Set both environment variables to their full header values, including the
`Bearer ` prefix. Claude Code and Antigravity use their `headers` JSON map.

## Search

Set `MUSE_MCP_SEARXNG_URL` to a reachable SearXNG instance with
[`json` search format enabled](https://docs.searxng.org/dev/search_api.html).
The tool is advertised only when the URL is configured. Search requests use
their own HTTP client and carry no Muse2API credentials.
