"""Importing images and videos from files and folders (local disk or NAS) into a project, as a background job.

Crash-safe and safe to retry (product.md "Jobs"): each image is stored in its own transaction, and
an image the project already has is skipped, so a retry only does what's left.
"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app import datasets, db, jobs, media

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


@jobs.kind(KIND, lane="io", title="Import images")
def import_images(ctx: jobs.Context, paths: list[str], dataset_id: int) -> dict:
    ctx.advance(0, "Looking for images…")  # the total isn't known yet: the bar is indeterminate
    images, others, missing = find_media(paths)
    files = images + others  # a file given directly is tried all the same: its content decides
    for path in missing:
        ctx.log(f"Not found: {path}")
    if not files and missing:
        raise ValueError(f"Not found: {', '.join(missing)}")
    ctx.total(len(files))

    added = duplicates = 0
    skipped = len(missing)
    with closing(db.connect()) as conn:
        for file, name in files:
            if ctx.cancelled:
                break
            try:
                with conn:  # one file, one transaction
                    _, is_new = media.store_file(conn, dataset_id, file, name)
            except (media.NotMedia, OSError) as exc:
                skipped += 1
                ctx.log(f"Skipped {name}: {str(exc) or 'not a readable image'}")
            else:
                if is_new:
                    added += 1
                else:
                    duplicates += 1
            ctx.advance(1, name)

    return {"added": added, "already_there": duplicates, "skipped": skipped}
