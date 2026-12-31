# olign-mcp

An MCP server for **olign**, Olewave's speech recognition and forced alignment API
for English, Spanish and Japanese. It lets an AI agent time every word and phone of a
recording, from a transcript it already has or, in English, from olign's own transcription. It works with the Claude API,
Claude Code, claude.ai, Claude Desktop, ChatGPT, the OpenAI Responses API, Codex,
LiveKit Agents, and any other client that speaks the Model Context Protocol.

LiveKit voice agents can also time what the *user* says in a call, turn by
turn, with [livekit-plugins-olign](https://github.com/olewave/livekit-plugins-olign).
It calls the API directly, since a call's audio is in the agent's memory and
not at a URL.

## What it is

olign has a public job API: `POST /olign/v1` to upload a recording,
`GET /olign/v1/{job_id}` to fetch the result. It is documented, with the
result's fields, in the [olign-client README](https://github.com/olewave/olign-client#curl).
This server wraps those two calls as two MCP tools.

| Tool | What it does |
|---|---|
| `align` | Submits a recording by `audio_url` (https, public hosts only), or by `audio_path` in local mode, with an optional transcript (`transcript` or `transcript_url`) and the API's options (`language`, `align_untranscribed`, `word_edges`, `timestamps`: `phone` for phones too, at twice the price). `language` is `en` (the default), `es` or `ja`. Spanish and Japanese need the transcript and at most 5 minutes of audio, and `align_untranscribed` is English only. It waits up to `wait_s` seconds (at most 90) and returns the words, pauses and phrases, or `running` with a `job_id` and `retry_after_s`. |
| `get_alignment` | Fetches a job by id, and waits up to `wait_s` for it if it is still running. Free. `detail` (`summary`, `words`, or `phones` for a job aligned with `timestamps="phone"`, which is then the default) and a time window (`from_s`, `to_s`) keep a long result small enough for a model's context. |

The caller's olign API key (`gvk_…`, made under **Profile → API keys** at
https://dashboard.olewave.com) is the bearer credential. The server passes it to
the v1 API as `X-API-Key`, so the account is checked and billed exactly as for
a direct API call. The server keeps no keys and no account state. What it adds
on top of v1:

- **A copy of each finished result for 24 hours.** v1 deletes a result once it
  has been fetched. The copy lets the agent ask again for another window or
  detail. Results are kept per key, so one caller never sees another's jobs.
- **No double billing.** The same audio, transcript and options from the same
  key within 24 hours returns the first job (`"reused": true`), unless that
  job failed.
- **A sign-in for the chat apps.** claude.ai and ChatGPT add a remote server
  only through OAuth. Its sign-in page asks for the caller's olign API key and
  checks it for free. The token the app gets is that key sealed with the
  server's secret, so the server still stores no keys. Deleting the key in the
  dashboard ends the token.
- **A free key check before any download.** A bad key is refused before the
  server fetches anything.
- **Replies that fit.** A reply over 60,000 characters (about 15,000 tokens)
  is replaced by a summary and a suggested window length.
- **A guarded URL fetch.** Only https, and only public addresses. The name is
  checked, then the address actually connected to, then every redirect. The
  limit is 100 MB, and nothing is kept after the upload.

## Use it

### Remote: one URL for every client

```bash
# Claude Code
claude mcp add --transport http olign https://api.olewave.com/olign/mcp \
  --header "Authorization: Bearer $OLIGN_KEY"
```

```python
# Claude API, MCP connector (beta mcp-client-2025-11-20)
mcp_servers=[{"type": "url", "name": "olign",
              "url": "https://api.olewave.com/olign/mcp",
              "authorization_token": OLIGN_KEY}],
tools=[{"type": "mcp_toolset", "mcp_server_name": "olign"}],
```

```python
# OpenAI Responses API
tools=[{"type": "mcp", "server_label": "olign",
        "server_url": "https://api.olewave.com/olign/mcp",
        "authorization": OLIGN_KEY,
        "require_approval": {"never": {"tool_names": ["get_alignment"]}}}]
```

```toml
# Codex, ~/.codex/config.toml
[mcp_servers.olign]
url = "https://api.olewave.com/olign/mcp"
bearer_token_env_var = "OLIGN_KEY"
```

```python
# LiveKit Agents (livekit-agents[mcp])
from livekit.agents import mcp
mcp_servers=[mcp.MCPServerHTTP("https://api.olewave.com/olign/mcp",
                               headers={"Authorization": f"Bearer {OLIGN_KEY}"},
                               client_session_timeout_seconds=100)]
```

LiveKit's default tool-call timeout is 5 s, shorter than `align` waits.

In claude.ai, Claude Desktop and ChatGPT, add a custom connector with the URL
`https://api.olewave.com/olign/mcp` and no client id. The app opens an Olign
page, where you paste your API key once. Claude Code can sign in the same way,
when you add the URL without a header.

### Local: files on your own machine

Local mode speaks MCP over stdin and stdout and takes the key from `OLIGN_KEY`.
`align` then also takes `audio_path`, and both tools take `out_path` to save
the whole v1 result to a file.

```bash
claude mcp add olign -e OLIGN_KEY="$OLIGN_KEY" -- uvx olign-mcp --stdio
```

Any other client runs the same command, `uvx olign-mcp --stdio`, with
`OLIGN_KEY` in its environment.

## Settings

| Variable | Default | What it sets |
|---|---|---|
| `OLIGN_API_BASE` | `https://api.olewave.com/olign/v1` | The v1 API to forward to. |
| `OLIGN_KEY` | none | Local mode only: the key to use. A remote caller's key always comes from its own `Authorization` header. |
| `OLIGN_MCP_CACHE` | `$TMPDIR/olign-mcp` (`/cache` in the image) | Where finished results and upload tickets are kept for 24 hours. |
| `OLIGN_MCP_PATH` | `/olign/mcp` | The MCP endpoint's path. |
| `OLIGN_MCP_ALLOWED_HOSTS` | `api.olewave.com,localhost:*,127.0.0.1:*` | `Host` values accepted (DNS-rebinding protection); any other gets `421`. |
| `OLIGN_MCP_ALLOWED_ORIGINS` | none | Browser origins accepted, for a browser-based client. |
| `OLIGN_MCP_MAX_REPLY_CHARS` | `60000` | The largest reply before it falls back to a summary. |
| `OLIGN_MCP_OAUTH_SECRET` | none | A Fernet key. Set it to offer the chat apps' sign-in. Changing it signs everyone out. |
| `OLIGN_MCP_PUBLIC_URL` | `https://api.olewave.com` | The public origin, for the sign-in's issuer and resource URLs. |
| `OLIGN_MCP_OAUTH_REDIRECT_HOSTS` | `claude.ai,claude.com,chatgpt.com` | The https hosts an app may return to after sign-in, besides loopback. |

## Develop

```bash
uv sync                  # Python 3.11+, mcp 2.x
uv run pytest            # the tools against a fake v1 gateway
uv run olign-mcp --port 8000    # remote mode on http://127.0.0.1:8000/olign/mcp
```

`requirements.lock` pins every dependency for the image. Regenerate it after
`uv lock` with `uv export --no-dev --no-emit-project -o requirements.lock`.

## Run your own

The image is the remote server: Streamable HTTP on port 8000 at `/olign/mcp`,
and `/healthz`. Mount a volume for the 24-hour copies, and list the host names
it may be reached by.

```bash
docker build -t olign-mcp .
docker run -p 8000:8000 -v olign-mcp-cache:/cache \
  -e OLIGN_MCP_ALLOWED_HOSTS="mcp.example.com,localhost:*" olign-mcp
```

## Layout

```
src/olign_mcp/server.py   the two tools, the key pass-through, the URL guard, the 24 h copy
src/olign_mcp/oauth.py    the chat apps' sign-in: OAuth 2.1, the token is the key sealed
tests/test_server.py      the tools against a fake v1 gateway
Dockerfile, requirements.lock
server.json               the MCP Registry entry, com.olewave/olign
```

## License

Apache 2.0, by Olewave, LLC.

<!-- mcp-name: com.olewave/olign -->
