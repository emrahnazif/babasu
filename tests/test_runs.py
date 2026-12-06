"""What a run keeps of what its workflow made."""

from types import SimpleNamespace

import numpy as np
import pixelflow as pf

from app import db, media, datasets, runs


def test_many_images_reaching_a_save_node_are_each_kept(conn, image):
    """A node before it made one image per object (crop_around_detections): each crop is a new image."""
    with db.action("request", "make"), conn:
        dataset_id = datasets.create(conn, "Crops")
        media_id, _ = media.store(conn, dataset_id, image(0), "street.png")
    row = conn.execute("SELECT id, dataset_id, name FROM media WHERE id = ?", (media_id,)).fetchone()
    save = SimpleNamespace(id="save", spec=SimpleNamespace(name="save_image_to_babasu"), parameters={"label": "crop"})
    crops = [np.full((8, 8, 3), n * 40, np.uint8) for n in range(3)]
    with db.action("request", "run"), conn:
        runs._Keeper(conn, [save], [], 0).found(row, {"save": crops})
    names = [r[0] for r in conn.execute("SELECT name FROM media WHERE dataset_id = ? ORDER BY name", (dataset_id,))]
    assert names == ["street-crop-1.png", "street-crop-2.png", "street-crop-3.png", "street.png"]


def test_a_mask_in_several_parts_keeps_its_largest_outline():
    mask = np.zeros((100, 100), dtype=bool)
    mask[10:60, 10:60] = True  # the large part
    mask[80:90, 80:90] = True  # a small one
    found, left_out = datasets.from_detections(pf.Detections([pf.Detection(bbox=[10, 10, 90, 90], masks=[mask], class_id=0)]), ["car"])
    assert len(found) == 1 and left_out == {"parts_dropped": 1, "crowd_skipped": 0}
    xs = [x for x, _ in found[0].segments]
    assert min(xs) >= 9 and max(xs) <= 61  # the large part's outline only


def test_of_several_outlines_the_largest_is_kept_whatever_their_order():
    small, large = [[60, 60], [70, 60], [70, 70]], [[10, 10], [40, 10], [40, 40], [10, 40]]
    found, left_out = datasets.from_detections(pf.Detections([pf.Detection(bbox=[10, 10, 70, 70], segments=[small, large], class_id=0)]), ["car"])
    assert [list(p) for p in found[0].segments] == large and left_out["parts_dropped"] == 1


def test_an_object_with_only_keypoints_has_their_bounds_as_its_box():
    assert datasets.corners({"class": "face", "keypoints": [{"name": "l", "point": [2, 3]}, {"name": "r", "point": [8, 5]}]}) == (2, 3, 8, 5)
