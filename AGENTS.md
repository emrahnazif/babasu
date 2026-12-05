# AGENTS.md: guide for AI agents working on babasu

babasu is a local-first computer vision platform: a desktop app and headless LAN server (`babasu serve`)
where people bring their images and videos, auto-annotate, run workflows, train, inspect mistakes,
and use finished models on their own hardware. External coding/chat agents (Claude Code, Claude Desktop,
Codex, Cursor, Antigravity) connect through the `babasu` CLI (`--json`), `SKILL.md`, and MCP (`/mcp`)
over the same API as the UI. Every decision here is judged by what is best for the people using the app.

The app is FastAPI + Jinja + SQLite (WAL mode), served by uvicorn in a browser or optional pywebview
window. Each CV layer uses a library we maintain:

| Library   | What babasu uses it for                                         |
|-----------|-----------------------------------------------------------------|
| mayaku    | training, evaluation, export                                    |
| mozo      | single inference & deployment runtime (models, workflows)       |
| pixelflow | one result format, drawing predictions and annotations          |
| markinjs  | the annotation editor                                           |

## Ownership

One agent session maintains each project, and only that session changes its repo.
You are the owner and long-term maintainer of babasu, and its design is up to you.

- You may read the other repos (`mayaku`, `mozo`, `pixelflow`, `markinjs`), for example to see what
  they offer. Never edit them, commit in them, or run git commands that write there.
- Find another project's session with `ListAgents`.
- babasu depends only on released packages from PyPI, never on a local checkout's unreleased code.

## Fix it where it belongs

When babasu needs something a library doesn't have, it goes into that library, not around it in
babasu. Never copy a library's code into babasu or patch around a missing feature.

A request says:
1. **What** is needed, as babasu would call it (`model.export("coreml", int8=True)`, not "Core ML support").
2. **Why**: the problem it solves for that library's users, not only for babasu.
3. **Proposed API**, if any, and what babasu does today without it.

All model loading, inference, and workflows run through `mozo` — one engine, zero duplicate runners.
A question about a model (formats, memory, speed, license) is answered from `mozo`, never from
papers or Hugging Face pages.

## Principles

- **Proper, simple solutions.** No hacks, no workarounds, no over-engineering. Build what the
  current feature needs.
- **Server-rendered, fast where CV needs speed.** Jinja renders pages on the server with plain CSS
  on design tokens (`tokens.css`). No heavy JS frameworks for simple UI chrome; small hand-written
  ES modules where a page needs interactivity, and focused vendored libraries in `app/static/vendor/`
  when one library does one exact job (`markinjs`).
- **API first, CLI & MCP first.** Anything the UI shows or changes goes through the `/api` layer;
  both `babasu` CLI (`--json`) and MCP (`POST /mcp` / `babasu mcp`) wrap that same layer, and live
  UI updates flow back over SSE (`/api/events`).
- **Local.** Data, models, and compute stay on the user's machine or local network.

## The UI

- Pages are built from Jinja macros in `app/templates/components.html`, imported as `ui`.
- A component shows everything it is given. To hide something, leave it out: no show/hide flags,
  no cutting text with "…".
- API answers are clean: no keys or nesting without a reason, one name per thing, raw values
  (ISO times, bytes), and actionable `422` error messages. Formatting happens in components.
- The macOS window keeps its native title bar.

## Workspace data

Until the first release, everything in the workspace (datasets, media, annotations, runs) is test
data. When a schema or format changes, change it cleanly: no fallbacks or compatibility shims for
existing workspace data. The exception is `settings.json`: ignore unknown keys safely and never
print it.

Tests never touch the real workspace: `tests/conftest.py` points `HOME` at a temporary folder
before the app is imported, and gives each test an empty workspace.

## Rules

- Never commit, push, tag, or release without the user asking. Never commit `todo.md` or `product.md`.
- Commit as the user only: no `Co-Authored-By` lines and no mention of AI/Claude. Small commits,
  one related change each.
- New dependencies need the user's approval. Bump pinned tools deliberately, never as a side effect.
- Numbers in docs, the README, and commit messages are measured, with the model, data, and
  hardware they came from.

## Docs

Website docs live in `docs/` and are published on https://emrah.fr/babasu/. Before writing or
changing anything in `docs/`, read `DOCS-GUIDE.md` and follow its rules. Agent skill instructions
live in `app/skills/babasu/SKILL.md`.

## Run

```bash
uv sync                                         # Python 3.12 venv with dependencies
uv run babasu                                   # desktop window (or browser if pywebview not installed)
uv run babasu serve --host 0.0.0.0 --port 8000  # headless LAN server (auto-generates bearer token)
uv run uvicorn app.server:app --reload          # browser dev with auto-reload
```

## Before you finish

```bash
uv run pytest -q
```

For a UI change, also open the page in the app and look at it. Show the test result; don't just
say it passed.

## Stop and ask the user

- New dependencies, or a JS library.
- Changes to the data model (new tables) or to how MCP/CLI tools are shaped.
- Commits, pushes, tags, releases, version numbers.
- Deleting or rewriting files or commits you did not make.
