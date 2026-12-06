"""Zero-dependency Model Context Protocol (MCP) server over Streamable HTTP (POST /mcp).

Exposes 15 curated domain tools over babasu's existing API and database layer using direct
in-process ASGI dispatch (zero TestClient or extra HTTP dependencies). Every tool call runs
inside one `db.action("mcp", ...)`, so what it changes is undoable (`⌘Z`), and broadcasts
a live SSE update via `app.events` when it modifies user data.
"""

import base64
import json
import sqlite3
import threading
from contextlib import closing
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from PIL import Image
from starlette.concurrency import run_in_threadpool

from app import config, datasets, db, events, jobs, media
from app.routes import UI_ONLY

router = APIRouter(tags=[UI_ONLY])

PROTOCOL_VERSION = "2025-03-26"
_app: FastAPI | None = None
_CROP_MARGIN = 0.15


def setup(app: FastAPI) -> None:
    """Bind the FastAPI app for direct in-process ASGI dispatch (called once at startup)."""
    global _app
    _app = app


class McpToolError(Exception):
    """Actionable error returned to the MCP client with isError=True."""


async def _api(method: str, path: str, body: Any = None, params: dict | None = None) -> Any:
    """Call babasu's own FastAPI app directly over ASGI (preserving ContextVar and AUTH_TOKEN)."""
    assert _app is not None, "mcp.setup(app) was not called"
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    req_headers: list[tuple[bytes, bytes]] = [(b"accept", b"application/json")]
    if body is not None:
        req_headers.append((b"content-type", b"application/json"))
    if config.AUTH_TOKEN:
        req_headers.append((b"authorization", f"Bearer {config.AUTH_TOKEN}".encode("latin-1")))
    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    qs = urlencode(clean_params).encode("latin-1") if clean_params else b""

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": qs,
        "headers": req_headers,
        "server": ("babasu", 80),
        "client": ("127.0.0.1", 0),
    }

    sent = False
    status = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await _app(scope, receive, send)
    raw = b"".join(chunks)
    if status >= 400:
        text = raw.decode("utf-8", errors="replace")
        try:
            detail = json.loads(text).get("detail", text)
        except ValueError:
            detail = text
        if isinstance(detail, list):
            detail = "; ".join(f"{'.'.join(str(p) for p in d.get('loc', []))}: {d.get('msg')}" for d in detail)
        raise McpToolError(f"{status}: {detail}")
    return json.loads(raw) if raw else {"ok": True}


# --- Tool definitions (15 sharp, single-purpose domain tools) ---


TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_open_view",
        "description": "See what page, dataset, media item, and filter the user currently has open in babasu, plus workspace summary counts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_datasets",
        "description": "List curated datasets or Studio batches with image counts, class counts, and tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["dataset", "batch", "all"], "default": "dataset"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_dataset",
        "description": "Get one dataset or batch: metadata, classes, class statistics, and a filtered page of media.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "integer"},
                "where": {"type": "string", "description": "Filter grammar, e.g. 'labelled (car size:8..32) -person'."},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "images": {"type": "integer", "minimum": 0, "maximum": 100, "default": 24},
                "annotations": {"type": "boolean", "default": False},
                "include_stats": {"type": "boolean", "default": True},
            },
            "required": ["dataset_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "query_media",
        "description": "Query images/videos across one or all datasets using the filter grammar (?where=).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "integer"},
                "where": {"type": "string", "description": "Filter grammar, e.g. 'unlabelled', '(car w:<40)', 'objects:>5'."},
                "count": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "inspect_media",
        "description": "Read metadata and annotations for one image/video, optionally returning the image, an object crop, a box crop, or a video frame as visual JPEG content.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "media_id": {"type": "integer"},
                "include_image": {"type": "boolean", "default": True},
                "object": {"type": "integer", "minimum": 0, "description": "Annotation index to crop closely."},
                "box": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[x, y, w, h] in pixels."},
                "frame": {"type": "integer", "minimum": 0, "description": "Video frame index."},
            },
            "required": ["media_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_dataset",
        "description": "Create a new dataset or Studio batch, optionally copying existing filtered media into it (zero-copy SHA-256).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["dataset", "batch"], "default": "dataset"},
                "classes": {"type": "array", "items": {"type": "string"}},
                "copy_from": {
                    "type": "object",
                    "description": "Optional image selector: {dataset_id, where, count} or {media_ids}.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "import_media",
        "description": "Import local image/video files or folders into a dataset (runs as a tracked io job, hardlinking on the same volume). A COCO .json, YOLO .yaml, Pascal VOC .xml, a folder holding one, or a .zip of one brings its labels and splits too; the job result counts objects, parts_dropped and crowd_skipped.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "integer"},
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["dataset_id", "paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "export_dataset",
        "description": "Export a dataset's images (all, or those matching a filter) into a new or empty folder on this computer, as a tracked io job. coco or yolo: the images (hardlinked on the same drive, under their own names) with boxes, outlines and keypoints, by split; videos are left out. csv: annotations.csv, one row per object (box x, y, w, h in pixels). Follow the job for images, objects and where it wrote.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "integer"},
                "path": {"type": "string", "description": "A new or empty folder, e.g. ~/Desktop/potholes-export."},
                "format": {"type": "string", "enum": ["coco", "yolo", "csv"], "default": "coco"},
                "where": {"type": "string", "description": "Filter grammar, e.g. 'split:val labelled'; empty for all."},
            },
            "required": ["dataset_id", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit_dataset",
        "description": "Edit a dataset: update metadata, patch classes, rename/clear a class, promote a batch to a dataset, or run a previewed bulk change (dry_run=true by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "integer"},
                "action": {
                    "type": "string",
                    "enum": ["update", "patch_classes", "rename_class", "clear_class", "bulk_change", "to_dataset", "delete"],
                },
                "payload": {"type": "object", "default": {}},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["dataset_id", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_annotations",
        "description": "Replace the full annotation list on one image or video (pixel coordinates on the original upright image).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "media_id": {"type": "integer"},
                "annotations": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["media_id", "annotations"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_workflows",
        "description": "List available mozo workflows (with models, licenses, download sizes), get one workflow graph, or inspect mozo node definitions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {"type": "string"},
                "nodes": {"type": "array", "items": {"type": "string"}, "description": "Node names to inspect in full (empty list lists all nodes)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "save_workflow",
        "description": "Validate a mozo short-form workflow document with workflow.check(), and save it unless dry_run=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "document": {"type": "object"},
                "workflow_id": {"type": "string", "description": "Omit to create a new workflow; set to update an existing saved workflow."},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["document"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_workflow",
        "description": "Run a mozo workflow or auto-annotator over images/dataset on the gpu lane. Set count=4 to test on a small sample first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "images": {"type": "object", "description": "{dataset_id, where, count} or {media_ids}."},
                "workflow_id": {"type": "string"},
                "workflow": {"type": "object", "description": "Unsaved workflow document to test on sample images."},
                "classes": {"type": "array", "items": {"type": "string"}},
                "again": {"type": "boolean", "default": False},
                "min_score": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.0},
                "overrides": {"type": "object", "default": {}},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0},
            },
            "required": ["images"],
            "additionalProperties": False,
        },
    },
    {
        "name": "manage_job",
        "description": "List, inspect, wait for, cancel, retry, or read logs of background jobs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "status", "wait", "cancel", "retry", "log"]},
                "job_id": {"type": "integer"},
                "wait_seconds": {"type": "integer", "minimum": 1, "maximum": 300, "default": 60},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "manage_history",
        "description": "List recent actions or undo/redo changes in babasu's 30-day History.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "undo", "redo"], "default": "list"},
                "action_id": {"type": "string", "description": "Optional specific action id to undo."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_models",
        "description": "List available mozo CV models (with download state and sizes) and currently loaded GPU/MPS models.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Optional task filter, e.g. object_detection."},
                "include_loaded": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
]

_EDITS = {
    "update": ("PATCH", ""),
    "patch_classes": ("PATCH", "/classes"),
    "rename_class": ("POST", "/classes/rename"),
    "clear_class": ("POST", "/classes/clear"),
    "bulk_change": ("POST", "/changes"),
    "to_dataset": ("POST", "/to-dataset"),
}
_DRY_RUN = {"clear_class", "bulk_change"}


def _render_media_jpeg(detail: dict, args: dict) -> bytes:
    media_id = args["media_id"]
    frame = args.get("frame")
    part = None
    objects = detail.get("annotations", [])
    if args.get("object") is not None:
        idx = args["object"]
        if idx >= len(objects):
            raise McpToolError(f"Object #{idx} out of range (image has {len(objects)} objects).")
        shown = objects[idx]
        part = datasets.corners(shown)
        frame = shown.get("frame", frame)
    elif args.get("box"):
        x, y, w, h = args["box"]
        part = (x, y, x + w, y + h)

    if detail.get("video") and frame is None:
        frame = 0
    with closing(db.connect()) as conn:
        try:
            located = datasets.image_file(conn, media_id, frame)
        except ValueError as exc:
            raise McpToolError(str(exc)) from None

    picture = Image.open(located["path"])
    if part:
        x1, y1, x2, y2 = part
        dx, dy = (x2 - x1) * _CROP_MARGIN, (y2 - y1) * _CROP_MARGIN
        part = (max(0, x1 - dx), max(0, y1 - dy), min(picture.width, x2 + dx), min(picture.height, y2 + dy))
    return media.picture(picture, part)


def _wait_job_sync(job_id: int, seconds: int) -> dict:
    with closing(db.connect()) as conn:
        job = None
        for job in jobs.watched(conn, job_id, threading.Event(), seconds=seconds):
            pass
    if job is None:
        raise McpToolError(f"There is no job {job_id}.")
    return job


async def _dispatch(name: str, args: dict) -> tuple[Any, bytes | None]:
    """Run one MCP tool. Returns (json_result, optional_jpeg_bytes)."""
    if name == "get_open_view":
        return await _api("GET", "/api/view"), None

    if name == "list_datasets":
        kind = args.get("kind", "dataset")
        limit = args.get("limit", 50)
        if kind == "all":
            return {
                "datasets": await _api("GET", "/api/datasets", params={"kind": "dataset", "limit": limit}),
                "batches": await _api("GET", "/api/datasets", params={"kind": "batch", "limit": limit}),
            }, None
        return await _api("GET", "/api/datasets", params={"kind": kind, "limit": limit}), None

    if name == "get_dataset":
        ds_id = args["dataset_id"]
        out = await _api("GET", f"/api/datasets/{ds_id}", params={
            "where": args.get("where"),
            "page": args.get("page", 1),
            "images": args.get("images", 24),
            "annotations": 1 if args.get("annotations") else 0,
        })
        if args.get("include_stats", True):
            out["stats"] = await _api("GET", f"/api/datasets/{ds_id}/stats", params={"field": "class", "where": args.get("where")})
        return out, None

    if name == "query_media":
        return await _api("GET", "/api/images", params={
            "dataset_id": args.get("dataset_id"),
            "where": args.get("where"),
            "count": args.get("count"),
        }), None

    if name == "inspect_media":
        detail = await _api("GET", f"/api/images/{args['media_id']}")
        if not args.get("include_image", True):
            return detail, None
        jpeg = await run_in_threadpool(_render_media_jpeg, detail, args)
        return detail, jpeg

    if name == "create_dataset":
        body = {
            "name": args["name"],
            "description": args.get("description", ""),
            "kind": args.get("kind", "dataset"),
            "classes": [{"name": c} for c in args.get("classes", [])],
        }
        created = await _api("POST", "/api/datasets", body=body)
        if copy_from := args.get("copy_from"):
            created["copied"] = await _api("POST", f"/api/datasets/{created['id']}/images", body={"images": copy_from})
        return created, None

    if name == "import_media":
        return await _api("POST", f"/api/datasets/{args['dataset_id']}/import", body={"paths": args["paths"]}), None

    if name == "export_dataset":
        body = {"path": args["path"], "format": args.get("format", "coco"), "where": args.get("where", "")}
        return await _api("POST", f"/api/datasets/{args['dataset_id']}/export", body=body), None

    if name == "edit_dataset":
        ds_id = args["dataset_id"]
        action = args["action"]
        dry_run = args.get("dry_run", True)
        if action == "delete":
            return await _api("GET" if dry_run else "DELETE", f"/api/datasets/{ds_id}{'/deletion' if dry_run else ''}"), None
        if action not in _EDITS:
            raise McpToolError(f"Unknown edit_dataset action {action!r}.")
        payload = dict(args.get("payload") or {})
        if action in _DRY_RUN:
            payload.setdefault("dry_run", dry_run)
        method, path = _EDITS[action]
        return await _api(method, f"/api/datasets/{ds_id}{path}", body=payload), None

    if name == "set_annotations":
        return await _api("PUT", f"/api/images/{args['media_id']}/annotations", body=args["annotations"]), None

    if name == "list_workflows":
        if wf_id := args.get("workflow_id"):
            return await _api("GET", f"/api/workflows/{wf_id}"), None
        if args.get("nodes") is not None:
            return await _api("GET", "/api/workflows/nodes", params={"names": ",".join(args["nodes"]) or None}), None
        return await _api("GET", "/api/workflows"), None

    if name == "save_workflow":
        doc = args["document"]
        if args.get("dry_run"):
            return await _api("POST", "/api/workflows/check", body=doc), None
        if wf_id := args.get("workflow_id"):
            return await _api("PUT", f"/api/workflows/{wf_id}", body=doc), None
        return await _api("POST", "/api/workflows", body=doc), None

    if name == "run_workflow":
        body = {k: v for k, v in args.items() if k != "wait_seconds" and v is not None}
        started = await _api("POST", "/api/annotate", body=body)
        if wait_s := args.get("wait_seconds"):
            started["job"] = await run_in_threadpool(_wait_job_sync, started["job_id"], wait_s)
        return started, None

    if name == "manage_job":
        j_act = args.get("action", "list" if args.get("job_id") is None else "status")
        if j_act == "list":
            return await _api("GET", "/api/jobs"), None
        job_id = args.get("job_id")
        if job_id is None:
            raise McpToolError("job_id is required for this action.")
        if j_act == "status":
            return await _api("GET", f"/api/jobs/{job_id}"), None
        if j_act == "wait":
            return await run_in_threadpool(_wait_job_sync, job_id, args.get("wait_seconds", 60)), None
        if j_act == "cancel":
            return await _api("POST", f"/api/jobs/{job_id}/cancel"), None
        if j_act == "retry":
            return await _api("POST", f"/api/jobs/{job_id}/retry"), None
        if j_act == "log":
            return await _api("GET", f"/api/jobs/{job_id}/log"), None

    if name == "manage_history":
        h_act = args.get("action", "list")
        if h_act == "list":
            return await _api("GET", "/api/history"), None
        if h_act == "undo":
            path = f"/api/history/{args['action_id']}/undo" if args.get("action_id") else "/api/history/undo"
            return await _api("POST", path), None
        if h_act == "redo":
            return await _api("POST", "/api/history/redo"), None

    if name == "list_models":
        out: dict[str, Any] = {"models": await _api("GET", "/api/models", params={"task": args.get("task")})}
        if args.get("include_loaded", True):
            out["loaded"] = await _api("GET", "/api/models/loaded")
        return out, None

    raise McpToolError(f"Unknown tool {name!r}.")


async def call_tool(name: str, arguments: dict | None = None) -> dict[str, Any]:
    """Execute an MCP tool and return a standard MCP CallToolResult payload."""
    args = arguments or {}
    events.record_agent(tool=name)
    try:
        with db.action("mcp", f"mcp:{name}"):
            action_id = db.current_action().id
            result, jpeg = await _dispatch(name, args)
    except McpToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    finally:
        events.record_agent(tool=None)

    await run_in_threadpool(events.notify_action, action_id, f"Updated via {name}")

    content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
    if jpeg is not None:
        content.append({"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"})
    return {"content": content, "isError": False}


async def handle_rpc(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message. Returns None for notifications."""
    req_id = message.get("id")
    method = message.get("method", "")
    params = message.get("params") or {}

    if req_id is None:
        return None
    if method == "initialize":
        client_name = (params.get("clientInfo") or {}).get("name") or "MCP client"
        events.record_agent(client=client_name, tool=None)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": config.APP_NAME, "version": "0.1.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        return {"jsonrpc": "2.0", "id": req_id, "result": await call_tool(name, arguments)}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    """Streamable HTTP MCP endpoint (JSON-RPC 2.0)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if isinstance(payload, list):
        replies = [r for item in payload if (r := await handle_rpc(item)) is not None]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await handle_rpc(payload)
    return JSONResponse(reply) if reply is not None else Response(status_code=202)
