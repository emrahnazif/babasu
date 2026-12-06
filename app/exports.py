"""Exporting a dataset, or the images of it a filter picks, to a folder on this computer, as a background job.

COCO and YOLO through pixelflow: the images (hardlinked on the same volume, under their own names)
with their boxes, outlines and keypoints, split as they are; videos are left out (counted). CSV: one
row per object (box in pixels), and one row with no object for an image without any, so every image
is listed.
"""

import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

import pixelflow as pf

from app import datasets, db, jobs, media
from app.filters import Filter

KIND = "export_dataset"
Format = Literal["coco", "yolo", "csv"]
CSV_NAME = "annotations.csv"
CSV_COLUMNS = ("media_id", "filename", "split", "width", "height", "class", "x", "y", "w", "h", "score", "frame", "track")


def check_folder(path: str) -> Path:
    """The folder to export into: new, or empty. ValueError saying why it can't be."""
    folder = Path(path).expanduser()
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise ValueError(f"{folder} isn't an empty folder: export into a new or empty one, so nothing is mixed in")
    return folder


def start(conn: sqlite3.Connection, dataset_id: int, path: str, format: Format, where: str) -> int:
    """Start exporting the dataset's images matching `where`: the job's id. ValueError for a folder
    that isn't new or empty, FilterError for a filter that can't be read, or no images matching."""
    folder = check_folder(path)
    if not datasets.sample(conn, Filter.parse(where), dataset_id, first=1):
        raise ValueError("No images match that filter" if where else "The dataset has no images")
    return jobs.start(conn, KIND, {"dataset_id": dataset_id, "path": str(folder), "format": format, "where": where}, dataset_id)


@jobs.kind(KIND, lane="io", title="Export")
def export_dataset(ctx: jobs.Context, dataset_id: int, path: str, format: Format, where: str) -> dict:
    filter = Filter.parse(where)
    with closing(db.connect()) as conn:
        ctx.total(datasets.count(conn, filter, dataset_id))
        rows = datasets.matching(conn, filter, dataset_id, "id, name, split, width, height, type, sha256, ext, annotations")
        if format == "csv":
            return _csv(ctx, rows, Path(path))
        return _labelled(ctx, rows, Path(path), format, [c["name"] for c in datasets.classes(conn, dataset_id)])


def _labelled(ctx: jobs.Context, rows, folder: Path, format: str, classes: list[str]) -> dict:
    """The images as a COCO or YOLO dataset, written by pixelflow (which refuses a folder that
    isn't empty by then)."""
    index = {name.casefold(): i for i, name in enumerate(classes)}
    keypoint_names: dict[str, int] = {}  # in the order they first come
    items, objects, videos = [], 0, 0
    for row in rows:
        if ctx.cancelled:
            break
        ctx.advance(1, row["name"])
        if row["type"].startswith("video/"):
            videos += 1
            continue
        detections = [datasets.to_detection(a, index, keypoint_names) for a in json.loads(row["annotations"])]
        objects += len(detections)
        items.append(pf.datasets.Item(media.path(row["sha256"], row["ext"]), row["width"], row["height"], row["split"],
                                      pf.Detections(detections), name=Path(row["name"]).name))
    if not ctx.cancelled:
        ctx.log(f"Writing {format.upper()} to {folder}")
        pf.datasets.write(pf.datasets.Dataset(items, classes, keypoint_names=list(keypoint_names) or None),
                          folder, format=format, link=True)
    return {"images": len(items), "objects": objects, "videos_skipped": videos, "folder": str(folder)}


def _csv(ctx: jobs.Context, rows, folder: Path) -> dict:
    check_folder(str(folder))  # again: something may have arrived since it started
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / CSV_NAME
    images = objects = 0
    with file.open("w", newline="") as out:
        writer = csv.DictWriter(out, CSV_COLUMNS, restval="")
        writer.writeheader()
        for row in rows:
            if ctx.cancelled:
                break
            image = {"media_id": row["id"], "filename": row["name"], "split": row["split"], "width": row["width"],
                     "height": row["height"]}
            annotations = json.loads(row["annotations"])
            for a in annotations:
                box = datasets.corners(a)
                writer.writerow(image | {"class": a["class"], "score": a.get("score"), "frame": a.get("frame"),
                                         "track": a.get("track")}
                                | (dict(zip("xywh", (box[0], box[1], box[2] - box[0], box[3] - box[1]))) if box else {}))
            if not annotations:
                writer.writerow(image)
            images += 1
            objects += len(annotations)
            ctx.advance(1, row["name"])
    return {"images": images, "objects": objects, "file": str(file)}
