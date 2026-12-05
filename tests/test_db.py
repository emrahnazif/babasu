import pytest

from app import db, history, datasets


def test_writes_are_recorded_again_after_migrating_again(conn):
    """migrate() drops the history triggers and makes them again, also with nothing to migrate."""
    with conn:
        dataset_id = datasets.create(conn, "Cars")
    db.migrate()
    with db.action("request", "rename"), conn:
        datasets.update(conn, dataset_id, "Trucks", "", None, None)
    history.undo(conn, history.latest(conn))
    assert datasets.get(conn, dataset_id)["name"] == "Cars"


def test_a_database_from_a_newer_version_is_refused(conn):
    with conn:
        conn.execute("PRAGMA user_version = 999")
    with pytest.raises(RuntimeError):
        db.migrate()
