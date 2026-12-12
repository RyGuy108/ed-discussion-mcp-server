# Ed Discussion MCP Server

A Python MCP server for looking up course threads, staff clarifications, and announcements in Ed Discussion. Tools return excerpts with links to the original posts so readers can check the answer against the course discussion.

## How it works

[`server.py`](server.py) exposes tools over local stdio, or over streamable HTTP when hosted. [`ed_api.py`](ed_api.py) limits outbound requests to four GET route patterns on Ed's regional hosts. [`ed_service.py`](ed_service.py) handles paging and clarification search, which prioritizes staff replies and distinguishes them from community answers. The server keeps no local post cache. Results are limited to what the configured token can see, which can include private threads on direct reads.

## Set up

Use Python 3.11+ and an MCP client that supports stdio.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python smoke.py
```

The smoke command uses offline fixtures. On Windows, use `.venv\Scripts\python.exe` as the interpreter.

In your MCP client, use the absolute path to the virtual environment's Python executable as the command and the absolute path to `server.py` as its argument. Set `ED_API_TOKEN` through the client's secret environment using a [personal access token](https://edstem.org/us/settings/api-tokens). `ED_REGION` defaults to `us` and also accepts `eu` or `au`.

Try `list_courses` to find a course ID, `find_clarifications` to search for an answer, or `get_thread` to read the full discussion. Run `.venv/bin/python smoke.py --live` with a token to verify your account connection. The offline test suite runs with `.venv/bin/python -m unittest discover -v`.

## Host it (remote connector)

`python server.py --transport http` serves MCP at `/mcp` on `$PORT`, for use as a Claude custom connector or any remote MCP client. Every request needs a bearer token, and only you can get one.

The server is its own OAuth 2.1 authorization server ([`owner_auth.py`](owner_auth.py)): discovery metadata, dynamic client registration, S256 PKCE and rotating refresh tokens. When a client connects, you sign in on the server's page with the owner password. Only Claude's callback (`https://claude.ai/api/mcp/auth_callback`) and loopback callbacks can register. Clients, codes and tokens are signed rather than stored, so they survive restarts. Changing the owner password signs every client out. Five wrong passwords lock sign-in for 15 minutes.

| Variable | Value |
| - | - |
| `ED_API_TOKEN` | Your Ed personal access token (keep it in the host's secret store) |
| `ED_MCP_OWNER_PASSWORD` | A long password you choose, 16+ characters (secret) |
| `ED_MCP_PUBLIC_URL` | The server's https origin with no path, e.g. `https://ed-mcp-123456789.us-central1.run.app` |
| `ED_REGION` | Optional: `us` (default), `eu` or `au` |
| `ED_MCP_EXTRA_REDIRECT_URIS` | Optional: space-separated extra OAuth redirect URIs to allow |

The [`Dockerfile`](Dockerfile) runs hosted mode and works on Google Cloud Run or any container host. Run a single instance: single-use codes, refresh-token rotation and the sign-in lockout are tracked in memory. In Claude, add a custom connector with the URL `ED_MCP_PUBLIC_URL` + `/mcp`, then sign in when asked.
