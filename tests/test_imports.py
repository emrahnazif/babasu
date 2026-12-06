import json

import pytest

from app import config, db, history, imports, jobs, datasets


@pytest.fixture
def folder(tmp_path, image):
    """A folder of images as a camera or a NAS leaves it: subfolders, hidden files, other files."""
    files = {"a.png": image(1), "sub/b.PNG": image(2), ".hidden.png": image(3), "._a.png": b"mac metadata",
             ".cache/c.png": image(4), "notes.txt": b"not an image"}
    for name, data in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    return tmp_path


def test_a_folder_gives_its_images_named_inside_it_without_hidden_files(folder):
    found, others, missing = imports.find_media([str(folder), str(folder / "nowhere")])
    assert [name for _, name in found] == ["a.png", "sub/b.PNG"]
    assert missing == [str(folder / "nowhere")]


def test_importing_again_adds_only_what_is_new(conn, workers, finished, folder):
    paths = [str(folder), str(folder / "notes.txt")]
    dataset_id, job_id = imports.into_new_dataset(conn, paths)
    assert finished(job_id)["result"] == {"added": 2, "already_there": 0, "skipped": 1}

    finished(jobs.start(conn, imports.KIND, {"paths": paths, "dataset_id": dataset_id}, dataset_id))
    assert datasets.image_count(conn, dataset_id) == 2


def test_undo_takes_back_everything_an_import_added(conn, workers, finished, folder):
    """A job is one action in the history, however many transactions it commits."""
    with db.action("request", "make"):
        dataset_id, job_id = imports.into_new_dataset(conn, [str(folder)])
    finished(job_id)

    history.undo(conn, history.latest(conn))
    assert datasets.image_count(conn, dataset_id) == 0


def test_local_import_hardlinks_on_same_filesystem(conn, tmp_path, image):
    """Importing a local file on the same filesystem hardlinks it instead of duplicating bytes."""
    import os
    from app import media

    src = tmp_path / "photo.png"
    src.write_bytes(image(42))
    with conn:
        dataset_id = datasets.create(conn, "Local")
        media_id, is_new = media.store_file(conn, dataset_id, src, "photo.png")
    assert is_new
    sha, ext = conn.execute("SELECT sha256, ext FROM media WHERE id = ?", (media_id,)).fetchone()
    stored = media.path(sha, ext)
    assert os.stat(src).st_ino == os.stat(stored).st_ino


@pytest.fixture
def labelled(tmp_path, image):
    """labelled(format): a folder holding a small dataset as pixelflow writes it: a train image with
    a car in two parts and a person, a val image with a car box."""
    import pixelflow as pf

    def make(format: str):
        source = tmp_path / "source"
        source.mkdir(exist_ok=True)
        (source / "a.png").write_bytes(image(1, size=(100, 80)))
        (source / "b.png").write_bytes(image(2, size=(100, 80)))
        two_parts = [[[10, 10], [40, 10], [40, 40], [10, 40]], [[60, 60], [70, 60], [70, 70]]]
        car = pf.Detection(bbox=[10, 10, 70, 70], segments=two_parts, class_id=0, class_name="car")
        person = pf.Detection(bbox=[50, 5, 60, 30], class_id=1, class_name="person")
        box = pf.Detection(bbox=[20, 20, 50, 50], class_id=0, class_name="car")
        written = pf.datasets.Dataset([pf.datasets.Item(source / "a.png", 100, 80, "train", pf.Detections([car, person])),
                                       pf.datasets.Item(source / "b.png", 100, 80, "val", pf.Detections([box]))],
                                      ["car", "person"])
        out = tmp_path / format
        pf.datasets.write(written, out, format=format)
        return out
    return make


def _imported(conn, finished, paths):
    dataset_id, job_id = imports.into_new_dataset(conn, [str(p) for p in paths])
    return dataset_id, finished(job_id)


@pytest.mark.parametrize("format", ["coco", "yolo"])
def test_a_labelled_dataset_comes_in_with_its_labels_splits_and_classes(conn, workers, finished, labelled, format):
    dataset_id, job = _imported(conn, finished, [labelled(format)])
    assert job["result"]["added"] == 2 and job["result"]["objects"] == 3
    # COCO keeps both parts of the car and babasu keeps the larger; YOLO joins them into one outline.
    assert job["result"]["parts_dropped"] == (1 if format == "coco" else 0)
    assert [c["name"] for c in datasets.classes(conn, dataset_id)] == ["car", "person"]
    rows = conn.execute("SELECT split, annotations FROM media WHERE dataset_id = ? ORDER BY split", (dataset_id,)).fetchall()
    assert [r["split"] for r in rows] == ["train", "val"]
    train = json.loads(rows[0]["annotations"])
    assert sorted(a["class"] for a in train) == ["car", "person"]
    assert all(len(a["segments"]) >= 3 for a in train if "segments" in a)


def test_a_zip_is_unpacked_and_read_like_its_folder(conn, workers, finished, labelled, tmp_path):
    import shutil
    archive = shutil.make_archive(str(tmp_path / "export"), "zip", labelled("coco"))
    _, job = _imported(conn, finished, [archive])
    assert job["result"]["added"] == 2 and job["result"]["objects"] == 3
    assert not list(config.DATA_DIR.glob(".import-*"))  # the unpacked copy is gone


def test_a_pascal_voc_file_given_brings_its_image_and_boxes(conn, workers, finished, tmp_path, image):
    (tmp_path / "a.png").write_bytes(image(1, size=(100, 80)))
    (tmp_path / "a.xml").write_text(
        "<annotation><filename>a.png</filename><size><width>100</width><height>80</height><depth>3</depth></size>"
        "<object><name>dog</name><difficult>1</difficult><bndbox><xmin>10</xmin><ymin>10</ymin><xmax>50</xmax><ymax>40</ymax></bndbox></object>"
        "</annotation>")
    dataset_id, job = _imported(conn, finished, [tmp_path / "a.xml"])
    assert job["result"]["added"] == 1 and job["result"]["objects"] == 1  # a difficult object comes in as any other
    assert [c["name"] for c in datasets.classes(conn, dataset_id)] == ["dog"]


def test_importing_labels_again_keeps_the_annotations_images_have(conn, workers, finished, labelled):
    folder = labelled("coco")
    dataset_id, _ = _imported(conn, finished, [folder])
    media_id = conn.execute("SELECT id FROM media WHERE dataset_id = ? AND split = 'val'", (dataset_id,)).fetchone()[0]
    with conn:
        datasets.set_annotations(conn, media_id, [])
    job = finished(jobs.start(conn, imports.KIND, {"paths": [str(folder)], "dataset_id": dataset_id}, dataset_id))
    assert job["result"]["already_there"] == 2 and job["result"]["objects"] == 0
    assert conn.execute("SELECT annotations FROM media WHERE id = ?", (media_id,)).fetchone()[0] == "[]"


def test_a_broken_labels_file_fails_the_import_naming_the_file(conn, workers, finished, labelled):
    folder = labelled("coco")
    found = next(folder.rglob("*.json"))
    coco = json.loads(found.read_text())
    coco["annotations"][0]["bbox"][2] = 0  # a box with no width
    found.write_text(json.dumps(coco))
    _, job = _imported(conn, finished, [folder])
    assert job["status"] == "failed" and found.name in job["error"]


def test_a_plain_image_folder_with_split_subfolders_imports_images_only(conn, workers, finished, tmp_path, image):
    for n, name in enumerate(["train/a.png", "val/b.png"]):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(image(n))
    dataset_id, job = _imported(conn, finished, [tmp_path])
    assert job["result"] == {"added": 2, "already_there": 0, "skipped": 0}
    assert datasets.classes(conn, dataset_id) == []


def test_a_folder_with_an_unrelated_json_imports_its_images(conn, workers, finished, tmp_path, image):
    (tmp_path / "a.png").write_bytes(image(1))
    (tmp_path / "package.json").write_text('{"name": "photos", "version": "1.0.0"}')
    _, job = _imported(conn, finished, [tmp_path])
    assert job["status"] == "succeeded" and job["result"]["added"] == 1 and "objects" not in job["result"]


def _annotations(conn, dataset_id):
    rows = conn.execute("SELECT name, split, annotations FROM media WHERE dataset_id = ?", (dataset_id,))
    return {(r["name"].rsplit("/", 1)[-1], r["split"]): sorted(json.dumps(a, sort_keys=True) for a in json.loads(r["annotations"]))
            for r in rows}


@pytest.mark.parametrize("format", ["coco", "yolo"])
def test_an_export_imports_back_as_the_same_dataset(conn, workers, finished, labelled, tmp_path, format):
    from app import exports
    first, _ = _imported(conn, finished, [labelled("coco")])
    job = finished(exports.start(conn, first, str(tmp_path / "exported"), format, ""))
    assert job["result"]["images"] == 2 and job["result"]["objects"] == 3
    again, _ = _imported(conn, finished, [tmp_path / "exported"])
    if format == "coco":
        assert _annotations(conn, again) == _annotations(conn, first)
    else:  # a YOLO outline has no box of its own: the box comes back as the outline's extent
        def classes(d):
            return {k: sorted(json.loads(a)["class"] for a in v) for k, v in _annotations(conn, d).items()}
        assert classes(again) == classes(first)
    ext = conn.execute("SELECT ext FROM media WHERE dataset_id = ? LIMIT 1", (first,)).fetchone()[0]
    exported = next(p for p in (tmp_path / "exported").rglob(f"*.{ext}"))
    assert exported.stat().st_ino in {p.stat().st_ino for p in config.MEDIA_DIR.rglob(f"*.{ext}")}  # hardlinked, not copied
    assert exported.name in {"a.png", "b.png"}  # under its own name
