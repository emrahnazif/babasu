"""Datasets and their media (product.md "Datasets, media and annotations"). Reads return plain dicts
(JSON columns parsed), ready for templates and the API.

An image is a row of `media` with its own id, in one dataset; its annotations are a list on the
row. A class is a name on an annotation: a dataset keeps its classes (name, colour, prompt, in
order), and an annotation of a name it hasn't had adds one. Names are matched ignoring case, and an
annotation written as "Tomato" in a dataset that has "tomato" is saved as "tomato", so one class
never becomes two.
"""

import json
import math
import sqlite3
from typing import Annotated, Literal

import pixelflow as pf
from PIL import ImageColor
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app import db, jobs, media
from app.filters import Filter, FilterError, ObjectCondition, quote

# What a dataset is for. It suggests (an annotator: annotators.SUGGESTED; later what to train), it
# doesn't restrict: every dataset may hold every shape. Optional; classification comes later.
Task = Literal["detection", "segmentation", "keypoints"]
TASKS: dict[Task, str] = {"detection": "Object detection", "segmentation": "Segmentation", "keypoints": "Keypoint detection"}
Kind = Literal["dataset", "batch"]

# Pixel coordinate on the original image, rounded to 1 decimal.
Coord = Annotated[float, AfterValidator(lambda v: round(v, 1))]

# What people type for a dataset and its classes, checked the same way wherever it comes in.
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
ClassName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
PROMPT = ("What annotators look for (not its name), e.g. 'hole in the road surface' for a class named pothole; "
          "empty: its name.")


class Keypoint(BaseModel):
    """One named point of an object."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="Which point, e.g. left_eye.")
    point: tuple[Coord, Coord] = Field(description="x, y in pixels of the original image.")


class Annotation(BaseModel):
    """One thing in an image, with whichever shapes it has (like COCO and pixelflow's Detection)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)
    class_: ClassName = Field(alias="class", description="Its class's name, e.g. car; a new name is a new class.")
    bbox: tuple[Coord, Coord, Coord, Coord] | None = Field(None, description="Its box: x, y, width, height in pixels.")
    segments: list[tuple[Coord, Coord]] | None = Field(None, description="Its outline: polygon points [x, y] in pixels.")
    keypoints: list[Keypoint] | None = Field(None, description="Its named points.")
    score: Annotated[float, Field(ge=0, le=1), AfterValidator(lambda v: round(v, 3))] | None = Field(
        None, description="A model's confidence (0..1), on an object a model made and nobody has reviewed yet.")
    frame: int | None = Field(None, ge=0, description="On a video: the frame it's on (its number in the file, from 0).")
    track: int | None = Field(None, ge=1, description="On a video: the object it is from frame to frame (a tracker's id).")

    @model_validator(mode="after")
    def _has_a_shape(self):
        if self.bbox is None and not self.segments and not self.keypoints:
            raise ValueError("an annotation needs a bbox, segments or keypoints")
        return self

    def stored(self) -> dict:
        """As it's kept in media.annotations."""
        return self.model_dump(exclude_none=True)


def _color(value: str) -> str:
    """A colour as #rrggbb, from #rrggbb or as people name it (yellow, #ff0, rgb(…))."""
    try:
        return "#{:02x}{:02x}{:02x}".format(*ImageColor.getrgb(value.strip())[:3])
    except ValueError:
        raise ValueError(f"{value!r} isn't a colour: give a name (yellow) or #rrggbb") from None


Color = Annotated[str, AfterValidator(_color)]


class NewClass(BaseModel):
    """A class to add. No colour: it gets the first palette colour not in use; a blank prompt is the name."""

    model_config = ConfigDict(extra="forbid")
    name: ClassName = Field(description="What the objects are, e.g. car.")
    color: Color | None = Field(None, description="A colour name or #rrggbb; empty: one not in use.")
    prompt: Prompt = Field("", description=PROMPT)


HIDDEN = "Hidden on the dataset's pages (its images and editor don't draw it); the API still has its annotations."


class ClassChange(NewClass):
    """One class of a dataset's class list, as it's set (set_classes): an existing one (by its
    name) or a new one."""

    hidden: bool = Field(False, description=HIDDEN)


class ClassEdit(BaseModel):
    """A change to one class (edit_classes): which one, by its name, and what changes. None of it
    touches images (renaming does: POST …/classes/rename)."""

    model_config = ConfigDict(extra="forbid")
    name: ClassName = Field(description="The class's name.")
    prompt: Prompt | None = Field(None, description=PROMPT)
    color: Color | None = Field(None, description="A colour name or #rrggbb.")
    hidden: bool | None = Field(None, description=HIDDEN)


# Class colours, in the order classes get them; the first is also an object's with no class yet.
PALETTE = ["#c82e2d", "#2563eb", "#16a34a", "#d97706", "#9333ea", "#0891b2", "#db2777", "#65a30d"]

PAGE_SIZE = 100  # images per page
COVER_SIZE = 4  # images shown on a dataset's card


def _free_color(listed: list[dict]) -> str:
    """The first palette colour none of these classes has (round the palette when all are taken)."""
    taken = {c.get("color") for c in listed}
    return next((p for p in PALETTE if p not in taken), PALETTE[len(listed) % len(PALETTE)])


def _classes(stored: list[dict]) -> list[dict]:
    """A dataset's classes as kept (dataset.classes), each with its prompt (its name unless set) and
    whether it's hidden on the dataset's pages."""
    return [{"name": c["name"], "prompt": c.get("prompt") or c["name"], "color": c["color"],
             "hidden": c.get("hidden", False)} for c in stored]


def stored_classes(conn: sqlite3.Connection, dataset_id: int) -> list[dict]:
    row = conn.execute("SELECT classes FROM dataset WHERE id = ?", (dataset_id,)).fetchone()
    return json.loads(row["classes"]) if row else []


def classes(conn: sqlite3.Connection, dataset_id: int) -> list[dict]:
    """The dataset's classes (name, prompt, colour), in order."""
    return _classes(stored_classes(conn, dataset_id))


def _dataset(row: sqlite3.Row) -> dict:
    return dict(row) | {"classes": _classes(json.loads(row["classes"]))}


def _row(conn: sqlite3.Connection, dataset_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM dataset WHERE id = ?", (dataset_id,)).fetchone()


def get(conn: sqlite3.Connection, dataset_id: int) -> dict | None:
    row = _row(conn, dataset_id)
    return _dataset(row) if row else None


def list_all(conn: sqlite3.Connection, limit: int | None = None, offset: int = 0,
             kind: Kind | None = "dataset", studio_id: str | None = None) -> list[dict]:
    """Every dataset (or batch, or all when kind=None), most recently changed first, with its image
    count, how many of its images are labelled, how many classes it has, and cover thumbnails."""
    clauses, params = [], []
    if kind is not None:
        clauses.append("dataset.kind = ?")
        params.append(kind)
    if studio_id is not None:
        clauses.append("dataset.studio_id = ?")
        params.append(studio_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""SELECT dataset.*, count(media.id) AS image_count,
                   count(CASE WHEN media.annotations != '[]' THEN 1 END) AS labelled_count,
                   (SELECT json_group_array(sha256) FROM (
                       SELECT sha256 FROM media AS first WHERE first.dataset_id = dataset.id ORDER BY first.id LIMIT ?)) AS covers
            FROM dataset LEFT JOIN media ON media.dataset_id = dataset.id
            {where}
            GROUP BY dataset.id ORDER BY dataset.updated_at DESC, dataset.id DESC LIMIT ? OFFSET ?""",
        (COVER_SIZE, *params, -1 if limit is None else limit, offset),
    ).fetchall()
    listed = []
    for row in rows:
        dataset = _dataset(row) | {"covers": [media.thumb_url(sha) for sha in json.loads(row["covers"])]}
        dataset["class_count"] = len(dataset.pop("classes"))
        listed.append(dataset)
    return listed


def image_count(conn: sqlite3.Connection, dataset_id: int) -> int:
    return conn.execute("SELECT count(*) FROM media WHERE dataset_id = ?", (dataset_id,)).fetchone()[0]


# The import job's kind (imports.KIND; imports uses this module, so it's named here).
IMPORT_KIND = "import_images"


def detail(conn: sqlite3.Connection, dataset_id: int, page: int = 1, filter: Filter = Filter(),
           page_size: int = PAGE_SIZE) -> dict | None:
    """A dataset with one page of the images matching `filter` (by file name, `page_size` a page;
    0: none) and their annotations (marking the objects the filter asks for), how many images it
    has and how many are labelled, how many annotations each class has, and whether images are
    being imported into it (`importing`). Raises FilterError for a filter that names a class the
    dataset doesn't have."""
    row = _row(conn, dataset_id)
    if row is None:
        return None
    dataset = _dataset(row)
    use = class_use(conn, dataset_id)
    dataset["classes"] = [c | {"annotation_count": use.get(c["name"].casefold(), {}).get("annotations", 0)}
                          for c in dataset["classes"]]
    dataset["importing"] = bool(_active_jobs(conn, dataset_id, IMPORT_KIND))
    return dataset | _page(conn, filter, dataset_id, page, page_size)


def _page(conn: sqlite3.Connection, filter: Filter, dataset_id: int | None, page: int, page_size: int) -> dict:
    """One page of the images matching `filter`, a dataset's or every dataset's (by file name,
    `page_size` a page; 0: none), marking the objects the filter asks for; how many images there
    are, how many are labelled, and how many match. FilterError as _where."""
    scope, scope_params = ("media.dataset_id = ?", [dataset_id]) if dataset_id is not None else ("true", [])
    total, labelled = conn.execute(f"SELECT count(*), count(CASE WHEN annotations != '[]' THEN 1 END) FROM media WHERE {scope}",
                                   scope_params).fetchone()
    where, params = _where(conn, filter, dataset_id)
    match_count = total if filter == Filter() else _count(conn, where, params)
    pages = max(1, math.ceil(match_count / page_size)) if page_size else 1
    page = min(max(page, 1), pages)
    rows = conn.execute(f"{_IMAGE_SELECT} WHERE {where} ORDER BY media.name, media.id LIMIT ? OFFSET ?",
                        (*params, page_size, (page - 1) * page_size)).fetchall()
    matches = _matches(conn, filter, [r["id"] for r in rows])
    return {"image_count": total, "labelled_count": labelled, "filter": filter.text(), "match_count": match_count,
            "page": page, "pages": pages, "images": [_image(r, matches and matches[r["id"]]) for r in rows]}


def browse(conn: sqlite3.Connection, filter: Filter = Filter(), page: int = 1, dataset_id: int | None = None,
           page_size: int = PAGE_SIZE) -> dict:
    """Every dataset's images matching `filter` (one dataset's, given one), a page at a time, as
    detail() has a dataset's, each captioned with its dataset's name; and the classes to filter and
    draw them with: the dataset's, or every dataset's (all_classes). FilterError as detail()."""
    found = _page(conn, filter, dataset_id, page, page_size)
    names = dict(conn.execute("SELECT id, name FROM dataset"))
    if dataset_id is None:
        listed = all_classes(conn)
    else:
        use = class_use(conn, dataset_id)
        listed = [c | {"annotation_count": use.get(c["name"].casefold(), {}).get("annotations", 0)}
                  for c in classes(conn, dataset_id)]
    return found | {"classes": listed,
                    "images": [i | {"caption": f"{i['filename']} · {names[i['dataset_id']]}"} for i in found["images"]]}


def all_classes(conn: sqlite3.Connection) -> list[dict]:
    """The classes of every dataset, one per name (ignoring case: the first dataset's spelling and
    colour), each with how many annotations of it there are in all."""
    counts = {name.casefold(): n for name, n in conn.execute("SELECT class, count(*) FROM annotation GROUP BY class")}
    merged: dict[str, dict] = {}
    for (stored,) in conn.execute("SELECT classes FROM dataset ORDER BY id"):
        for c in _classes(json.loads(stored)):
            merged.setdefault(c["name"].casefold(), c | {"annotation_count": counts.get(c["name"].casefold(), 0)})
    return list(merged.values())


def _count(conn: sqlite3.Connection, where: str, params: list) -> int:
    return conn.execute(f"SELECT count(*) FROM media WHERE {where}", params).fetchone()[0]


def named(conn: sqlite3.Connection, text: str, limit: int = 20) -> dict:
    """Datasets and images whose name contains `text` (ignoring case): datasets (id, name) and the
    first `limit` images (media id, file name, dataset id and name), with how many images match."""
    found = conn.execute("SELECT id, name FROM dataset WHERE instr(lower(name), lower(?)) > 0 ORDER BY name", (text,))
    images = "FROM media JOIN dataset ON dataset.id = media.dataset_id WHERE instr(lower(media.name), lower(?)) > 0"
    rows = conn.execute(f"""SELECT media.id AS media_id, media.name AS filename, dataset.id AS dataset_id,
                                   dataset.name AS dataset {images} ORDER BY media.name, dataset.name LIMIT ?""", (text, limit))
    return {"datasets": [dict(r) for r in found], "images": [dict(r) for r in rows],
            "image_count": conn.execute(f"SELECT count(*) {images}", (text,)).fetchone()[0]}


def sample(conn: sqlite3.Connection, filter: Filter = Filter(), dataset_id: int | None = None,
           count: int | None = None, first: int | None = None) -> list[int]:
    """The ids of the images matching `filter`, a dataset's or across all: all of them (by file
    name), the `first` few, or `count` picked at random. FilterError as detail()."""
    where, params = _where(conn, filter, dataset_id)
    order = "ORDER BY random()" if count else "ORDER BY media.name, media.id"
    return [r[0] for r in conn.execute(f"SELECT media.id FROM media WHERE {where} {order} LIMIT ?",
                                       (*params, count or first or -1))]


def matching(conn: sqlite3.Connection, filter: Filter, dataset_id: int, columns: str) -> sqlite3.Cursor:
    """These columns of the dataset's images matching `filter`, by file name, as one query read as
    it goes (for a job going through all of them). FilterError as detail()."""
    where, params = _where(conn, filter, dataset_id)
    return conn.execute(f"SELECT {columns} FROM media WHERE {where} ORDER BY media.name, media.id", params)


def count(conn: sqlite3.Connection, filter: Filter, dataset_id: int) -> int:
    """How many of the dataset's images match `filter`. FilterError as detail()."""
    where, params = _where(conn, filter, dataset_id)
    return _count(conn, where, params)


def image(conn: sqlite3.Connection, media_id: int, filter: Filter = Filter()) -> dict | None:
    """One image with its annotations, its dataset, and where the image is among the dataset's
    images matching `filter` (by file name): its position, how many match, and the previous and
    next ones."""
    found = conn.execute(f"{_IMAGE_SELECT} WHERE media.id = ?", (media_id,)).fetchone()
    if not found:
        return None
    dataset_id = found["dataset_id"]
    where, params = _where(conn, filter, dataset_id)
    key = (found["name"], media_id)  # file names can repeat, so the id breaks ties

    def neighbour(before: bool) -> int | None:
        op, order = ("<", "DESC") if before else (">", "ASC")
        hit = conn.execute(f"""SELECT id FROM media WHERE {where} AND (name, id) {op} (?, ?)
                               ORDER BY name {order}, id {order} LIMIT 1""", (*params, *key)).fetchone()
        return hit[0] if hit else None

    match_count, position = conn.execute(
        f"SELECT count(*), total((name, id) <= (?, ?)) FROM media WHERE {where}", (*key, *params)).fetchone()
    matches = _matches(conn, filter, [media_id])
    return _image(found, matches and matches[media_id]) | {
        "dataset": get(conn, dataset_id),
        "filter": filter.text(),
        "position": int(position),
        "match_count": match_count,
        "previous_id": neighbour(before=True),
        "next_id": neighbour(before=False),
    }


_IMAGE_SELECT = """SELECT media.id, media.dataset_id, media.name, media.split, media.annotations, media.sha256,
                          media.ext, media.type, media.width, media.height, media.duration, media.frame_count,
                          media.fps, media.sample_fps FROM media"""


def _image(row: sqlite3.Row, matched: set[int] | None = None) -> dict:
    """An image (or video) row for templates and the API: its objects per class (class_counts), its annotations,
    a video's facts (`video`: duration, frame_count, fps, sample_fps; None for an image), and,
    when the filter asks for objects, `matches`: the positions in that list of the objects it found."""
    annotations = json.loads(row["annotations"])
    video = {k: row[k] for k in ("duration", "frame_count", "fps", "sample_fps")} if row["type"].startswith("video/") else None
    image = {"media_id": row["id"], "dataset_id": row["dataset_id"], "filename": row["name"], "split": row["split"],
             "type": row["type"], "video": video, "width": row["width"], "height": row["height"],
             "class_counts": media.class_counts(annotations),
             "annotations": annotations,
             "url": media.url(row["sha256"], row["ext"]),
             "thumb_url": media.thumb_url(row["sha256"])}
    if matched is not None:
        image["matches"] = sorted(matched)
    return image


def drawn(image: dict, dataset: dict, frame: int | None = None) -> dict:
    """An image as the dataset's pages draw it: without the annotations of the dataset's hidden
    classes, and of a video the annotations on `frame` only (the positions the filter matched
    follow); the others kept aside in `hidden` (for the editor to save back as they are). The API
    answers every annotation."""
    hides = {c["name"].casefold() for c in dataset["classes"] if c["hidden"]}

    def shown(a: dict) -> bool:
        return a["class"].casefold() not in hides and (frame is None or a.get("frame", 0) == frame)

    kept = [(i, a) for i, a in enumerate(image["annotations"]) if shown(a)]
    drawn = image | {"annotations": [a for _, a in kept], "hidden": [a for a in image["annotations"] if not shown(a)]}
    if image.get("matches") is not None:
        place = {i: n for n, (i, _) in enumerate(kept)}
        drawn["matches"] = [place[i] for i in image["matches"] if i in place]
    return drawn


def frames(conn: sqlite3.Connection, media_id: int) -> list[dict] | None:
    """A video's frames that are worked on, in order: those at its sample_fps (media.worked), and
    any other an annotation is on; each with its number and time (seconds). None if it's no video."""
    row = conn.execute("SELECT sha256, ext, sample_fps FROM media WHERE id = ? AND type LIKE 'video/%'",
                       (media_id,)).fetchone()
    if row is None:
        return None
    times = media.frames(row["sha256"], row["ext"])
    annotated = {r[0] for r in conn.execute("SELECT DISTINCT frame FROM annotation WHERE media_id = ? AND frame < ?",
                                            (media_id, len(times)))}
    return [{"frame": n, "time": (times[n] - times[0]) / 1000}
            for n in sorted(annotated.union(media.worked(times, row["sample_fps"])))]


def images(conn: sqlite3.Connection, media_ids: list[int]) -> dict:
    """Some images, in the order given (those that exist), each as image pages get it, with the
    classes to draw them in: their datasets', the first dataset's spelling and colour for a name
    two of them have."""
    rows = {r["id"]: r for r in conn.execute(f"{_IMAGE_SELECT} WHERE media.id IN (SELECT value FROM json_each(?))",
                                             (json.dumps(media_ids),))}
    found = [_image(rows[m]) for m in media_ids if m in rows]
    drawn: dict[str, dict] = {}
    for dataset_id in dict.fromkeys(i["dataset_id"] for i in found):
        for c in classes(conn, dataset_id):
            drawn.setdefault(c["name"].casefold(), c)
    return {"classes": list(drawn.values()), "images": found}


def image_file(conn: sqlite3.Connection, media_id: int, frame: int | None = None) -> dict | None:
    """One image as a model works on it, read cheaply (on every mouse move of the click tool): its
    file (path; of a video, frame `frame`'s, the first if not given: media.frame_file) and its
    dataset's task. None if there's none. ValueError: a frame for an image, or one the video hasn't."""
    row = conn.execute("""SELECT media.sha256, media.ext, media.type, dataset.task FROM media
                          JOIN dataset ON dataset.id = media.dataset_id WHERE media.id = ?""", (media_id,)).fetchone()
    if row is None:
        return None
    if row["type"].startswith("video/"):
        try:
            file = media.frame_file(row["sha256"], row["ext"], frame or 0)
        except IndexError as e:
            raise ValueError(str(e)) from None
    elif frame is not None:
        raise ValueError("An image has no frames: leave out frame")
    else:
        file = media.path(row["sha256"], row["ext"])
    return {"path": file, "task": row["task"]}


def media_file(conn: sqlite3.Connection, media_id: int) -> dict | None:
    """An image's own file, the original as it came (a video's too): {path, video}. None if there's none."""
    row = conn.execute("SELECT sha256, ext, type FROM media WHERE id = ?", (media_id,)).fetchone()
    if row is None:
        return None
    return {"path": str(media.path(row["sha256"], row["ext"])), "video": row["type"].startswith("video/")}


# An annotation `a` of the media row being filtered.
_OF_IMAGE = "a.media_id = media.id"


def _where(conn: sqlite3.Connection, filter: Filter, dataset_id: int | None = None) -> tuple[str, list]:
    """SQL condition (and parameters) on `media` for the images matching `filter`: a dataset's, or
    every dataset's. Raises FilterError if it names a class there isn't."""
    parts, params = (["media.dataset_id = ?"], [dataset_id]) if dataset_id is not None else (["true"], [])
    _known(conn, filter, dataset_id)
    if filter.show != "all":
        parts.append("media.annotations != '[]'" if filter.show == "labelled" else "media.annotations = '[]'")
    if filter.split == "none":
        parts.append("media.split IS NULL")
    elif filter.split:
        parts.append("media.split = ?")
        params.append(filter.split)
    if filter.name:
        parts.append("instr(lower(media.name), lower(?)) > 0")
        params.append(filter.name)
    if filter.objects:
        condition, more = filter.objects.sql(f"(SELECT count(*) FROM annotation a WHERE {_OF_IMAGE})")
        parts.append(condition)
        params += more
    for c in filter.conditions:
        condition, more = _object_sql(c)
        parts.append(f"{'NOT ' if c.negate else ''}EXISTS (SELECT 1 FROM annotation a WHERE {_OF_IMAGE} AND {condition})")
        params += more
    return " AND ".join(parts), params


def _known(conn: sqlite3.Connection, filter: Filter, dataset_id: int | None) -> None:
    """FilterError for a class the filter names that the dataset (or no dataset) has: a typo would
    otherwise find nothing and look like an answer."""
    names = {n for c in filter.conditions for n in c.classes}
    if not names:
        return
    if dataset_id is not None:
        have = [c["name"] for c in classes(conn, dataset_id)]
    else:
        have = [r[0] for r in conn.execute("SELECT DISTINCT class FROM annotation")]
    known = {n.casefold() for n in have}
    if missing := sorted(n for n in names if n.casefold() not in known):
        where = "This dataset has no" if dataset_id is not None else "No dataset has a"
        raise FilterError(f"{where} class “{missing[0]}”; the classes: {', '.join(have) or 'none'}")


def _object_sql(c: ObjectCondition) -> tuple[str, list]:
    """SQL condition (and parameters) on an annotation `a`: it meets all of `c` (its sign aside)."""
    parts, params = [], []
    if c.classes:
        parts.append("a.class IN (SELECT value FROM json_each(?))")  # the column's NOCASE decides
        params.append(json.dumps(c.classes))
    for column, r in (("a.w", c.w), ("a.h", c.h), ("a.area", c.area), ("a.aspect", c.aspect)):
        if r:
            condition, more = r.sql(column)
            parts.append(condition)
            params += more
    if c.edge is not None:
        parts.append("a.edge = ?")
        params.append(int(c.edge))
    return " AND ".join(parts) or "true", params


def _wanted(filter: Filter) -> tuple[str, list] | None:
    """SQL condition (and parameters) on an annotation `a`: it's one of the objects the filter
    asks for (meets one of its conditions that aren't negated), or None if it asks for none."""
    wanted = [_object_sql(c) for c in filter.conditions if not c.negate]
    if not wanted:
        return None
    return " OR ".join(f"({condition})" for condition, _ in wanted), [p for _, more in wanted for p in more]


def _matches(conn: sqlite3.Connection, filter: Filter, media_ids: list[int]) -> dict[int, set[int]] | None:
    """For these images, the objects the filter asks for (positions in each image's annotations
    list), or None if it doesn't ask for any."""
    wanted = _wanted(filter)
    if wanted is None:
        return None
    condition, params = wanted
    found: dict[int, set[int]] = {m: set() for m in media_ids}
    rows = conn.execute(f"SELECT a.media_id, a.idx FROM annotation a WHERE a.media_id IN (SELECT value FROM json_each(?)) "
                        f"AND ({condition})", (json.dumps(media_ids), *params))
    for media_id, idx in rows:
        found[media_id].add(idx)
    return found


STAT_FIELDS = ("class", "w", "h", "area", "aspect", "objects")


def stats(conn: sqlite3.Connection, dataset_id: int, field: str, filter: Filter = Filter(), bins: int = 20) -> dict | None:
    """How a measure is spread over the images matching `filter`: "class" counts objects per
    class; "w", "h", "area" and "aspect" give a histogram of the objects (those the filter asks
    for, or all of them); "objects" gives a histogram of objects per image."""
    if _row(conn, dataset_id) is None:
        return None
    where, params = _where(conn, filter, dataset_id)
    if field == "objects":
        rows = conn.execute(f"""SELECT n, count(*) FROM (SELECT (SELECT count(*) FROM annotation a WHERE {_OF_IMAGE}) AS n
                                FROM media WHERE {where}) GROUP BY n ORDER BY n""", params).fetchall()
        return {"field": field, "counts": [{"objects": n, "images": k} for n, k in rows]}
    condition, more = _wanted(filter) or ("true", [])
    objects = f"FROM annotation a JOIN media ON {_OF_IMAGE} WHERE {where} AND ({condition})"
    params += more
    if field == "class":
        rows = conn.execute(f"SELECT a.class, count(*) {objects} GROUP BY a.class ORDER BY 2 DESC", params)
        return {"field": field, "counts": [{"class": name, "objects": n} for name, n in rows]}
    if field not in STAT_FIELDS:
        if field.casefold() in {c["name"].casefold() for c in stored_classes(conn, dataset_id)}:
            raise FilterError(f"“{field}” is a class, not a statistic: GET /api/images?dataset_id={dataset_id}"
                              f"&where={quote(field)} says how many images have one; field=class counts the "
                              "objects of each class")
        raise FilterError(f"There are no statistics for “{field}”; try one of {', '.join(STAT_FIELDS)}")
    column = f"a.{field}"
    low, high, total = conn.execute(f"SELECT min({column}), max({column}), count({column}) {objects}", params).fetchone()
    if not total:
        return {"field": field, "objects": 0, "bins": []}
    width = (high - low) / bins or 1
    rows = dict(conn.execute(
        f"SELECT min(CAST(({column} - ?) / ? AS INTEGER), ?) AS b, count(*) {objects} AND {column} IS NOT NULL GROUP BY b",
        (low, width, bins - 1, *params),
    ).fetchall())
    return {
        "field": field,
        "objects": total,
        "bins": [{"from": low + b * width, "to": low + (b + 1) * width, "objects": rows.get(b, 0)} for b in range(bins)],
    }


def create(conn: sqlite3.Connection, name: str, description: str = "", task: Task | None = None,
           annotator: str | None = None, classes: list[ClassChange] = (),
           kind: Kind = "dataset", studio_id: str | None = None) -> int:
    """Create a dataset or Studio batch, with an optional annotator and classes. Caller commits."""
    dataset_id = conn.execute(
        "INSERT INTO dataset (name, description, task, annotator, kind, studio_id) VALUES (?, ?, ?, ?, ?, ?)",
        (name, description, task, annotator, kind, studio_id),
    ).lastrowid
    if classes:
        set_classes(conn, dataset_id, list(classes))
    return dataset_id


def send_to_dataset(conn: sqlite3.Connection, source_id: int, target_id: int | None = None,
                    name: str | None = None, media_ids: list[int] | None = None) -> dict:
    """Copy a batch's (or dataset's) media rows into an existing or new dataset (zero file copy).
    Caller commits. Raises ValueError if source or target doesn't exist."""
    source = get(conn, source_id)
    if source is None:
        raise ValueError(f"There is no dataset or batch {source_id}")
    if target_id is None:
        target_id = create(conn, (name or source["name"]).strip() or source["name"],
                           source["description"], source["task"], source["annotator"], kind="dataset")
    else:
        target = get(conn, target_id)
        if target is None:
            raise ValueError(f"There is no target dataset {target_id}")
        if target["kind"] != "dataset":
            raise ValueError(f"Target {target_id} is a batch, not a dataset")
    if media_ids is None:
        media_ids = [r[0] for r in conn.execute("SELECT id FROM media WHERE dataset_id = ? ORDER BY id", (source_id,))]
    else:
        valid = {r[0] for r in conn.execute("SELECT id FROM media WHERE dataset_id = ?", (source_id,))}
        if unknown := sorted(set(media_ids) - valid):
            raise ValueError(f"Media {unknown} not in source {source_id}")
    added, _ = add_images(conn, target_id, media_ids) if media_ids else ([], [])
    return {
        "dataset_id": target_id,
        "dataset_name": get(conn, target_id)["name"],
        "added": len(added),
        "already_there": len(media_ids) - len(added),
    }


def update(conn: sqlite3.Connection, dataset_id: int, name: str, description: str, task: Task | None,
           annotator: str | None) -> None:
    """Change a dataset's name, description, type or annotator. Its annotations stay as they are.
    Caller commits."""
    conn.execute("UPDATE dataset SET name = ?, description = ?, task = ?, annotator = ? WHERE id = ?",
                 (name, description, task, annotator, dataset_id))
    _touch(conn, dataset_id)


def _active_jobs(conn: sqlite3.Connection, dataset_id: int, kind: str | None = None) -> int:
    """How many of the dataset's jobs (of one kind, given one) are queued or running."""
    return conn.execute(f"SELECT count(*) FROM job WHERE dataset_id = ?1 AND (?2 IS NULL OR kind = ?2) AND status IN {jobs.ACTIVE}",
                        (dataset_id, kind)).fetchone()[0]


def deletion(conn: sqlite3.Connection, dataset_id: int) -> dict:
    """What deleting the dataset would remove: its `images` and their `annotations`.
    `jobs`: how many of its jobs are queued or running; while there are, it can't be deleted."""
    count = lambda sql: conn.execute(sql, (dataset_id,)).fetchone()[0]
    return {
        "images": image_count(conn, dataset_id),
        "annotations": count("SELECT count(*) FROM annotation a JOIN media m ON m.id = a.media_id WHERE m.dataset_id = ?"),
        "jobs": _active_jobs(conn, dataset_id),
    }


def remove(conn: sqlite3.Connection, dataset_id: int) -> None:
    """Delete a dataset with its images, and commit. The files stay while History can
    bring the images back (history.purge). Raises ValueError while one of its jobs is queued or running."""
    if _active_jobs(conn, dataset_id):
        raise ValueError("The dataset has jobs queued or running; cancel them first")
    with conn:
        conn.execute("DELETE FROM dataset WHERE id = ?", (dataset_id,))


def add_images(conn: sqlite3.Connection, dataset_id: int, media_ids: list[int]) -> tuple[list[int], list[int]]:
    """Copy images and videos (of any dataset) into this one, with their annotations, names, splits
    and what workflows looked for on them (a video with its length, frames and the rate it's worked
    at): new rows on the same files. One whose file it has already stays as it is. The new rows' ids, and each image's id
    here (a copy's, or the one it had already), in the order given. Caller commits."""
    added = sorted(r[0] for r in conn.execute(
        """INSERT INTO media (dataset_id, sha256, ext, type, width, height, name, split, annotations, analysed,
                              duration, frame_count, fps, sample_fps)
           SELECT ?, sha256, ext, type, width, height, name, split, annotations, analysed, duration, frame_count, fps,
                  sample_fps FROM media WHERE id IN (SELECT value FROM json_each(?)) ON CONFLICT DO NOTHING RETURNING id""",
        (dataset_id, json.dumps(media_ids))))
    _arrived(conn, dataset_id, added)
    here = dict(conn.execute(
        """SELECT given.id, copy.id FROM media given JOIN media copy ON copy.sha256 = given.sha256 AND copy.dataset_id = ?
           WHERE given.id IN (SELECT value FROM json_each(?))""", (dataset_id, json.dumps(media_ids))).fetchall())
    return added, [here[m] for m in media_ids]


def _arrived(conn: sqlite3.Connection, dataset_id: int, media_ids: list[int]) -> None:
    """Images that came into the dataset (copied, moved) with their annotations: the classes it
    hasn't had are added, and those it has are spelt its way, on the images where that changes."""
    stored = stored_classes(conn, dataset_id)
    count = len(stored)
    for row in conn.execute("SELECT id, annotations FROM media WHERE id IN (SELECT value FROM json_each(?))",
                            (json.dumps(media_ids),)).fetchall():
        objects = json.loads(row["annotations"])
        if (spelt := _spelt(stored, [dict(o) for o in objects])) != objects:
            conn.execute("UPDATE media SET annotations = ? WHERE id = ?", (json.dumps(spelt), row["id"]))
    if len(stored) > count:
        conn.execute("UPDATE dataset SET classes = ? WHERE id = ?", (json.dumps(stored), dataset_id))
    if media_ids:
        _touch(conn, dataset_id)


def _media_row(conn: sqlite3.Connection, media_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT dataset_id, name, type, annotations FROM media WHERE id = ?", (media_id,)).fetchone()


def set_sample_fps(conn: sqlite3.Connection, media_id: int, sample_fps: float) -> dict | None:
    """Set the rate a video is worked at, frames a second (its own at most): its file name and the
    rate set. Another rate is other frames, so what workflows looked for on it is to do again
    (analysed is emptied). None if it's no video. Caller commits."""
    row = conn.execute(f"""UPDATE media SET sample_fps = min(?1, fps), updated_at = {db.NOW},
                             analysed = CASE WHEN min(?1, fps) = sample_fps THEN analysed ELSE '{{}}' END
                           WHERE id = ?2 AND type LIKE 'video/%' RETURNING name, sample_fps""",
                       (sample_fps, media_id)).fetchone()
    return row and {"filename": row["name"], "sample_fps": row["sample_fps"]}


def timeline(image: dict, frames: list[dict], dataset: dict, hide: bool = False) -> list[dict]:
    """A video's classes over its length: per class it has (the dataset's order and colours; `hide`:
    those the dataset hides left out, as its page draws them), the stretches of its worked
    `frames` (frames()) an object of it is on, each [start, end] in seconds."""
    on: dict[str, set[int]] = {}
    for a in image["annotations"]:
        on.setdefault(a["class"].casefold(), set()).add(a.get("frame", 0))
    ends = [f["time"] for f in frames[1:]] + [image["video"]["duration"]]
    rows = []
    for c in dataset["classes"]:
        there = on.get(c["name"].casefold())
        if not there or (hide and c["hidden"]):
            continue
        bars: list[list[float]] = []
        before = False  # the frame before had one: the stretch goes on
        for f, end in zip(frames, ends):
            here = f["frame"] in there
            if here and before:
                bars[-1][1] = end
            elif here:
                bars.append([f["time"], end])
            before = here
        rows.append({"name": c["name"], "color": c["color"], "bars": bars})
    return rows


def set_annotations(conn: sqlite3.Connection, media_id: int, annotations: list[Annotation],
                    frame: int | None = None) -> str | None:
    """Replace an image's annotations with these; of a video, with `frame`, those on that frame only
    (these are put on it). Returns the image's file name; None if there's no such image. Caller
    commits. ValueError: a frame for an image."""
    row = _media_row(conn, media_id)
    if row is None:
        return None
    objects = [a.stored() for a in annotations]
    if frame is not None:
        if not row["type"].startswith("video/"):
            raise ValueError("An image has no frames: leave out frame")
        kept = [a for a in json.loads(row["annotations"]) if a.get("frame", 0) != frame]
        objects = kept + [o | {"frame": frame} for o in objects]
    save(conn, media_id, row["dataset_id"], objects)
    return row["name"]


Change = Literal["delete_objects", "set_class", "remove_images", "copy_images", "move_images"]
EXAMPLES = 4  # images a change names as examples


def change(conn: sqlite3.Connection, dataset_id: int, filter: Filter, action: Change, class_name: str | None = None,
           to_dataset: int | None = None) -> dict | None:
    """Change the dataset's images matching `filter` all at once, as one action (History undoes it
    whole): delete the objects the filter names in brackets, e.g. (car w:<10), or give them the
    class `class_name`; remove the images from the dataset; or copy or move them, with their
    objects, to `to_dataset` (images whose file it has already stay as they are, in both). Returns
    how many images (and objects) it changed and the first few images; a preview is this, rolled
    back. None if there's no such dataset. Caller commits. Raises ValueError saying why it can't."""
    if _row(conn, dataset_id) is None:
        return None
    media_ids = sample(conn, filter, dataset_id)
    if action in ("delete_objects", "set_class"):
        if action == "set_class" and not class_name:
            raise ValueError("Give class: the class the objects become")
        return {"action": action} | _rewrite(conn, dataset_id, filter, media_ids, class_name if action == "set_class" else None)
    if action == "remove_images":
        conn.execute("DELETE FROM media WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(media_ids),))
        _touch(conn, dataset_id)
        return {"action": action, "images": len(media_ids), "examples": media_ids[:EXAMPLES]}
    if to_dataset is None or to_dataset == dataset_id or _row(conn, to_dataset) is None:
        raise ValueError("Give to_dataset: another dataset's id")
    if action == "move_images":
        moved = [r[0] for r in conn.execute(
            f"""UPDATE OR IGNORE media SET dataset_id = ?, updated_at = {db.NOW}
               WHERE id IN (SELECT value FROM json_each(?)) RETURNING id""", (to_dataset, json.dumps(media_ids)))]
        _arrived(conn, to_dataset, moved)
        _touch(conn, dataset_id)
        done = moved
    else:
        done, _ = add_images(conn, to_dataset, media_ids)
    objects = conn.execute("SELECT count(*) FROM annotation WHERE media_id IN (SELECT value FROM json_each(?))",
                           (json.dumps(done),)).fetchone()[0]
    return {"action": action, "images": len(done), "objects": objects, "examples": done[:EXAMPLES],
            "already_in_target": len(media_ids) - len(done)}


def _rewrite(conn: sqlite3.Connection, dataset_id: int, filter: Filter, media_ids: list[int], class_name: str | None) -> dict:
    """Delete the objects the filter names (class_name None), or give them class_name: those images'
    and objects' counts, and the first images."""
    matches = _matches(conn, filter, media_ids)
    known = stored_classes(conn, dataset_id)
    if matches is None:
        name = quote(known[0]["name"]) if known else "car"
        raise ValueError(f"Say which objects in where, in brackets: ({name}) for every {name}, ({name} w:<80) for "
                         f"the narrow ones, (w:<80) for those of any class")
    changed, objects = [], 0
    for media_id, found in matches.items():
        stored = json.loads(_media_row(conn, media_id)["annotations"])
        if class_name is not None:  # already that class: as it is
            found = {i for i in found if stored[i]["class"].casefold() != class_name.casefold()}
        if not found:
            continue
        save(conn, media_id, dataset_id, [o for i, o in enumerate(stored) if i not in found] if class_name is None
              else [o | {"class": class_name} if i in found else o for i, o in enumerate(stored)], known)
        changed.append(media_id)
        objects += len(found)
    return {"images": len(changed), "objects": objects, "examples": changed[:EXAMPLES]}


def _spelt(stored: list[dict], objects: list[dict]) -> list[dict]:
    """These annotations with each class spelt as the dataset (its classes as kept, `stored`) spells
    it; a name it hasn't had is added to `stored`, with a colour of its own."""
    spellings = {c["name"].casefold(): c["name"] for c in stored}
    for o in objects:
        if o["class"].casefold() not in spellings:
            stored.append({"name": o["class"], "color": _free_color(stored)})
            spellings[o["class"].casefold()] = o["class"]
        o["class"] = spellings[o["class"].casefold()]
    return objects


def save(conn: sqlite3.Connection, media_id: int, dataset_id: int, objects: list[dict],
          stored: list[dict] | None = None) -> None:
    """Write an image's annotations (all of them, as stored), spelt the dataset's way (_spelt;
    `stored`: its classes, read once for many images), keeping a class it hasn't had, and mark the
    image and its dataset changed."""
    stored = stored_classes(conn, dataset_id) if stored is None else stored
    count = len(stored)
    _spelt(stored, objects)
    if len(stored) > count:
        conn.execute("UPDATE dataset SET classes = ? WHERE id = ?", (json.dumps(stored), dataset_id))
    conn.execute(f"UPDATE media SET annotations = ?, updated_at = {db.NOW} WHERE id = ?", (json.dumps(objects), media_id))
    _touch(conn, dataset_id)


def corners(a: dict) -> tuple[float, float, float, float] | None:
    """An annotation's box as corners: its bbox, else its polygon's bounds, else its keypoints'
    (as the annotation table has it); None without any."""
    if a.get("bbox"):
        x, y, w, h = a["bbox"]
        return x, y, x + w, y + h
    points = a.get("segments") or [k["point"] for k in a.get("keypoints") or []]
    if points:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return min(xs), min(ys), max(xs), max(ys)
    return None


def _area(polygon: list) -> float:
    """A polygon's area (shoelace)."""
    return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]))) / 2


def from_detections(detections: pf.Detections, classes: list[str], min_score: float = 0.0) -> tuple[list[Annotation], dict]:
    """Detections (a model's, or labels read from a dataset) as annotations: box, polygon (from the
    mask, as pixelflow outlines it; of several parts the largest, as an annotation has one outline)
    and named keypoints, with the confidence as score; on a video, the frame save_to_babasu marked
    and the tracker's id as track. A detection's class: `classes`' by its class_id (a prompt's
    index, a dataset's class), else the name the model gave it. A crowd region (COCO iscrowd: many
    objects under one mask) is no one object, so it is left out. Also says what was left out:
    {"parts_dropped", "crowd_skipped"}."""
    found, left_out = [], {"parts_dropped": 0, "crowd_skipped": 0}
    for d in detections.masks_to_segments():
        if (d.metadata or {}).get("iscrowd"):
            left_out["crowd_skipped"] += 1
            continue
        if d.confidence is not None and d.confidence < min_score:
            continue
        index = None if d.class_id is None else int(d.class_id)
        name = classes[index] if index is not None and 0 <= index < len(classes) else d.class_name or f"class {index}"
        bbox = None
        if d.bbox:
            x1, y1, x2, y2 = d.bbox
            bbox = (x1, y1, x2 - x1, y2 - y1)
        keypoints = [Keypoint(name=k.name or f"point {k.id}", point=(k.x, k.y)) for k in d.keypoints or []]
        if bbox is None and not d.segments and not keypoints:
            continue
        left_out["parts_dropped"] += len(d.segments or [None]) - 1
        frame = (d.metadata or {}).get("frame")
        track = None if frame is None or d.tracker_id is None else int(d.tracker_id)
        found.append(Annotation(class_=name, bbox=bbox, segments=max(d.segments, key=_area) if d.segments else None,
                                keypoints=keypoints or None, score=d.confidence, frame=frame, track=track))
    return found, left_out


def to_detection(a: dict, index: dict[str, int], keypoint_names: dict[str, int]) -> pf.Detection:
    """An annotation (as stored) as pixelflow has it, for writing a dataset: its box (corners),
    outline and keypoints; its class by `index` (name, ignoring case -> class_id), its keypoints
    numbered by `keypoint_names` (a name not there yet is added)."""
    keypoints = [pf.KeyPoint(*k["point"], id=keypoint_names.setdefault(k["name"], len(keypoint_names)), name=k["name"])
                 for k in a.get("keypoints") or []]
    box = corners(a)
    return pf.Detection(bbox=list(box) if box else None, segments=[a["segments"]] if a.get("segments") else None,
                        keypoints=keypoints or None, class_id=index[a["class"].casefold()], class_name=a["class"])


def with_prompts(listed: list[dict], prompts: dict[str, str]) -> list[dict]:
    """The classes with some prompts changed (class name -> prompt, ignoring case); an empty one is
    the class's name."""
    by_name = {k.casefold(): v for k, v in prompts.items()}
    return [c | {"prompt": by_name[c["name"].casefold()].strip() or c["name"]} if c["name"].casefold() in by_name else c
            for c in listed]


def including(listed: list[dict], names) -> list[dict]:
    """The classes and, after them, those of `names` they haven't (ignoring case): new classes,
    looked for by their names, with no colour yet."""
    have = {c["name"].casefold() for c in listed}
    new = {n.casefold(): n for n in names if n.casefold() not in have}
    return listed + [{"name": n, "prompt": n, "color": None} for n in new.values()]


def add_classes(conn: sqlite3.Connection, dataset_id: int, names) -> None:
    """Add the classes of `names` the dataset hasn't (ignoring case), after its own, in their order.
    Caller commits."""
    listed = classes(conn, dataset_id)
    if len(added := including(listed, names)) > len(listed):
        _keep(conn, dataset_id, added)


def set_prompts(conn: sqlite3.Connection, dataset_id: int, prompts: dict[str, str]) -> None:
    """Change the prompts of some classes (class name -> prompt), the text sent to annotators; a
    name the dataset hasn't yet becomes a class. An empty prompt goes back to the class's name.
    Caller commits."""
    _keep(conn, dataset_id, with_prompts(including(classes(conn, dataset_id), prompts), prompts))


def _keep(conn: sqlite3.Connection, dataset_id: int, listed: list[dict]) -> list[dict]:
    """Keep these as the dataset's classes, in order, each with its colour (a free one if it has
    none), its prompt when it isn't the name, and hidden when it is; returns them as classes() does."""
    kept = []
    for c in listed:
        kept.append({"name": c["name"], "color": (c.get("color") or _free_color(kept)).lower()}
                    | ({"prompt": c["prompt"]} if c.get("prompt") and c["prompt"] != c["name"] else {})
                    | ({"hidden": True} if c.get("hidden") else {}))
    conn.execute("UPDATE dataset SET classes = ? WHERE id = ?", (json.dumps(kept), dataset_id))
    _touch(conn, dataset_id)
    return _classes(kept)


def _class(listed: list[dict], name: str) -> dict:
    """The class of these by its name, ignoring case; ValueError naming those there are."""
    found = next((c for c in listed if c["name"].casefold() == name.casefold()), None)
    if found is None:
        raise ValueError(f"There is no class {name!r}; the classes: {', '.join(c['name'] for c in listed) or 'none'}")
    return found


def class_use(conn: sqlite3.Connection, dataset_id: int) -> dict[str, dict]:
    """Per class (its name, case-folded): how many annotations of it the dataset's images have, and
    on how many images."""
    rows = conn.execute("""SELECT a.class, count(*), count(DISTINCT a.media_id) FROM annotation a
                           JOIN media m ON m.id = a.media_id WHERE m.dataset_id = ? GROUP BY a.class""", (dataset_id,))
    return {name.casefold(): {"annotations": n, "images": k} for name, n, k in rows}


def set_classes(conn: sqlite3.Connection, dataset_id: int, listed: list[ClassChange]) -> list[dict]:
    """Set the dataset's class list to these, in this order: classes it has (by name, ignoring case)
    keep their colour unless given another; new ones are added; one left out is removed. Images are
    never changed: a class images have can't be removed (clear its annotations first, or hide it).
    Returns the classes as set. Caller commits.

    Raises ValueError for a name given twice, or a class left out that images have."""
    current = {c["name"].casefold(): c for c in classes(conn, dataset_id)}
    keep, seen = [], set()
    for c in listed:
        if c.name.casefold() in seen:
            raise ValueError(f"Two classes are named {c.name}")
        seen.add(c.name.casefold())
        old = current.get(c.name.casefold())
        keep.append({"name": old["name"] if old else c.name, "prompt": c.prompt or c.name, "hidden": c.hidden,
                     "color": c.color or (old["color"] if old else None)})
    use = class_use(conn, dataset_id)
    if used := [current[n]["name"] for n in current if n not in seen and n in use]:
        name = used[0]
        raise ValueError(f"Images have {name} ({use[name.casefold()]['annotations']} annotations): clear them first "
                         f"to remove it, or hide it: POST /api/datasets/{dataset_id}/classes/clear "
                         f"{json.dumps({'name': name, 'dry_run': False})} deletes them")
    return _keep(conn, dataset_id, keep)


def edit_classes(conn: sqlite3.Connection, dataset_id: int, add: list[NewClass] = (),
                 change: list[ClassEdit] = (), remove: list[ClassName] = ()) -> list[dict]:
    """Add, change (colour, prompt, hidden) and remove some of the dataset's classes; the others stay
    as they are. Added ones go last. Images are never changed (set_classes). Returns the classes as
    set_classes does. Caller commits. Raises ValueError for a class it doesn't have (saying which it
    has) or as set_classes."""
    current = classes(conn, dataset_id)
    rows = {c["name"].casefold(): {"name": c["name"], "color": c["color"], "hidden": c["hidden"],
                                   "prompt": "" if c["prompt"] == c["name"] else c["prompt"]} for c in current}
    for e in change:
        rows[_class(current, e.name)["name"].casefold()].update(e.model_dump(include={"prompt", "color", "hidden"}, exclude_none=True))
    for name in remove:
        del rows[_class(current, name)["name"].casefold()]
    return set_classes(conn, dataset_id, [ClassChange(**r) for r in rows.values()]
                       + [ClassChange(**c.model_dump()) for c in add])


def _relabel(conn: sqlite3.Connection, dataset_id: int, name: str, to: str | None) -> dict:
    """Give a class's annotations on the dataset's images another class (`to`), or delete them
    (None): how many annotations on how many images."""
    rows = conn.execute("""SELECT DISTINCT m.id, m.annotations FROM media m JOIN annotation a ON a.media_id = m.id
                           WHERE m.dataset_id = ? AND a.class = ?""", (dataset_id, name)).fetchall()
    stored, objects = stored_classes(conn, dataset_id), 0
    for row in rows:
        after = []
        for o in json.loads(row["annotations"]):
            if o["class"].casefold() != name.casefold():
                after.append(o)
            else:
                objects += 1
                if to is not None:
                    after.append(o | {"class": to})
        save(conn, row["id"], dataset_id, after, stored)
    return {"images": len(rows), "annotations": objects}


def rename_class(conn: sqlite3.Connection, dataset_id: int, name: str, new_name: str) -> dict:
    """Rename a class, on the dataset's images too (into another class's name: merged into it, which
    keeps its own colour and prompt): how many annotations on how many images. Caller commits.
    Raises ValueError for a class it doesn't have."""
    current = classes(conn, dataset_id)
    old = _class(current, name)
    into = next((c for c in current if c["name"].casefold() == new_name.casefold() and c is not old), None)
    listed = [c for c in current if c is not old] if into else [c | {"name": new_name} if c is old else c for c in current]
    _keep(conn, dataset_id, listed)
    return _relabel(conn, dataset_id, old["name"], into["name"] if into else new_name)


def clear_class(conn: sqlite3.Connection, dataset_id: int, name: str) -> dict:
    """Delete a class's annotations from the dataset's images; the class stays, now on none (so it
    can be removed): how many annotations on how many images. Caller commits. Raises ValueError for
    a class it doesn't have."""
    return _relabel(conn, dataset_id, _class(classes(conn, dataset_id), name)["name"], None)


def _touch(conn: sqlite3.Connection, dataset_id: int) -> None:
    conn.execute(f"UPDATE dataset SET updated_at = {db.NOW} WHERE id = ?", (dataset_id,))
