import csv

import pytest

from app import exports


def _rows(file):
    with open(file, newline="") as f:
        return list(csv.DictReader(f))


def test_csv_lists_every_object_and_every_image_without_one(api, street, finished, workers, tmp_path):
    started = api.post(f"/api/datasets/{street}/export", json={"path": str(tmp_path / "out"), "format": "csv"})
    assert started.status_code == 202
    job = finished(started.json()["job_id"])
    assert job["result"]["images"] == 3 and job["result"]["objects"] == 3
    rows = _rows(job["result"]["file"])
    assert [(r["filename"], r["class"]) for r in rows] == [("big.png", "car"), ("big.png", "person"),
                                                          ("empty.png", ""), ("small.png", "car")]
    assert (rows[0]["x"], rows[0]["y"], rows[0]["w"], rows[0]["h"]) == ("5", "5", "40", "40")


def test_csv_exports_only_what_the_filter_picks(api, street, finished, workers, tmp_path):
    job = finished(api.post(f"/api/datasets/{street}/export", json={"path": str(tmp_path / "out"), "where": "person", "format": "csv"}).json()["job_id"])
    assert {r["filename"] for r in _rows(job["result"]["file"])} == {"big.png"}


@pytest.mark.parametrize("body, says", [
    ({"where": "unlabelled -person car"}, "No images match"),
    ({"where": "cra"}, "no class"),
])
def test_an_export_that_cant_start_says_why(api, street, tmp_path, body, says):
    answer = api.post(f"/api/datasets/{street}/export", json={"path": str(tmp_path / "out")} | body)
    assert answer.status_code == 422 and says in answer.json()["detail"]


def test_a_folder_with_something_in_it_is_refused(api, street, tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    answer = api.post(f"/api/datasets/{street}/export", json={"path": str(tmp_path)})
    assert answer.status_code == 422 and "isn't an empty folder" in answer.json()["detail"]
    assert exports.CSV_NAME not in [p.name for p in tmp_path.iterdir()]


def test_the_dataset_page_offers_export(api, street):
    html = api.get(f"/datasets/{street}").text
    assert 'popovertarget="export"' in html and 'action="/datasets/%d/export"' % street in html
