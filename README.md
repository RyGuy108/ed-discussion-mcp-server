# Ed Discussion MCP Server

A local Python MCP server for looking up course threads, staff clarifications, and announcements in Ed Discussion. Tools return excerpts with links to the original posts so readers can check the answer against the course discussion.

## How it works

[`server.py`](server.py) exposes tools over stdio. [`ed_api.py`](ed_api.py) limits outbound requests to four GET route patterns on Ed's regional hosts. [`ed_service.py`](ed_service.py) handles paging and clarification search, which prioritizes staff replies and distinguishes them from community answers. The server keeps no local post cache. Results are limited to what the configured token can see, which can include private threads on direct reads.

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
