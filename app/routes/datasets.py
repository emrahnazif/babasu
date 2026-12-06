"""Datasets: HTML pages (forms post, then redirect), and the same data and actions as JSON under /api."""

import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from app import annotators, db, exports, imports, jobs, media, datasets, runs, segment

Blank = BeforeValidator(lambda v: v or None)  # a form's empty choice is none: Annotated[X | None, Blank]
from app.filters import WHERE, Filter, FilterError, ObjectCondition, Range
from app.formatting import plural
from app.routes import IMAGES, READS, AnnotationOut, Answer, ClassOut, Done, Images, NoImages, Started, ToDownload
from app.templating import query, templates

router = APIRouter()
DB = Annotated[sqlite3.Connection, Depends(db.get)]
Page = Annotated[int, Query(ge=1, description="Which page of the matching images (100 a page), from 1.")]
# Which images: the filter's text form (app/filters.py), e.g. ?where=(car size:8..16) -person
Where = Annotated[str, Query(max_length=2000, description=WHERE)]
FINDER = "The workflow that auto-annotates it, from GET /api/workflows (e.g. sam3); null for none."


# A number field of a form: empty means "no limit".
Number = Annotated[float | None, BeforeValidator(lambda v: v if v not in ("", None) else None)]


def _range(low: float | None, high: float | None) -> Range | None:
    return None if low is None and high is None else Range(min=low, max=high)


class ConditionForm(BaseModel):
    """A filter panel's form (partials/filter-bar.html): the current filter, which object condition to
    change (none: add one), and the `part` the panel shows; the condition's other parts stay.
      class   Has / Doesn't have, and the classes (several: any of them)
      size    width and height, for objects of one class (empty: any class)
      aspect  width / height, for objects of one class
      edge    touching the image's edge or not, for objects of one class"""

    where: str = ""
    index: int | None = None
    part: Literal["class", "size", "aspect", "edge"]
    negate: bool = False
    classes: list[str] = []
    of_class: str = ""
    w_min: Number = None
    w_max: Number = None
    h_min: Number = None
    h_max: Number = None
    aspect_min: Number = None
    aspect_max: Number = None
    edge: bool = True

    def apply(self, filter: Filter) -> Filter:
        found = self.index is not None and 0 <= self.index < len(filter.conditions)
        c = filter.conditions[self.index] if found else ObjectCondition()
        if self.part == "class":
            c = c.model_copy(update={"negate": self.negate, "classes": self.classes})
        else:
            changes = {"classes": [self.of_class] if self.of_class else []}
            if self.part == "size":
                changes |= {"w": _range(self.w_min, self.w_max), "h": _range(self.h_min, self.h_max)}
            elif self.part == "aspect":
                changes["aspect"] = _range(self.aspect_min, self.aspect_max)
            else:
                changes["edge"] = self.edge
            c = c.model_copy(update=changes)
        return filter.with_condition(c, self.index if found else None)


class ObjectCountForm(BaseModel):
    """The filter bar's form for how many objects an image has; both empty: any number."""

    where: str = ""
    objects_min: Number = None
    objects_max: Number = None

    def apply(self, filter: Filter) -> Filter:
        return filter.set(objects=_range(self.objects_min, self.objects_max))


def _filter_page(dataset_id: int, filter: Filter) -> RedirectResponse:
    return RedirectResponse(f"/datasets/{dataset_id}{query({'where': filter.text()})}", status_code=303)


def parse_filter(where: str, name: str | None) -> Filter:
    """The filter from ?where=, with ?name= (a search field's file name) put in it. Raises FilterError."""
    filter = Filter.parse(where)
    return filter if name is None else filter.set(name=name.strip())


def click_loading(request: Request, error: segment.Loading) -> JSONResponse:
    """For the API (registered in app/server.py): the click model isn't in memory yet, a 409
    saying so, with its load job (`loading`: id, status, ahead) for the editor to wait on."""
    return JSONResponse({"detail": str(error), "loading": error.job | {"model": error.name}}, status_code=409)


def filter_error(request: Request, error: FilterError) -> JSONResponse:
    """For the API (registered in app/server.py): a filter that can't be used is a 422 with
    the reason in words. The pages show the reason above the images instead."""
    return JSONResponse({"detail": str(error)}, status_code=422)


TASK = "What its annotations are: boxes (detection), outlines (segmentation) or points (keypoints)."


UNNAMED = "Untitled dataset"  # a dataset's name until it's given one


class DatasetFields(BaseModel):
    """A dataset's name, description and type, none of them required."""

    name: Annotated[datasets.Name, BeforeValidator(lambda v: v or UNNAMED)] = Field(
        UNNAMED, description="The dataset's name, e.g. Street cars.")
    description: datasets.Description = Field("", description="What it's for, in a sentence or two.")
    task: Annotated[datasets.Task | None, Blank] = Field(None, description=TASK)


class NewDataset(DatasetFields):
    """A new dataset (or Studio batch), with its classes and images, all optional."""

    model_config = ConfigDict(extra="forbid")
    kind: datasets.Kind = Field("dataset", description="dataset (default) or batch (a Studio run).")
    studio_id: str | None = Field(None, description="For a batch: the Studio app/workflow id that produced it.")
    classes: list[datasets.NewClass] = Field([], description="The kinds of objects to annotate, in order.")
    images: Images | None = Field(None, description="Images to copy into it, with their annotations. " + IMAGES)


Prompt = datasets.Prompt


class DatasetChanges(DatasetFields):
    """A dataset's name, description, type and annotator, all of them, when it's changed.
    Left out (a form's empty choice), the annotator is the one suggested for its type."""

    annotator: Annotated[annotators.Finder | None, Blank] = Field(None, description=FINDER)


class DatasetPatch(BaseModel):
    """Changes to a dataset: only the fields given change; the others stay as they are."""

    model_config = ConfigDict(extra="forbid")
    name: datasets.Name | None = Field(None, description="A new name.")
    description: datasets.Description | None = Field(None, description="A new description.")
    task: datasets.Task | None = Field(None, description=TASK)
    annotator: annotators.Finder | None = Field(None, description=FINDER)


class DatasetForm(DatasetChanges):
    """The dataset form (datasets/form.html; the new dataset page has no annotator): the class
    rows, one value of each per row (an existing class's name can't be edited there: Rename), and
    the names of the hidden ones."""

    class_name: list[str] = []
    class_color: list[str] = []
    class_prompt: list[str] = []
    class_hidden: list[str] = []

    def rows(self) -> list[dict]:
        return [{"name": n, "color": c, "prompt": p, "hidden": n in self.class_hidden}
                for n, c, p in zip(self.class_name, self.class_color, self.class_prompt, strict=True)]

    def classes(self) -> list[datasets.ClassChange]:
        return [datasets.ClassChange(**row) for row in self.rows()]


class AutoAnnotateForm(BaseModel):
    """The auto-annotate dialog: each class's prompt (class_name and prompt in the same order), the
    classes to run (`use`), other things to find typed (`find`, comma-separated: new classes, each
    found by its name), and whether to save the prompts, run (saving them too), or try them."""

    where: str = Field("", max_length=2000)
    class_name: list[str] = []
    prompt: list[Prompt] = []
    use: list[str] = []
    find: str = Field("", max_length=1000)
    min_score: float = Field(0.0, ge=0, le=1)
    again: bool = False
    step: Literal["run", "save", "try"] = "run"  # not "action": a field by that name hides the form's action

    def classes(self) -> list[str]:
        return self.use + [name.strip() for name in self.find.split(",") if name.strip()]


class DatasetExport(BaseModel):
    """Where and how to export a dataset's images."""

    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, description="A new or empty folder on this computer, e.g. \"~/Desktop/potholes-export\".")
    format: exports.Format = Field("coco", description="coco or yolo: the images (hardlinked on the same drive, under their "
                                   "own names) with their boxes, outlines and keypoints, by split; videos are left out. "
                                   f"csv: {exports.CSV_NAME}, one row per object (box in pixels: x, y, w, h) and one for each "
                                   "image without objects.")
    where: str = Field("", max_length=2000, description="Only the images matching this filter; empty for all. " + WHERE)


class ImageImport(BaseModel):
    """Files and folders on this computer or a NAS. Blank entries (an empty path field) are ignored."""

    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(description="Image files and folders (searched with their subfolders), e.g. [\"~/Desktop/potholes\"]. "
                             "A labelled dataset comes in with its labels and splits: a COCO .json, YOLO .yaml or Pascal VOC "
                             ".xml, a folder holding a YOLO .yaml or COCO .json, or a .zip of one.")

    @field_validator("paths")
    @classmethod
    def _not_blank(cls, paths: list[str]) -> list[str]:
        paths = [p.strip() for p in paths if p.strip()]
        if not paths:
            raise ValueError("give at least one file or folder")
        return paths


# --- What the API answers ---


class ClassCounted(ClassOut):
    annotation_count: int = Field(description="How many objects of this class the dataset's images have.")


class DatasetOut(Answer):
    id: int = Field(description="The dataset's or batch's id.")
    kind: datasets.Kind = Field(description="dataset or batch.")
    studio_id: str | None = Field(None, description="For a batch: the Studio app/workflow that produced it.")
    name: str
    description: str
    task: datasets.Task | None = Field(description=TASK + " Null: not chosen.")
    annotator: str | None = Field(description=FINDER + " Null: the one suggested for its type.")
    created_at: str = Field(description="When it was made, UTC (ISO 8601).")
    updated_at: str = Field(description="When it last changed, UTC (ISO 8601).")


class DatasetWithClasses(DatasetOut):
    classes: list[ClassOut] = Field(description="Its classes, in order.")


class Counted(DatasetOut):
    image_count: int = Field(description="How many images it has.")
    labelled_count: int = Field(description="How many of them have at least one object.")


class DatasetListed(Answer):
    """A dataset or batch in the list: what tells it apart and its counts (GET /api/datasets/{id} has the rest)."""

    id: int = Field(description="The dataset's or batch's id.")
    kind: datasets.Kind = Field(description="dataset or batch.")
    studio_id: str | None = Field(None, description="For a batch: its Studio app/workflow id.")
    name: str
    task: datasets.Task | None = Field(description=TASK + " Null: not chosen.")
    image_count: int = Field(description="How many images it has.")
    labelled_count: int = Field(description="How many of them have at least one object.")
    class_count: int = Field(description="How many classes it has.")


class ImageListed(Answer):
    media_id: int = Field(description="The image's id: GET /api/images/{media_id}, the page /images/{media_id}.")
    filename: str = Field(description="Its file name.")
    split: str | None = Field(description="train, val or test, if set; null if not.")
    class_counts: dict[str, int] = Field(description="How many objects of each class it has, by class name "
                                         "(the objects themselves are its annotations).")
    width: int | None = Field(None, description="In pixels (with ?annotations=1).")
    height: int | None = Field(None, description="In pixels (with ?annotations=1).")
    annotations: list[AnnotationOut] | None = Field(None, description="Its objects with their shapes (with ?annotations=1).")
    matches: list[int] | None = Field(None, description="With annotations, when the filter asks for objects (in "
                                      "brackets): the positions in `annotations` of the objects it found.")


class VideoOut(Answer):
    duration: float = Field(description="Seconds.")
    frame_count: int = Field(description="Frames in the file; an annotation's frame is one of them, from 0.")
    fps: float = Field(description="The file's frame rate.")
    sample_fps: float = Field(description="The rate it's worked at, frames a second: those frames are shown, annotated and "
                              "analysed (GET /api/images/{id}/frames lists them); PATCH /api/images/{id} changes it.")


class FrameOut(Answer):
    frame: int = Field(description="Its number in the file, from 0: what an annotation's frame says. "
                       "GET /api/images/{id}/frames/{frame} is its picture (JPEG).")
    time: float = Field(description="Seconds from the start.")


class VideoChange(BaseModel):
    """A change to a video."""

    model_config = ConfigDict(extra="forbid")
    sample_fps: float = Field(gt=0, description="The rate it's worked at, frames a second (its own rate at most).")


class ImageOut(ImageListed):
    dataset_id: int = Field(description="The dataset it's in.")
    type: str = Field(description="What its file is (MIME type), e.g. image/jpeg or video/mp4.")
    video: VideoOut | None = Field(description="A video's facts; null for an image.")
    width: int = Field(description="In pixels.")
    height: int = Field(description="In pixels.")
    url: str = Field(description="The full image.")
    thumb_url: str = Field(description="A small version of it.")
    annotations: list[AnnotationOut] = Field(description="Its objects with their shapes.")


class DatasetDetail(Counted):
    classes: list[ClassCounted] = Field(description="Its classes, in order, each with its object count.")
    filter: str = Field(description="The filter as applied (?where=, its text form).")
    match_count: int = Field(description="How many images match the filter (all of them without one).")
    page: int = Field(description="This page's number, from 1.")
    pages: int = Field(description="How many pages the matching images make.")
    images: list[ImageListed] = Field(description="This page of the matching images, by file name.")
    importing: bool = Field(description="Images are being imported into it (a job queued or running): more are on their way.")


class ImageDetail(ImageOut):
    dataset: DatasetWithClasses = Field(description="The dataset it's in.")
    filter: str = Field(description="The filter as applied (?where=), which previous and next follow.")
    position: int = Field(description="Its place among the matching images, from 1.")
    match_count: int = Field(description="How many images match the filter.")
    previous_id: int | None = Field(description="The media_id of the matching image before it; null for the first.")
    next_id: int | None = Field(description="The media_id of the matching image after it; null for the last.")


class ClassCount(Answer):
    class_: str = Field(alias="class", description="The class's name.")
    objects: int = Field(description="How many objects of it.")


class ObjectsPerImage(Answer):
    objects: int = Field(description="A number of objects.")
    images: int = Field(description="How many images have that many.")


class Bin(Answer):
    from_: float = Field(alias="from", description="Where the bin starts (included).")
    to: float = Field(description="Where it ends.")
    objects: int = Field(description="How many objects measure in it.")


class Stats(Answer):
    field: str = Field(description="What was measured (?field=).")
    counts: list[ClassCount] | list[ObjectsPerImage] | None = Field(
        None, description="class: objects per class, most first; objects: images per number of objects.")
    objects: int | None = Field(None, description="w, h, area, aspect: how many objects were measured.")
    bins: list[Bin] | None = Field(None, description="w, h, area, aspect: 20 equal bins from the smallest to the largest.")


class Deletion(Answer):
    images: int = Field(description="Images the dataset has.")
    annotations: int = Field(description="Their objects.")
    jobs: int = Field(description="Its jobs queued or running; deleting is refused while there are any.")


class AnnotateOverview(Answer):
    annotator: str | None = Field(description="The annotator the dataset uses; null: none (keypoints).")
    images: int = Field(description="How many images match the filter.")
    pending: dict[str, int] = Field(description="Per class: how many of those images it hasn't been auto-annotated on.")
    to_download: list[ToDownload] = Field(description="The annotator's models still to download (a run downloads them first).")


class Created(Done):
    id: int = Field(description="The new dataset's id.")


class DatasetCreated(Created):
    classes: list[ClassOut] = Field(description="Its classes.")


class ClassesOut(Done):
    classes: list[ClassOut] = Field(description="The dataset's classes now, in order.")



def _detail(conn: sqlite3.Connection, dataset_id: int, page: int, filter: Filter, page_size: int = datasets.PAGE_SIZE) -> dict:
    dataset = datasets.detail(conn, dataset_id, page, filter, page_size)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    return dataset


def _image(conn: sqlite3.Connection, media_id: int, filter: Filter) -> dict:
    image = datasets.image(conn, media_id, filter)
    if image is None:
        raise HTTPException(404, "Image not found")
    return image


def _exists(conn: sqlite3.Connection, dataset_id: int) -> None:
    if datasets.get(conn, dataset_id) is None:
        raise HTTPException(404, "Dataset not found")


@contextmanager
def _writing(conn: sqlite3.Connection, dataset_id: int, dry_run: bool = False):
    """A change to a dataset, committed at the end (`dry_run`: done, then rolled back, so what it
    says it changed is exactly what it would): 404 if there's no such dataset."""
    _exists(conn, dataset_id)
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    if dry_run:
        conn.rollback()
    else:
        conn.commit()


def _started(start: Callable[[], dict | None]) -> dict:
    """What an annotator's start (annotators.start, try_) returned: 404 if there's no such
    dataset, 422 with the reason it can't start."""
    try:
        started = start()
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if started is None:
        raise HTTPException(404, "Dataset not found")
    return started


def _update(conn: sqlite3.Connection, dataset_id: int, changed: DatasetChanges,
            classes: list[datasets.ClassChange] | None = None) -> None:
    """Change the dataset, and set its classes if given. Raises ValueError (see datasets.set_classes)."""
    with _writing(conn, dataset_id):
        datasets.update(conn, dataset_id, changed.name, changed.description, changed.task, changed.annotator)
        if classes is not None:
            datasets.set_classes(conn, dataset_id, classes)


def _delete(conn: sqlite3.Connection, dataset_id: int) -> None:
    """Delete the dataset with its images. 409 while its jobs run."""
    _exists(conn, dataset_id)
    try:
        datasets.remove(conn, dataset_id)
    except ValueError as e:
        raise HTTPException(409, str(e)) from None


def _create(conn: sqlite3.Connection, new: DatasetFields, classes: list[datasets.ClassChange]) -> int:
    """Create the dataset or batch with its classes. Raises ValueError (see datasets.set_classes). Caller commits."""
    kind = getattr(new, "kind", "dataset")
    studio_id = getattr(new, "studio_id", None)
    return datasets.create(conn, new.name, new.description, new.task, None, classes, kind=kind, studio_id=studio_id)


def _form_page(request: Request, conn: sqlite3.Connection, dataset_id: int | None = None,
               form: DatasetForm | None = None, error: str | None = None) -> HTMLResponse:
    """The new dataset page, or a dataset's edit page; after a refused save, with what was typed and why."""
    dataset, values, counts, deletion = None, {"task": None, "classes": []}, {}, None
    if dataset_id is not None:
        dataset = values = datasets.get(conn, dataset_id)
        if dataset is None:
            raise HTTPException(404, "Dataset not found")
        use = datasets.class_use(conn, dataset_id)
        counts = {c["name"]: use[c["name"].casefold()] for c in dataset["classes"] if c["name"].casefold() in use}
        deletion = datasets.deletion(conn, dataset_id)
    if form is not None:
        values = values | form.model_dump() | {"classes": form.rows()}
    return templates.TemplateResponse(
        request, "datasets/form.html",
        {"dataset": dataset, "values": values, "counts": counts, "deletion": deletion, "palette": datasets.PALETTE,
         "saved_names": {c["name"] for c in dataset["classes"]} if dataset else set(), "error": error},
        status_code=422 if error else 200,
    )


def _set_annotations(conn: sqlite3.Connection, media_id: int, annotations: list[datasets.Annotation],
                     frame: int | None = None) -> str:
    """Set an image's annotations (a video's on `frame`); its file name. 404 if there's no such
    image, 422 for a frame of an image."""
    try:
        with conn:
            filename = datasets.set_annotations(conn, media_id, annotations, frame)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if filename is None:
        raise HTTPException(404, "Image not found")
    return filename


def _start_import(conn: sqlite3.Connection, dataset_id: int, request: ImageImport) -> int:
    """Start an import job; the paths are checked by the job, so a bad path shows up in its result."""
    _exists(conn, dataset_id)
    params = {"dataset_id": dataset_id, "paths": request.paths}
    return jobs.start(conn, imports.KIND, params, dataset_id)


# --- Pages ---


@router.get("/datasets", response_class=HTMLResponse)
def dataset_list(request: Request, conn: DB):
    return templates.TemplateResponse(request, "datasets/list.html", {"datasets": datasets.list_all(conn, kind="dataset")})


@router.get("/datasets/new", response_class=HTMLResponse)
def new_dataset_page(request: Request, conn: DB):
    return _form_page(request, conn)


@router.post("/datasets")
def create_dataset(request: Request, form: Annotated[DatasetForm, Form()], conn: DB):
    try:
        with conn:
            dataset_id = _create(conn, form, form.classes())
    except ValueError as e:
        return _form_page(request, conn, form=form, error=str(e))
    return RedirectResponse(f"/datasets/{dataset_id}", status_code=303)


@router.get("/datasets/{dataset_id}", response_class=HTMLResponse)
def dataset_page(request: Request, dataset_id: int, conn: DB, where: Where = "", name: str | None = None, page: Page = 1):
    """A filter that can't be used shows why, over all of the dataset's images."""
    try:
        filter, error = parse_filter(where, name), None
        dataset = _detail(conn, dataset_id, page, filter)
    except FilterError as e:
        filter, error = Filter(), str(e)
        dataset = _detail(conn, dataset_id, 1, filter)
    dataset["images"] = [datasets.drawn(i, dataset) for i in dataset["images"]]
    context = {"dataset": dataset, "filter": filter, "error": error, "where": where,
               "auto": annotators.overview(conn, dataset_id, filter), "tried": annotators.latest_try(conn, dataset_id)}
    return templates.TemplateResponse(request, "datasets/dataset.html", context)


@router.post("/datasets/{dataset_id}/conditions")
def set_condition(dataset_id: int, form: Annotated[ConditionForm, Form()]):
    """Add or change one object condition of the page's filter (one part of it), and show the result."""
    return _filter_page(dataset_id, form.apply(Filter.parse(form.where)))


@router.post("/datasets/{dataset_id}/object-count")
def set_object_count(dataset_id: int, form: Annotated[ObjectCountForm, Form()]):
    """Set (or clear) how many objects the page's filter asks an image to have."""
    return _filter_page(dataset_id, form.apply(Filter.parse(form.where)))


@router.get("/images/{media_id}", response_class=HTMLResponse)
def image_page(request: Request, media_id: int, conn: DB, where: Where = "", frame: int | None = None):
    """An image in the editor; a video one worked frame at a time (`frame`, else its first), with
    its timeline."""
    try:
        image = _image(conn, media_id, Filter.parse(where))
    except FilterError:  # the dataset page says why; here, step through all images instead
        image = _image(conn, media_id, Filter())
    dataset, video = image["dataset"], {}
    count = len(datasets.drawn(image, dataset)["annotations"])  # those the page shows, on every frame
    if image["video"]:
        frames = datasets.frames(conn, media_id)
        # The worked frame at or before the one asked for, and the one after it.
        at = max((i for i, f in enumerate(frames) if f["frame"] <= (frame or 0)), default=0)
        frame = frames[at]["frame"]
        video = {"frames": frames, "time": frames[at]["time"], "next_frame": frames[at + 1]["frame"] if at + 1 < len(frames) else None,
                 "timeline": datasets.timeline(image, frames, dataset, hide=True), "rates": _rates(image["video"])}
    image = datasets.drawn(image, dataset, frame)
    annotator = annotators.annotator_of(dataset)
    context = {"image": image, "frame": frame, "count": count, "annotator": annotator, "palette": datasets.PALETTE,
               "to_download": runs.to_download(annotator) if annotator else [], "click_tool": segment.tool(conn)} | video
    return templates.TemplateResponse(request, "datasets/image.html", context)


def _rates(video: dict) -> list[tuple[float, str]]:
    """The rates a video can be worked at, as its page offers them: a few, the one it has, every frame."""
    fps = video["fps"]
    rates = sorted({*(r for r in (1, 2, 5, 10) if r < fps), video["sample_fps"], fps})
    return [(r, f"Every frame ({r:g} a second)" if r == fps else _per_second(r)) for r in rates]


def _per_second(rate: float) -> str:
    return f"{plural(rate, 'frame')} a second"


@router.post("/images/{media_id}/sample-fps")
def set_sample_fps(media_id: int, conn: DB, sample_fps: Annotated[float, Form(gt=0)],
                   where: Annotated[str, Form()] = "", frame: Annotated[int | None, Form()] = None):
    """Set the rate the video is worked at, and show it again at the same frame."""
    _set_sample_fps(conn, media_id, sample_fps)
    return RedirectResponse(f"/images/{media_id}" + query({"where": where, "frame": frame}), status_code=303)


def _set_sample_fps(conn: sqlite3.Connection, media_id: int, sample_fps: float) -> dict:
    with conn:
        changed = datasets.set_sample_fps(conn, media_id, sample_fps)
    if changed is None:
        raise HTTPException(404, "Video not found")
    return changed


@router.post("/images/{media_id}/annotate")
def auto_annotate_image(media_id: int, conn: DB):
    """Auto-annotate the image open in the editor, for all classes, even those it's done for (new
    objects that are already there are left out)."""
    image = _image(conn, media_id, Filter())
    _started(lambda: annotators.start(conn, image["dataset_id"], again=True, media_ids=[media_id]))
    return RedirectResponse(f"/images/{media_id}", status_code=303)


def _relabelled(conn: sqlite3.Connection, dataset_id: int, relabel: Callable[[], dict], dry_run: bool = False) -> dict:
    """A rename or clear of a class (datasets.rename_class, clear_class), committed unless
    `dry_run`: how many annotations on how many images. 404 without the dataset, 422 with why."""
    try:
        with _writing(conn, dataset_id, dry_run=dry_run):
            return relabel()
    except ValueError as e:
        raise HTTPException(422, str(e)) from None


@router.post("/datasets/{dataset_id}/classes/rename")
def rename_class(dataset_id: int, name: Annotated[datasets.ClassName, Form()], new_name: Annotated[datasets.ClassName, Form()],
                 conn: DB):
    """The edit page's Rename (confirmed in its dialog)."""
    _relabelled(conn, dataset_id, lambda: datasets.rename_class(conn, dataset_id, name, new_name))
    return RedirectResponse(f"/datasets/{dataset_id}/edit#classes-section", status_code=303)


@router.post("/datasets/{dataset_id}/classes/clear")
def clear_class(dataset_id: int, name: Annotated[datasets.ClassName, Form()], conn: DB):
    """The edit page's Clear annotations (confirmed in its dialog)."""
    _relabelled(conn, dataset_id, lambda: datasets.clear_class(conn, dataset_id, name))
    return RedirectResponse(f"/datasets/{dataset_id}/edit#classes-section", status_code=303)


@router.get("/datasets/{dataset_id}/edit", response_class=HTMLResponse)
def edit_dataset_page(request: Request, dataset_id: int, conn: DB):
    return _form_page(request, conn, dataset_id)


@router.post("/datasets/{dataset_id}/edit")
def edit_dataset(request: Request, dataset_id: int, form: Annotated[DatasetForm, Form()], conn: DB):
    try:
        _update(conn, dataset_id, form, form.classes())
    except ValueError as e:
        return _form_page(request, conn, dataset_id, form, str(e))
    return RedirectResponse(f"/datasets/{dataset_id}", status_code=303)


@router.post("/datasets/{dataset_id}/annotate")
def auto_annotate(dataset_id: int, form: Annotated[AutoAnnotateForm, Form()], conn: DB):
    """Try the dialog's prompts on a few images (nothing saved), or save them, then (Run) start
    auto-annotating the classes ticked."""
    filter = Filter.parse(form.where)
    try:
        prompts = dict(zip(form.class_name, form.prompt, strict=True))
        if form.step == "try":
            _started(lambda: annotators.try_(conn, dataset_id, filter, classes=form.classes(), prompts=prompts))
        else:
            with _writing(conn, dataset_id):
                datasets.set_prompts(conn, dataset_id, prompts)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if form.step == "run":
        _started(lambda: annotators.start(conn, dataset_id, filter, classes=form.classes(), min_score=form.min_score,
                                          again=form.again))
    return RedirectResponse(f"/datasets/{dataset_id}{query({'where': form.where})}", status_code=303)


@router.post("/datasets/{dataset_id}/delete")
def delete_dataset(dataset_id: int, conn: DB):
    _delete(conn, dataset_id)
    return RedirectResponse("/datasets", status_code=303)


@router.post("/datasets/from-files")
def dataset_from_files(conn: DB, paths: Annotated[list[str], Form()] = [],
                       files: Annotated[list[UploadFile], File()] = [],
                       file_names: Annotated[list[str], Form()] = [],
                       kind: Annotated[datasets.Kind, Form()] = "dataset",
                       studio_id: Annotated[str | None, Form()] = None):
    """A dataset or Studio batch made from dropped local paths or uploaded browser files."""
    clean_paths = [p.strip() for p in paths if p.strip()]
    real_files = [f for f in files if f.filename]
    if not clean_paths and not real_files:
        return RedirectResponse("/", status_code=303)

    if clean_paths:
        dataset_id, _ = imports.into_new_dataset(conn, clean_paths, kind=kind, studio_id=studio_id)
        if real_files:
            imports.store_uploads(conn, dataset_id, real_files, file_names or None)
    else:
        names = [file_names[i] if i < len(file_names) and file_names[i].strip() else f.filename
                 for i, f in enumerate(real_files)]
        with conn:
            dataset_id = datasets.create(conn, imports.name_for(names), kind=kind, studio_id=studio_id)
        imports.store_uploads(conn, dataset_id, real_files, names)

    return RedirectResponse(f"/datasets/{dataset_id}", status_code=303)


@router.post("/datasets/{dataset_id}/to-dataset")
def send_batch_to_dataset(dataset_id: int, conn: DB, target_id: Annotated[int | None, Form()] = None):
    """Copy a Studio batch's media rows into a curated dataset (zero file copy) and open it."""
    try:
        with conn:
            result = datasets.send_to_dataset(conn, dataset_id, target_id=target_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from None
    return RedirectResponse(f"/datasets/{result['dataset_id']}", status_code=303)


@router.post("/datasets/{dataset_id}/export")
def export_dataset(dataset_id: int, form: Annotated[DatasetExport, Form()], conn: DB):
    """The Export dialog: start exporting (a background job) the images the page shows."""
    _start_export(conn, dataset_id, form)
    return RedirectResponse(f"/datasets/{dataset_id}{query({'where': form.where})}", status_code=303)


def _start_export(conn: sqlite3.Connection, dataset_id: int, request: DatasetExport) -> int:
    _exists(conn, dataset_id)
    try:
        return exports.start(conn, dataset_id, request.path, request.format, request.where)
    except ValueError as e:  # FilterError is one
        raise HTTPException(422, str(e)) from None


@router.post("/datasets/{dataset_id}/import")
def import_images(dataset_id: int, conn: DB, paths: Annotated[list[str], Form()] = [],
                  files: Annotated[list[UploadFile], File()] = [],
                  file_names: Annotated[list[str], Form()] = []):
    """Imports local paths (as a background job) and/or uploaded browser files directly into the dataset."""
    _exists(conn, dataset_id)
    clean_paths = [p.strip() for p in paths if p.strip()]
    real_files = [f for f in files if f.filename]
    if not clean_paths and not real_files:
        raise HTTPException(422, "Give at least one file, folder, or upload")
    if real_files:
        imports.store_uploads(conn, dataset_id, real_files, file_names or None)
    if clean_paths:
        _start_import(conn, dataset_id, ImageImport(paths=clean_paths))
    return RedirectResponse(f"/datasets/{dataset_id}", status_code=303)


# --- API ---


class FoundDataset(Answer):
    id: int
    name: str
    page: str = Field(description="Its page in the app.")


class FoundImage(Answer):
    media_id: int
    filename: str
    dataset_id: int
    dataset: str = Field(description="Its dataset's name.")
    page: str = Field(description="Its page in the app.")


class FoundWorkflow(Answer):
    id: str
    name: str
    page: str = Field(description="Its page in the app (the builder).")


class Found(Answer):
    datasets: list[FoundDataset]
    images: list[FoundImage] = Field(description="The first 20, by file name.")
    image_count: int = Field(description="How many images match in all.")
    workflows: list[FoundWorkflow]


class DatasetChange(BaseModel):
    """A change to a dataset's images matching a filter, all at once."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    action: datasets.Change = Field(description="delete_objects or set_class (the objects the filter names in "
                                    "brackets, e.g. (car w:<10)); remove_images; copy_images or move_images (to "
                                    "to_dataset_id, with their objects).")
    where: str = Field("", max_length=2000, description=WHERE)
    class_: datasets.ClassName | None = Field(None, alias="class", description="set_class: the class the objects "
                                              "become (its name; a new name is a new class).")
    to_dataset_id: int | None = Field(None, description="copy_images, move_images: the dataset they go to.")
    dry_run: bool = Field(True, description="Only say what would change (how many, a few of the images), changing "
                          "nothing; false to change it.")


class ChangeOut(Done):
    action: str
    dry_run: bool = Field(description="Nothing was changed: this is what would be.")
    images: int = Field(description="How many images it changes (only those that change).")
    objects: int | None = Field(None, description="How many objects it deletes, gives a class, or copies.")
    examples: list[int] = Field(description="The first few of those images (media ids).")
    already_in_target: int | None = Field(None, description="Copying: images the other dataset has already (left as they are).")


@router.post("/api/datasets/{dataset_id}/changes", response_model=ChangeOut, response_model_exclude_unset=True)
def api_change(dataset_id: int, change: DatasetChange, conn: DB) -> dict:
    """Changes the dataset's images matching a filter all at once: deletes the objects it names or
    gives them a class, removes the images, or copies or moves them to another dataset. Unless
    dry_run is false, nothing changes: the answer says what would (how many images and objects, the
    first images). History undoes a change whole."""
    with _writing(conn, dataset_id, dry_run=change.dry_run):
        try:
            changed = datasets.change(conn, dataset_id, Filter.parse(change.where), change.action, change.class_,
                                      change.to_dataset_id)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        return changed | {"dry_run": change.dry_run, "did": _change_done(conn, change, changed)}


# How a preview says it is one, and how to do it.
PREVIEW = " (a preview: nothing has changed yet; the same call with dry_run false does it)"


def _change_done(conn: sqlite3.Connection, change: DatasetChange, changed: dict) -> str:
    """What a change did, or would (a preview): "Deleted 44 objects on 5 images"."""
    images, objects = plural(changed["images"], "image"), plural(changed.get("objects") or 0, "object")
    target = change.to_dataset_id and datasets.get(conn, change.to_dataset_id)
    to = f" to {target['name']}" if target else ""
    would, did, what = {"delete_objects": ("delete", "Deleted", f"{objects} on {images}"),
                        "set_class": ("change the class of", "Changed the class of", f"{objects} on {images}"),
                        "remove_images": ("remove", "Removed", images),
                        "copy_images": ("copy", "Copied", images + to),
                        "move_images": ("move", "Moved", images + to)}[change.action]
    return f"Would {would} {what}{PREVIEW}" if change.dry_run else f"{did} {what}"


class StoredImage(Answer):
    media_id: int = Field(description="The image's id: GET /api/images/{media_id}.")
    dataset_id: int = Field(description="The dataset it's in.")
    filename: str = Field(description="Its file name.")
    split: str | None = Field(description="train, val or test, if set; null if not.")
    width: int = Field(description="In pixels.")
    height: int = Field(description="In pixels.")
    class_counts: dict[str, int] = Field(description="How many objects of each class it has, by class name "
                                         "(GET /api/images/{media_id} has the objects themselves).")


class ImagesOut(Answer):
    count: int = Field(description="How many images they are.")
    images: list[StoredImage] = Field(description=f"The first {datasets.PAGE_SIZE} of them.")


@router.get("/api/images", response_model=ImagesOut)
def api_images(images: Annotated[Images, Query()], conn: DB) -> dict:
    """Images named one way (an image set, e.g. ?where=tomato: those of every dataset with a tomato):
    how many, and the first of them, each with its id (what an image's operations take), dataset and file name."""
    try:
        ids = images.ids(conn)
    except NoImages:
        return {"count": 0, "images": []}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return {"count": len(ids), "images": [{field: image[field] for field in StoredImage.model_fields}
                                          for image in media.listed(conn, ids[:datasets.PAGE_SIZE])]}


@router.get("/api/search", response_model=Found)
def api_search(conn: DB, q: Annotated[str, Query(min_length=1, description="Part of a name, e.g. street or img_0042.")]) -> dict:
    """Datasets, images and workflows whose name contains `q` (ignoring case), each with its page."""
    text = q.strip()
    found = datasets.named(conn, text)
    return {
        "datasets": [p | {"page": f"/datasets/{p['id']}"} for p in found["datasets"]],
        "images": [i | {"page": f"/images/{i['media_id']}"} for i in found["images"]],
        "image_count": found["image_count"],
        "workflows": [w | {"page": f"/workflows/{w['id']}/edit"} for w in runs.named(text)],
    }


@router.get("/api/datasets", response_model=list[DatasetListed], response_model_exclude_unset=True)
def api_dataset_list(conn: DB,
                     kind: Annotated[Literal["dataset", "batch", "all"], Query(
                         description="Which to list: dataset (default), batch (Studio runs), or all.")] = "dataset",
                     studio_id: Annotated[str | None, Query(description="Only batches of this Studio app/workflow.")] = None,
                     limit: Annotated[int | None, Query(
                         ge=1, description="Only this many (the most recently changed first); all if not given.")] = None,
                     offset: Annotated[int, Query(ge=0, description="Skip this many first: ?limit=50&offset=50 is the next 50.")] = 0) -> list[dict]:
    """Every dataset (or Studio batch, or all), most recently changed first."""
    wanted = None if kind == "all" else kind
    return [{k: p[k] for k in DatasetListed.model_fields} for p in datasets.list_all(conn, limit, offset, kind=wanted, studio_id=studio_id)]


@router.post("/api/datasets", status_code=201, response_model=DatasetCreated)
def api_create_dataset(new: NewDataset, conn: DB) -> dict:
    """Creates a dataset, with classes and images copied into it if given (none is required).
    Returns its id and classes. 422 with why (a class given twice, a colour that isn't one, images
    that aren't there)."""
    try:
        images = new.images.ids(conn) if new.images else []
        with conn:
            dataset_id = _create(conn, new, [datasets.ClassChange(**c.model_dump()) for c in new.classes])
            datasets.add_images(conn, dataset_id, images)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    classes = datasets.get(conn, dataset_id)["classes"]
    named = f": {', '.join(c['name'] for c in classes)}" if classes else ""
    return {"id": dataset_id, "classes": classes,
            "did": f"Created dataset {new.name} (id {dataset_id}) with {plural(len(images), 'image')} and "
                    f"{plural(len(classes), 'class')}{named}"}


# What an image in the dataset's answer has: enough to know it and what's in it; with ?annotations=1
# also its objects themselves (and its size, which their coordinates are in).
LISTED = ("media_id", "filename", "split", "class_counts")
WITH_SHAPES = ("width", "height", "annotations", "matches")


@router.get("/api/datasets/{dataset_id}", response_model=DatasetDetail, response_model_exclude_unset=True)
def api_dataset(dataset_id: int, conn: DB, where: Where = "",
                name: Annotated[str | None, Query(description="Only images whose file name contains this.")] = None,
                page: Page = 1,
                images: Annotated[int, Query(ge=0, le=datasets.PAGE_SIZE, description="Images a page; 0 for the dataset alone.")] = datasets.PAGE_SIZE,
                annotations: Annotated[bool, Query(description="Each image's objects with their shapes (boxes, outlines, "
                                                   "keypoints), not only how many of each class.")] = False) -> dict:
    """The dataset (name, type, annotator, classes with their prompts, colours and object counts,
    image and labelled counts) with one page of the images matching ?where=, each with how many
    objects of each class it has (?annotations=1: the objects themselves). ?images=0 for the dataset
    alone. 422 if the filter names a class it doesn't have."""
    dataset = _detail(conn, dataset_id, page, parse_filter(where, name), images)
    kept = LISTED + WITH_SHAPES if annotations else LISTED
    dataset["images"] = [{k: image[k] for k in kept if k in image} for image in dataset["images"]]
    return dataset


@router.get("/api/datasets/{dataset_id}/stats", response_model=Stats, response_model_exclude_unset=True)
def api_stats(dataset_id: int, conn: DB, where: Where = "",
              field: str = Query(description="class: objects per class; w, h, area, aspect: a histogram of the "
                                 "objects (those the filter asks for in brackets, or all); objects: how many images "
                                 "have how many objects.")) -> dict:
    """Measures the images matching ?where=: how ?field= is spread over them."""
    result = datasets.stats(conn, dataset_id, field, Filter.parse(where))
    if result is None:
        raise HTTPException(404, "Dataset not found")
    return result


@router.patch("/api/datasets/{dataset_id}", response_model=Done)
def api_update_dataset(dataset_id: int, changes: DatasetPatch, conn: DB) -> dict:
    """Changes a dataset's name, description, type or annotator: only the fields given (classes:
    PATCH /api/datasets/{id}/classes)."""
    dataset = datasets.get(conn, dataset_id)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    given = changes.model_dump(exclude_unset=True)
    _update(conn, dataset_id, DatasetChanges(**{k: dataset[k] for k in DatasetChanges.model_fields} | given))
    changed = [f"{k} {v or 'none'}" for k, v in given.items() if v != dataset[k]]
    return {"did": f"Changed {dataset['name']}: {', '.join(changed)}" if changed else f"{dataset['name']} already had those"}


@router.get("/api/datasets/{dataset_id}/deletion", response_model=Deletion)
def api_deletion(dataset_id: int, conn: DB) -> dict:
    """What deleting the dataset would remove (images, annotations), and how many of its jobs
    are queued or running (deleting is refused while they are)."""
    _exists(conn, dataset_id)
    return datasets.deletion(conn, dataset_id)


@router.delete("/api/datasets/{dataset_id}", response_model=Done)
def api_delete_dataset(dataset_id: int, conn: DB) -> dict:
    """Deletes a dataset with its images and their annotations; History can
    undo it for 30 days. 409 while one of its jobs is queued or running."""
    dataset = datasets.get(conn, dataset_id)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    gone = datasets.deletion(conn, dataset_id)
    _delete(conn, dataset_id)
    return {"did": f"Deleted dataset {dataset['name']} with {plural(gone['images'], 'image')} and "
                    f"{plural(gone['annotations'], 'object')}"}


@router.get("/api/images/{media_id}", response_model=ImageDetail, response_model_exclude_unset=True)
def api_image(media_id: int, conn: DB, where: Where = "") -> dict:
    """One image: file name, size, its annotations (class, box, outline, points, score), its dataset,
    and its previous and next among the dataset's images matching ?where=."""
    return _image(conn, media_id, Filter.parse(where))


@router.patch("/api/images/{media_id}", response_model=Done)
def api_change_image(media_id: int, change: VideoChange, conn: DB) -> dict:
    """Changes a video: the rate it's worked at (sample_fps). 404 if it's no video."""
    changed = _set_sample_fps(conn, media_id, change.sample_fps)
    return {"did": f"{changed['filename']} is worked at {_per_second(changed['sample_fps'])}"}


@router.get("/api/images/{media_id}/frames", response_model=list[FrameOut])
def api_frames(media_id: int, conn: DB) -> list[dict]:
    """A video's frames that are worked on, in order: those at its sample_fps, and any other an
    annotation is on. 404 if it's no video."""
    frames = datasets.frames(conn, media_id)
    if frames is None:
        raise HTTPException(404, "Video not found")
    return frames


@router.get("/api/images/{media_id}/frames/{frame}", response_class=FileResponse,
            responses={200: {"content": {"image/jpeg": {}}}})
def api_frame(media_id: int, frame: int, conn: DB):
    """A video's frame as a JPEG picture (any frame of the file, by its number from 0). 404 if
    it's no video or has no such frame."""
    try:
        picture = datasets.image_file(conn, media_id, frame)
    except ValueError as e:  # an image, or no such frame
        raise HTTPException(404, str(e)) from None
    if picture is None:
        raise HTTPException(404, "Video not found")
    # A video's frame never changes: the browser keeps it.
    return FileResponse(picture["path"], media_type="image/jpeg", headers={"Cache-Control": "max-age=31536000, immutable"})


class TimelineRow(Answer):
    name: str = Field(description="The class.")
    color: str
    bars: list[tuple[float, float]] = Field(description="The stretches its objects are on: [start, end] seconds.")


@router.get("/api/images/{media_id}/timeline", response_model=list[TimelineRow])
def api_timeline(media_id: int, conn: DB) -> list[dict]:
    """A video's classes over its length, as its page's timeline shows them: per class, where
    (from when to when) an object of it is on the frames worked on. 404 if it's no video."""
    frames = datasets.frames(conn, media_id)
    if frames is None:
        raise HTTPException(404, "Video not found")
    image = _image(conn, media_id, Filter())
    return datasets.timeline(image, frames, image["dataset"])


class ImagesAdd(BaseModel):
    """Images to copy into this dataset (another dataset's), with their annotations."""

    model_config = ConfigDict(extra="forbid")
    images: Images = Field(description=IMAGES)


class ImagesAdded(Done):
    added: int = Field(description="How many it added.")
    already_there: int = Field(description="How many the dataset had already (left as they are).")
    media_ids: list[int] = Field(description="The images' ids in this dataset, in the order sent: a copy has its "
                                             "own id (what it finds is on it), not the one copied.")
    image_count: int = Field(description="How many images the dataset has now.")


@router.post("/api/datasets/{dataset_id}/images", status_code=201, response_model=ImagesAdded)
def api_add_images(dataset_id: int, body: ImagesAdd, conn: DB) -> dict:
    """Copies images into the dataset with their annotations (the files aren't copied: datasets
    share them); one it has already stays as it is. 422 with why (images that aren't there)."""
    try:
        images = body.images.ids(conn)
        with _writing(conn, dataset_id):
            new, here = datasets.add_images(conn, dataset_id, images)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    added, name = len(new), datasets.get(conn, dataset_id)["name"]
    there = len(images) - added  # those it had: left as they are
    return {"added": added, "already_there": there, "media_ids": here, "image_count": datasets.image_count(conn, dataset_id),
            "did": f"Added {plural(added, 'image')} to {name}" + (f" ({there} there already)" if there else "")}


@router.put("/api/images/{media_id}/annotations", response_model=Done)
def api_set_annotations(media_id: int, annotations: list[datasets.Annotation], conn: DB,
                        frame: Annotated[int | None, Query(ge=0, description="Of a video: replace only the annotations on this frame (those sent are put on it).")] = None) -> dict:
    """Replaces the image's annotations with this list (read them with GET /api/images/{media_id},
    change the list, send it back: to remove one, leave it out); of a video, with ?frame=, those
    on one frame. A class name the dataset hasn't yet becomes a class."""
    filename = _set_annotations(conn, media_id, annotations, frame)
    return {"did": f"{filename} has {plural(len(annotations), 'object')}{f' on frame {frame}' if frame is not None else ''} now"}


@contextmanager
def _clicking(conn: sqlite3.Connection, media_id: int, frame: int | None):
    """The image click to segment works on (datasets.image_file; a video's frame `frame`); 404 if
    there's none, 422 for a frame it hasn't, 409 if no click model is downloaded, or while it loads (segment.Loading:
    click_loading answers it)."""
    try:
        image = datasets.image_file(conn, media_id, frame)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if image is None:
        raise HTTPException(404, "Image not found")
    try:
        yield image
    except LookupError as e:
        raise HTTPException(409, f"{e}: choose one (PUT /api/click-tool) and it downloads") from None


class ClickModel(Answer):
    id: str = Field(description="What PUT /api/click-tool's model takes.")
    name: str
    license: str = Field(description="Its licence.")
    downloaded: bool
    downloading: bool
    to_download: int = Field(description="Bytes it would download (0: downloaded).")


class ClickTool(Answer):
    on: bool = Field(description="The editor's click to segment tool is on.")
    model: str = Field(description="The model chosen.")
    in_use: str | None = Field(description="The model it uses: the chosen one, or while that downloads one that's downloaded.")
    loaded: bool = Field(description="The one in use is in memory.")
    models: list[ClickModel] = Field(description="The models it can use.")


class ClickToolChanged(ClickTool, Done):
    pass


@router.get("/api/click-tool", response_model=ClickTool)
def api_click_tool(conn: DB) -> dict:
    """The image editor's click to segment tool: on or off, the model chosen, the one in use (the
    chosen one, or while it downloads another that's downloaded), and each model with its licence
    and whether it's downloaded, downloading, or how many bytes it would download."""
    return segment.tool(conn)


@router.put("/api/click-tool", response_model=ClickToolChanged)
def api_change_click_tool(change: segment.Change, conn: DB) -> dict:
    """Turns the click tool on or off and/or chooses its model. A model that isn't downloaded starts
    downloading (a job); until it's done, the first downloaded one answers. Returns the tool as GET
    does, and what changed (`did`)."""
    tool = segment.change(conn, change)
    return tool | {"did": f"The click tool is {'on' if tool['on'] else 'off'}, with {tool['model']}"
                           + ("" if tool["in_use"] == tool["model"] else f" (downloading; meanwhile {tool['in_use'] or 'none is ready'})")}


@router.post("/api/images/{media_id}/prepare", response_model=Done)
def api_prepare_image(media_id: int, conn: DB, frame: Annotated[int | None, Query(ge=0, description="Of a video: the frame (its number in the file); the first if not given.")] = None) -> dict:
    """Gets the image ready for click to segment: encodes it now (the slow half, a fraction of a
    second), so each segment call on it afterwards takes milliseconds. Optional: the first segment
    call prepares it too. 409 while the click model loads, with its job (`loading`: id, status, and
    `ahead`, the job it waits behind): it's loaded by that job, never by this call."""
    with _clicking(conn, media_id, frame) as image:
        segment.prepare(conn, image["path"])
    return {"did": "Ready for click to segment"}


@router.post("/api/images/{media_id}/segment", response_model=datasets.Annotation | None, tags=[READS])
def api_segment(media_id: int, prompt: segment.Prompt, conn: DB, frame: Annotated[int | None, Query(ge=0, description="Of a video: the frame (its number in the file); the first if not given.")] = None):
    """The object at some points and/or in a box, found by the click model in use, as an
    annotation of the class given, ready to add to the image's annotations: its box, and unless
    it's a detection dataset its polygon too. Points are in the image's pixels; label 1 includes a point,
    0 leaves it out (e.g. one click on a car, then 0 on its wheel to leave the wheel out). null if
    nothing was found. Nothing is saved. Only the latest call runs, for a pointer that keeps moving:
    a call a newer one overtook while it waited is skipped and answers 204, with no content."""
    with _clicking(conn, media_id, frame) as image:
        try:
            return segment.segment(conn, image["path"], prompt, image["task"])
        except segment.Superseded:
            return Response(status_code=204)


@router.patch("/api/datasets/{dataset_id}/classes/prompts", response_model=ClassesOut)
def api_set_prompts(dataset_id: int, prompts: Annotated[dict[str, Prompt], Body(
        description="Prompts by class name, e.g. {\"pothole\": \"hole in the road surface\"}; empty: the class's name.")],
                    conn: DB) -> dict:
    """Changes some classes' prompts: what annotators look for (a name the dataset hasn't yet becomes
    a class). Returns the classes."""
    try:
        with _writing(conn, dataset_id):
            datasets.set_prompts(conn, dataset_id, prompts)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    classes = datasets.get(conn, dataset_id)["classes"]
    return {"classes": classes, "did": "Changed the prompts of " + ", ".join(prompts)}


@router.get("/api/datasets/{dataset_id}/classes", response_model=list[ClassOut])
def api_classes(dataset_id: int, conn: DB) -> list[dict]:
    """The dataset's classes, in order: as PUT …/classes takes them back."""
    if (dataset := datasets.get(conn, dataset_id)) is None:
        raise HTTPException(404, "Dataset not found")
    return dataset["classes"]


@router.put("/api/datasets/{dataset_id}/classes", response_model=ClassesOut)
def api_set_classes(dataset_id: int, classes: list[datasets.ClassChange], conn: DB) -> dict:
    """Sets the dataset's whole class list, in order: classes it has are kept (by name, recoloured,
    hidden or shown), others added, those left out removed (only those no image has: 422 otherwise).
    Images never change. Returns the classes. To change a few, PATCH …/classes instead."""
    try:
        with _writing(conn, dataset_id):
            now = datasets.set_classes(conn, dataset_id, classes)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"classes": now, "did": f"Set {plural(len(now), 'class')}" + (f": {', '.join(c['name'] for c in now)}" if now else "")}


class ClassEdits(BaseModel):
    """Classes to add, change and remove; the others stay (datasets.edit_classes). Images never change."""

    model_config = ConfigDict(extra="forbid")
    add: list[datasets.NewClass] = Field([], description="New classes, added after the others.")
    change: list[datasets.ClassEdit] = Field([], description="Classes to give another prompt or colour, or to hide or "
                                             "show, e.g. [{\"name\": \"car\", \"hidden\": true}].")
    remove: list[datasets.ClassName] = Field([], description="Classes to remove, by name: only those no image has "
                                             "(POST …/classes/clear deletes a class's annotations).")


@router.patch("/api/datasets/{dataset_id}/classes", response_model=ClassesOut)
def api_edit_classes(dataset_id: int, edits: ClassEdits, conn: DB) -> dict:
    """Adds, changes (colour, prompt, hidden) and removes some of the dataset's classes; the others
    stay, and images never change. Returns the classes; 422 with why (an unknown class, a name given
    twice, a class images have can't be removed)."""
    try:
        with _writing(conn, dataset_id):
            now = datasets.edit_classes(conn, dataset_id, edits.add, edits.change, edits.remove)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    words = [f"added {c.name}" for c in edits.add]
    words += [f"changed {e.name}" for e in edits.change]
    words += [f"removed {name}" for name in edits.remove]
    return {"classes": now, "did": ("Classes: " + "; ".join(words)) if words else "The classes were already so"}


class ClassRename(BaseModel):
    """A class's new name, on the images too."""

    model_config = ConfigDict(extra="forbid")
    name: datasets.ClassName = Field(description="The class.")
    new_name: datasets.ClassName = Field(description="Its new name; another class's name merges them.")
    dry_run: bool = Field(True, description="Only say what would change; false to change it.")


class ClassClear(BaseModel):
    """A class whose annotations go."""

    model_config = ConfigDict(extra="forbid")
    name: datasets.ClassName = Field(description="The class.")
    dry_run: bool = Field(True, description="Only say what would change; false to change it.")


class Relabelled(Done):
    images: int = Field(description="How many images it changes.")
    annotations: int = Field(description="How many annotations it renames or deletes.")
    dry_run: bool = Field(description="Nothing was changed: this is what would be.")


def _said(done: dict, dry_run: bool, would: str, did: str) -> dict:
    """A rename or clear's answer: what it changed, or (a preview) would."""
    return done | {"dry_run": dry_run, "did": f"Would {would}{PREVIEW}" if dry_run else did}


@router.post("/api/datasets/{dataset_id}/classes/rename", response_model=Relabelled)
def api_rename_class(dataset_id: int, rename: ClassRename, conn: DB) -> dict:
    """Renames a class, its annotations on the dataset's images too (into another class's name:
    merged into it). Unless dry_run is false, nothing changes: the answer says what would.
    History undoes it."""
    done = _relabelled(conn, dataset_id, lambda: datasets.rename_class(conn, dataset_id, rename.name, rename.new_name),
                       rename.dry_run)
    what = f"{rename.name} to {rename.new_name} on {plural(done['images'], 'image')} ({plural(done['annotations'], 'annotation')})"
    return _said(done, rename.dry_run, f"rename {what}", f"Renamed {what}")


@router.post("/api/datasets/{dataset_id}/classes/clear", response_model=Relabelled)
def api_clear_class(dataset_id: int, clear: ClassClear, conn: DB) -> dict:
    """Deletes a class's annotations from the dataset's images; the class stays, on none, and can
    then be removed. Unless dry_run is false, nothing changes: the answer says what would. History
    undoes it."""
    done = _relabelled(conn, dataset_id, lambda: datasets.clear_class(conn, dataset_id, clear.name), clear.dry_run)
    what = f"the {plural(done['annotations'], clear.name + ' annotation')} on {plural(done['images'], 'image')}"
    return _said(done, clear.dry_run, f"delete {what}", f"Deleted {what}")


@router.get("/api/datasets/{dataset_id}/annotate", response_model=AnnotateOverview)
def api_auto_annotate_overview(dataset_id: int, conn: DB, where: Where = "") -> dict:
    """Before auto-annotating the images matching ?where=: how many match, per class how many
    still need it, and the annotator's models still to download."""
    found = annotators.overview(conn, dataset_id, Filter.parse(where))
    if found is None:
        raise HTTPException(404, "Dataset not found")
    return found


class UploadOut(Done):
    added: int = Field(description="How many new files were stored.")
    already_there: int = Field(description="How many were already in this dataset (skipped).")
    skipped: int = Field(description="How many were unsupported or unreadable.")
    media_ids: list[int] = Field(description="The stored media ids.")


@router.post("/api/datasets/{dataset_id}/upload", status_code=201, response_model=UploadOut)
def api_upload_media(dataset_id: int, conn: DB,
                     files: Annotated[list[UploadFile], File(description="Image or video files to upload.")],
                     file_names: Annotated[list[str], Form()] = []) -> dict:
    """Uploads images or videos over HTTP (multipart/form-data) directly into a dataset or batch,
    deduplicated by SHA-256."""
    _exists(conn, dataset_id)
    real_files = [f for f in files if f.filename]
    if not real_files:
        raise HTTPException(422, "Upload at least one image or video file")
    res = imports.store_uploads(conn, dataset_id, real_files, file_names or None)
    name = datasets.get(conn, dataset_id)["name"]
    parts = [f"Uploaded {plural(res['added'], 'file')} to {name}"]
    if res["already_there"]:
        parts.append(f"{res['already_there']} already there")
    if res["skipped"]:
        parts.append(f"{res['skipped']} skipped")
    return res | {"did": "; ".join(parts)}


class SendToDataset(BaseModel):
    """Copy a Studio batch's images into a new or existing curated dataset (zero file copy)."""

    model_config = ConfigDict(extra="forbid")
    target_id: int | None = Field(None, description="Existing dataset id to copy into; omit to create a new dataset.")
    name: datasets.Name | None = Field(None, description="Name for a new dataset (defaults to the batch's name).")
    media_ids: list[int] | None = Field(None, description="Only these media ids from the batch; omit for all.")


class SentToDataset(Done):
    dataset_id: int = Field(description="The target dataset's id.")
    dataset_name: str
    added: int
    already_there: int


@router.post("/api/datasets/{dataset_id}/to-dataset", status_code=201, response_model=SentToDataset)
def api_send_to_dataset(dataset_id: int, conn: DB, body: SendToDataset = Body(default_factory=SendToDataset)) -> dict:
    """Copies images from a Studio batch (or dataset) into a curated dataset without duplicating files."""
    try:
        with conn:
            res = datasets.send_to_dataset(conn, dataset_id, target_id=body.target_id, name=body.name, media_ids=body.media_ids)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    extra = f" ({res['already_there']} already there)" if res["already_there"] else ""
    return res | {"did": f"Sent {plural(res['added'], 'image')} to dataset {res['dataset_name']} (id {res['dataset_id']}){extra}"}


@router.post("/api/datasets/{dataset_id}/export", status_code=202, response_model=Started, response_model_exclude_unset=True)
def api_export_dataset(dataset_id: int, request: DatasetExport, conn: DB) -> dict:
    """Starts exporting the dataset's images (those matching `where`) into a new or empty folder;
    returns {job_id}: follow it at /api/jobs/{job_id}. Its result: images, objects and the file
    written (COCO/YOLO: the folder, and videos_skipped). 422 if the folder has something in it, the filter can't be read or nothing matches."""
    return {"job_id": _start_export(conn, dataset_id, request),
            "did": f"Started exporting to {request.path} as {request.format.upper()}"}


@router.post("/api/datasets/{dataset_id}/import", status_code=202, response_model=Started, response_model_exclude_unset=True)
def api_import_images(dataset_id: int, request: ImageImport, conn: DB) -> dict:
    """Starts importing images into the dataset from files and folders on this computer, with the
    labels of a COCO, YOLO or Pascal VOC dataset; returns {job_id}: follow it at /api/jobs/{job_id}.
    Its result: added, already_there (kept with their annotations), skipped; from a labelled
    dataset also objects, parts_dropped (an annotation keeps an object's largest outline) and
    crowd_skipped (COCO crowd regions). A broken labels file fails the job, naming the file and line."""
    return {"job_id": _start_import(conn, dataset_id, request),
            "did": f"Started importing images from {plural(len(request.paths), 'path')} (the job says what it finds)"}
