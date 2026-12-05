import pytest

from app import db, history, imports, jobs, datasets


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
