# babasu

Local-first computer vision workbench: FastAPI + Jinja + SQLite (WAL mode), running on your desktop
or as a headless LAN server (`babasu serve`), with native CLI (`--json`), MCP (`/mcp`), and Agent
Skills for Claude Code, Claude Desktop, Codex, Cursor, and Antigravity.

## Setup

```sh
uv sync            # creates .venv with Python 3.12 and installs dependencies
```

## Run

```sh
uv run babasu                                   # desktop window (or browser)
uv run babasu serve --host 0.0.0.0 --port 8000  # headless LAN GPU server with bearer token auth
uv run uvicorn app.server:app --reload          # browser dev with auto-reload
```

## Connect an AI Agent (MCP & Skill)

```sh
# Claude Code (Streamable HTTP MCP)
claude mcp add --transport http babasu http://127.0.0.1:8000/mcp

# Install the babasu SKILL.md (claude, codex, cursor, antigravity)
uv run babasu skill install claude

# Or drive babasu directly from any terminal/agent with JSON output
uv run babasu status
uv run babasu datasets list
uv run babasu query --dataset 1 --where "labelled (car size:16..64)"
```

## Layout

```
run.py                  entry point (desktop / CLI)
app/
  cli.py                babasu, babasu serve, babasu mcp, babasu skill, JSON CLI commands
  config.py             window sizes, host, workspace paths, LAN auth token
  server.py             FastAPI app, auth & undo-action middleware, lifespan
  db.py                 SQLite WAL connection, migrations, trigger-based 30-day history
  datasets.py           datasets, Studio batches, annotations, stats, bulk changes
  media.py              content-addressed SHA-256 media store (same-drive hardlinks)
  runs.py               mozo workflow loading, validation, and background runs
  mcp.py                zero-dependency JSON-RPC 2.0 MCP server (POST /mcp)
  events.py             SSE live UI sync (/api/events) and open-view tracking (/api/view)
  skills/babasu/        installable SKILL.md for external coding agents
  routes/               HTML pages + /api JSON endpoints
  templates/            Jinja server-rendered templates & ui macros
  static/               CSS layers (tokens.css) + minimal ES modules + markinjs
```
