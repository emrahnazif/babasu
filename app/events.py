"""Live UI sync (SSE) and open-view tracking.

Keeps external agents (CLI / MCP) and the open browser window in sync:
- Browser pages report their active route/filter via POST /api/view; GET /api/view answers it with
  a workspace summary, so agents know what the user is looking at right now.
- When an MCP call changes the user's data, publish() pushes a lightweight event over
  GET /api/events so open pages refresh and show a toast with Undo.
"""

import asyncio
import json
import re
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from app import db, history, jobs, vision
from app.routes import UI_ONLY

router = APIRouter()

_lock = threading.Lock()
_subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
_open_view: dict = {"path": "/", "title": "", "dataset_id": None, "media_id": None, "where": "", "updated_at": None}
_agent_state: dict = {"client": None, "tool": None}

_DATASET_RE = re.compile(r"^/datasets/(\d+)\b")
_IMAGE_RE = re.compile(r"^/images/(\d+)\b")


def set_open_view(path: str, title: str = "", where: str = "") -> None:
    """Record the page currently open in the user's browser."""
    clean = path.split("?")[0]
    ds = _DATASET_RE.match(clean)
    img = _IMAGE_RE.match(clean)
    view = {
        "path": path,
        "title": title,
        "dataset_id": int(ds.group(1)) if ds else None,
        "media_id": int(img.group(1)) if img else None,
        "where": where,
        "updated_at": datetime.now(UTC).strftime(db.TIME),
    }
    with _lock:
        _open_view.update(view)


def get_open_view() -> dict:
    with _lock:
        return dict(_open_view)


def record_agent(client: str | None = None, tool: str | None = None) -> None:
    """Track the MCP client and the tool it is running, and tell open pages."""
    with _lock:
        if client:
            _agent_state["client"] = client
        _agent_state["tool"] = tool
        snapshot = dict(_agent_state)
    publish({"type": "agent", **snapshot})


def agent_status() -> dict:
    with _lock:
        return dict(_agent_state)


def publish(event: dict) -> None:
    """Broadcast an event dict to every open SSE subscriber (safe from any thread)."""
    message = f"data: {json.dumps(event)}\n\n"
    with _lock:
        targets = list(_subscribers)
    for loop, q in targets:
        try:
            loop.call_soon_threadsafe(q.put_nowait, message)
        except RuntimeError:
            pass


def notify_action(action_id: str, label: str | None = None) -> None:
    """If `action_id` wrote to history, broadcast a `changed` SSE event with affected dataset/media ids."""
    with closing(db.connect()) as conn:
        done = history.actions(conn, limit=1, action_id=action_id)
        if not done:
            return
        rows = conn.execute("SELECT DISTINCT tbl, key FROM history WHERE action_id = ?", (action_id,)).fetchall()
        dataset_ids: set[int] = set()
        media_ids: set[int] = set()
        for row in rows:
            key = json.loads(row["key"])
            if row["tbl"] == "dataset" and "id" in key:
                dataset_ids.add(int(key["id"]))
            elif row["tbl"] == "media" and "id" in key:
                media_ids.add(int(key["id"]))
        if media_ids:
            for r in conn.execute(
                "SELECT DISTINCT dataset_id FROM media WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(media_ids)),),
            ):
                dataset_ids.add(int(r[0]))
    publish({
        "type": "changed",
        "action_id": action_id,
        "label": label or done[0]["label"],
        "changed": done[0]["changed"],
        "dataset_ids": sorted(dataset_ids),
        "media_ids": sorted(media_ids),
    })


async def _stream() -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    entry = (loop, q)
    with _lock:
        _subscribers.append(entry)
    try:
        yield f"data: {json.dumps({'type': 'agent', **agent_status()})}\n\n"
        while True:
            try:
                yield await asyncio.wait_for(q.get(), timeout=25.0)
            except TimeoutError:
                yield ": keepalive\n\n"
    finally:
        with _lock:
            _subscribers.remove(entry)


class OpenViewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    title: str = ""
    where: str = ""


@router.post("/api/view", status_code=204, tags=[UI_ONLY])
def report_view(view: OpenViewIn) -> None:
    """Called once on page load by js/events.js so external agents know what is open."""
    set_open_view(view.path, view.title, view.where)


@router.get("/api/view")
def open_view(conn: Annotated[sqlite3.Connection, Depends(db.get)]) -> dict:
    """What the user has open in babasu (page, dataset, media item, filter), with workspace counts:
    datasets, batches, active jobs and the loaded models."""
    counts = dict(conn.execute("SELECT kind, count(*) FROM dataset GROUP BY kind").fetchall())
    active = conn.execute(f"SELECT count(*) FROM job WHERE status IN {jobs.ACTIVE}").fetchone()[0]
    return {
        "open_view": get_open_view(),
        "datasets": counts.get("dataset", 0),
        "batches": counts.get("batch", 0),
        "active_jobs": active,
        "loaded_models": vision.loaded(),
    }


@router.get("/api/events", tags=[UI_ONLY])
def event_stream() -> StreamingResponse:
    """Server-Sent Events stream for live UI refresh when MCP changes data."""
    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
