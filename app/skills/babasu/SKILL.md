---
name: babasu
description: Use when working with a local or LAN babasu computer vision workspace — inspecting datasets and Studio batches, querying images with filters, editing annotations, building and validating mozo workflows, running auto-annotation jobs, or undoing changes.
---

# babasu

babasu is a local-first computer vision workbench (`Studio · Datasets · Models`) backed by SQLite (WAL mode) and `mozo` for all vision model inference and workflows.

You can drive a running babasu server in two equivalent ways over the exact same `/api` layer:
1. **CLI (`babasu <cmd>` — prints JSON, exits non-zero with `Fix:` hints):** Best for coding agents (Claude Code, Codex, Cursor, Antigravity) that pipe JSON or run local Python analytics.
2. **MCP (`POST /mcp` or `babasu mcp`):** Best for desktop chat clients or direct vision inspection (`inspect_media` returns JPEG crops/frames directly).

Every mutation is recorded in 30-day History (`babasu undo` / `⌘Z`), and open babasu browser windows refresh live via SSE (`/api/events`).

---

## Quick Command Reference (CLI)

Set `BABASU_URL` (default `http://127.0.0.1:8000`) and `BABASU_TOKEN` (when connecting to `babasu serve --host 0.0.0.0`), or pass `--url` / `--token`.

```bash
babasu status                                         # open browser view, counts, active jobs, loaded models
babasu datasets list [--kind dataset|batch]
babasu datasets get <ID> [--where FILTER] [--annotations] [--stats]
babasu datasets create "Name" [--classes car,person] [--kind dataset|batch]
babasu datasets import <ID> /path/to/folder           # hardlinks on same drive; COCO/YOLO/VOC labels and splits come too
babasu datasets export <ID> ~/Desktop/out --format coco --where "split:val"   # coco, yolo or csv; new or empty folder
babasu datasets to-dataset <BATCH_ID> [--name "Curated"]

babasu query [--dataset ID] [--where FILTER] [--count 20]
babasu workflows list
babasu workflows get <WORKFLOW_ID>
babasu workflows nodes [--names grounding_dino,save_to_babasu]
babasu workflows check workflow.json                  # validates with mozo.workflow.check()
babasu workflows save workflow.json [--id my-wf]

babasu run --dataset <ID> [--where FILTER] [--workflow ID] [--classes car,person] [--count 4] [--wait]
babasu jobs list | get <ID> | wait <ID> | cancel <ID> | retry <ID> | log <ID>
babasu models list [--task object_detection] | loaded | download <FAMILY> <VARIANT> | unload
babasu history | undo [ACTION_ID] | redo
```

---

## Filter Grammar (`--where` / `?where=`)

All space-separated terms must hold:
- Image state: `labelled`, `unlabelled`, `split:train|val|test|none`, `name:TEXT` (substring), `objects:RANGE`
- Object conditions: `(…)` image has an object matching ALL parts; `-(…)` has NO such object:
  - Classes: `car`, `car|truck`, `"traffic light"`
  - Size (pixels on original upright image): `w:RANGE`, `h:RANGE`, `size:RANGE` (both w & h), `area:RANGE`, `aspect:RANGE`
  - Edge: `edge` (touches image edge within 1 px), `edge:no`
- Shorthand: `car` = `(car)`, `-person` = `-(person)`
- Ranges: `8..16`, `8..`, `..16`, `>8`, `<16`, `>=8`, `<=16`, `8`

Example: `labelled (car size:16..64) -person`

---

## Annotations Contract

Coordinates are pixels on the **original upright image** (EXIF rotation is applied at ingest), rounded to 1 decimal:
```json
[
  {"class": "car", "bbox": [x, y, w, h]},
  {"class": "truck", "bbox": [x, y, w, h], "segments": [[x, y], ...]},
  {"class": "wing", "bbox": [x, y, w, h], "keypoints": [{"name": "L1", "point": [x, y]}]},
  {"class": "car", "bbox": [x, y, w, h], "score": 0.87, "frame": 120, "track": 4}
]
```
- Model-made objects carry `score`; human-edited/accepted objects omit `score`.

---

## `mozo` Short-Form Workflow Contract

Nodes are listed in execution order. An omitted input automatically connects to the latest earlier node with a matching output type; specify `"inputs": {"image": "node_id"}` only to override. Every saved workflow must include at least one babasu save node (`save_to_babasu`, `save_image_to_babasu`, or `save_video_to_babasu`).

```json
{
  "name": "Find squares",
  "description": "Detect and save squares",
  "nodes": [
    {"id": "image", "type": "read_media"},
    {"id": "find", "type": "grounding_dino", "text": ["square"]},
    {"id": "keep", "type": "save_to_babasu"}
  ]
}
```

**Working loop:**
1. Inspect available nodes: `babasu workflows nodes --names read_media,grounding_dino,save_to_babasu`
2. Validate before saving: `babasu workflows check wf.json`
3. Test on 4 sample images first: `babasu run --dataset <ID> --workflow <WF_ID> --count 4 --wait`
4. Inspect crops visually (`inspect_media` via MCP) or check stats before running on the full dataset.

---

## Safety & Rules

- **Preview bulk edits first:** Always call `edit_dataset` (`bulk_change`, `clear_class`, `delete`) with `dry_run=true` before applying with `dry_run=false`.
- **Use `get_open_view` / `babasu status` first** when the user says *"this dataset"*, *"this image"*, or *"what I'm looking at"*.
- **Never edit `babasu.db` directly** — always go through the API, CLI, or MCP so triggers, annotations index, SSE refresh, and 30-day Undo stay consistent.
