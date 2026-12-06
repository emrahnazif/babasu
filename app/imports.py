"""Importing images and videos from files and folders (local disk or NAS) into a dataset, as a background job.

A labelled dataset (COCO, YOLO or Pascal VOC, as pixelflow reads them) comes in with its labels and
splits; a .zip is unpacked first. Crash-safe and safe to retry (product.md "Jobs"): each image is
stored in its own transaction, and an image the dataset already has is skipped with the
annotations it has, so a retry only does what's left.
"""

import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

import pixelflow as pf

from app import config, datasets, db, jobs, media

KIND = datasets.IMPORT_KIND


def find_media(paths: list[str]) -> tuple[list[tuple[Path, str]], list[tuple[Path, str]], list[str]]:
    """The images and videos the paths name, as (file, name in the project); the files given that
    aren't either by their name (e.g. notes.txt, or a photo saved without a suffix), the same way;
    and the paths that don't exist.

    A folder contributes its image and video files and those of its subfolders, named relative to it
    (e.g. "train/0001.jpg"); hidden files and folders are left out (e.g. .DS_Store and the
    "._name.jpg" files macOS leaves on network drives).
    os.walk gets file types from the directory listing itself and prunes hidden folders before
    entering them: on a NAS each extra look at a file is a network round trip.
    """
    found, others, missing = [], [], []
    for given in paths:
        path = Path(given)
        if path.is_file():
            (found if path.suffix.lower() in media.SUFFIXES else others).append((path, path.name))
        elif path.is_dir():
            in_folder = []
            for root, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                in_folder += [
                    Path(root, f) for f in files if not f.startswith(".") and Path(f).suffix.lower() in media.SUFFIXES
                ]
            found += [(file, file.relative_to(path).as_posix()) for file in sorted(in_folder)]
        else:
            missing.append(given)
    return found, others, missing


def labels_format(path: Path) -> str | None:
    """The format of the labelled dataset at this path (COCO, YOLO or Pascal VOC), as pixelflow
    detects it; None when there's none. Class folders count as none: babasu has no image-level
    labels yet, and a folder of albums looks the same. DatasetError when it matches several formats."""
    if not path.exists():
        return None
    found = pf.datasets.detect(path)
    return None if found == "folders" else found


def name_for(paths: list[str]) -> str:
    """A name for a project made from these files and folders, until it's given one: the folder's
    or file's name, "street and 2 more" for several."""
    first = Path(paths[0]).expanduser().name or paths[0]
    return first if len(paths) == 1 else f"{first} and {len(paths) - 1} more"


def into_new_dataset(conn: sqlite3.Connection, paths: list[str], kind: datasets.Kind = "dataset",
                     studio_id: str | None = None) -> tuple[int, int]:
    """A dataset or Studio batch made from these files and folders (named after them), and the
    import job filling it: (dataset id, job id)."""
    with conn:
        dataset_id = datasets.create(conn, name_for(paths), kind=kind, studio_id=studio_id)
    return dataset_id, jobs.start(conn, KIND, {"paths": paths, "dataset_id": dataset_id}, dataset_id)


def store_uploads(conn: sqlite3.Connection, dataset_id: int, uploads: list,
                  names: list[str] | None = None) -> dict:
    """Store uploaded files (UploadFile objects) into a dataset or batch, deduplicated by SHA-256.
    Each valid file commits in its own transaction; unsupported files are skipped."""
    added = duplicates = skipped = 0
    media_ids: list[int] = []
    for index, upload in enumerate(uploads):
        raw_name = (names[index] if names and index < len(names) and names[index].strip() else upload.filename or "").strip()
        if not raw_name:
            continue
        try:
            with conn:
                media_id, is_new = media.store_upload(conn, dataset_id, raw_name, upload.file)
        except (media.NotMedia, OSError):
            skipped += 1
        else:
            media_ids.append(media_id)
            if is_new:
                added += 1
            else:
                duplicates += 1
    return {"added": added, "already_there": duplicates, "skipped": skipped, "media_ids": media_ids}


def _unpacked(paths: list[str], into: str) -> list[str]:
    """The paths, each .zip among them unpacked into its own folder in `into`."""
    found = []
    for index, path in enumerate(paths):
        if path.lower().endswith(".zip") and Path(path).is_file():
            with zipfile.ZipFile(path) as archive:
                archive.extractall(Path(into, str(index)))
            path = str(Path(into, str(index)))
        found.append(path)
    return found


@jobs.kind(KIND, lane="io", title="Import images")
def import_images(ctx: jobs.Context, paths: list[str], dataset_id: int) -> dict:
    ctx.advance(0, "Looking for images…")  # the total isn't known yet: the bar is indeterminate
    with tempfile.TemporaryDirectory(dir=config.DATA_DIR, prefix=".import-") as unpacked:
        formats = {p: labels_format(Path(p)) for p in _unpacked(paths, unpacked)}
        images, others, missing = find_media([p for p, f in formats.items() if not f])
        files = images + others  # a file given directly is tried all the same: its content decides
        labelled = {p: f for p, f in formats.items() if f}
        for path in missing:
            ctx.log(f"Not found: {path}")
        if not files and not labelled and missing:
            raise ValueError(f"Not found: {', '.join(missing)}")
        ctx.total(len(files))

        counts = {"added": 0, "already_there": 0, "skipped": len(missing)}
        with closing(db.connect()) as conn:
            for file, name in files:
                if ctx.cancelled:
                    break
                _store(ctx, conn, dataset_id, file, name, counts)
                ctx.advance(1, name)
            if labelled:
                counts |= {"objects": 0, "parts_dropped": 0, "crowd_skipped": 0}
            for path, format in labelled.items():  # one dataset in memory at a time
                # A broken labels file fails the job with pixelflow's message, naming the file and line.
                read = pf.datasets.read(path, format=format)
                ctx.total(ctx.total_count + len(read))
                root = Path(path) if Path(path).is_dir() else Path(path).parent
                with conn:
                    datasets.add_classes(conn, dataset_id, read.classes)  # in the source's order
                stored = datasets.stored_classes(conn, dataset_id)
                for item in read:
                    if ctx.cancelled:
                        break
                    name = item.image.relative_to(root).as_posix() if item.image.is_relative_to(root) else item.image.name
                    found, left_out = datasets.from_detections(item.labels, read.classes)
                    objects = [a.stored() for a in found]
                    if _store(ctx, conn, dataset_id, item.image, name, counts, item.split, objects, stored):
                        counts["objects"] += len(objects)
                        for key, n in left_out.items():
                            counts[key] += n
                    ctx.advance(1, name)
    return counts


def _store(ctx: jobs.Context, conn: sqlite3.Connection, dataset_id: int, file: Path, name: str, counts: dict,
           split: str | None = None, objects: list[dict] = (), stored: list[dict] | None = None) -> bool:
    """Store one file, in its own transaction, counting it in `counts`; a new one gets its split and
    objects (`stored`: the dataset's classes, read once). Whether it's new (False: already there or
    skipped)."""
    try:
        with conn:
            media_id, is_new = media.store_file(conn, dataset_id, file, name)
            if is_new and split:
                conn.execute("UPDATE media SET split = ? WHERE id = ?", (split, media_id))
            if is_new and objects:
                datasets.save(conn, media_id, dataset_id, objects, stored)
    except (media.NotMedia, OSError) as exc:
        counts["skipped"] += 1
        ctx.log(f"Skipped {name}: {str(exc) or 'not a readable image'}")
        return False
    counts["added" if is_new else "already_there"] += 1
    return is_new
