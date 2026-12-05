"""Tests for Step 1 (CLI, LAN auth, HTTP uploads) and Step 2 (3-section full-width UI, dataset/batch split)."""

import io

from app import cli, config, db, media, datasets


def test_cli_loopback_detection_and_subcommands():
    assert cli._is_loopback("127.0.0.1")
    assert cli._is_loopback("localhost")
    assert cli._is_loopback("::1")
    assert not cli._is_loopback("0.0.0.0")
    assert not cli._is_loopback("192.168.1.42")

    parser = cli.build_parser()
    args = parser.parse_args(["serve", "--host", "0.0.0.0", "--port", "9000", "--data-dir", "/tmp/babasu"])
    assert args.command == "serve"
    assert args.host == "0.0.0.0" and args.port == 9000 and args.data_dir == "/tmp/babasu"


def test_lan_auth_middleware_protects_api_and_sets_cookie(api, monkeypatch):
    monkeypatch.setattr(config, "AUTH_TOKEN", "secret-lan-token")

    # Without token: 401 on API and pages, but static assets remain accessible.
    assert api.get("/api/datasets").status_code == 401
    assert api.get("/").status_code == 401
    assert api.get("/static/css/main.css").status_code == 200

    # Bearer header works for API/MCP callers.
    ok = api.get("/api/datasets", headers={"Authorization": "Bearer secret-lan-token"})
    assert ok.status_code == 200

    # Wrong bearer token is rejected.
    bad = api.get("/api/datasets", headers={"Authorization": "Bearer wrong"})
    assert bad.status_code == 401

    # Browser ?token= sets cookie and redirects without token in URL.
    login = api.get("/datasets?token=secret-lan-token", follow_redirects=False)
    assert login.status_code == 303
    assert login.headers["location"] == "/datasets"
    assert "babasu_token=secret-lan-token" in login.headers["set-cookie"]
    assert api.get("/datasets").status_code == 200


def test_http_multipart_upload_and_deduplication(api, conn, image):
    ds_id = api.post("/api/datasets", json={"name": "Wings"}).json()["id"]
    png_a = image(1)
    png_b = image(2)

    res = api.post(
        f"/api/datasets/{ds_id}/upload",
        files=[
            ("files", ("a.png", io.BytesIO(png_a), "image/png")),
            ("files", ("b.png", io.BytesIO(png_b), "image/png")),
            ("files", ("notes.txt", io.BytesIO(b"not an image"), "text/plain")),
        ],
    )
    assert res.status_code == 201
    body = res.json()
    assert body["added"] == 2 and body["already_there"] == 0 and body["skipped"] == 1
    assert len(body["media_ids"]) == 2

    # Uploading a duplicate skips creating a second row.
    again = api.post(
        f"/api/datasets/{ds_id}/upload",
        files=[("files", ("a_copy.png", io.BytesIO(png_a), "image/png"))],
    )
    assert again.status_code == 201
    assert again.json()["added"] == 0 and again.json()["already_there"] == 1


def test_from_files_supports_browser_uploads_for_dataset_and_batch(api, conn, image):
    png = image(7)

    # Drop as Studio batch
    r_batch = api.post(
        "/datasets/from-files",
        data={"kind": "batch", "file_names": ["monday/wing_01.png"]},
        files=[("files", ("wing_01.png", io.BytesIO(png), "image/png"))],
        follow_redirects=False,
    )
    assert r_batch.status_code == 303
    batch_id = int(r_batch.headers["location"].rsplit("/", 1)[-1])

    batch = datasets.get(conn, batch_id)
    assert batch["kind"] == "batch"
    assert datasets.image_count(conn, batch_id) == 1

    # Batches do not clutter the Datasets list, but appear under ?kind=batch and on /studio.
    assert [p["id"] for p in api.get("/api/datasets").json()] == []
    assert [p["id"] for p in api.get("/api/datasets?kind=batch").json()] == [batch_id]
    assert batch["name"] in api.get("/studio").text

    # 1-click Send to Dataset creates a curated dataset sharing the exact same SHA-256 file.
    sent = api.post(f"/api/datasets/{batch_id}/to-dataset", json={"name": "Curated Wings"})
    assert sent.status_code == 201
    ds_id = sent.json()["dataset_id"]
    assert sent.json()["added"] == 1
    assert [p["id"] for p in api.get("/api/datasets").json()] == [ds_id]

    batch_sha = conn.execute("SELECT sha256 FROM media WHERE dataset_id = ?", (batch_id,)).fetchone()[0]
    ds_sha = conn.execute("SELECT sha256 FROM media WHERE dataset_id = ?", (ds_id,)).fetchone()[0]
    assert batch_sha == ds_sha
    assert media.path(ds_sha, "png").exists()


def test_full_width_three_section_navigation_and_no_chat_sidebar(api, street):
    for path in ("/", "/studio", "/datasets", f"/datasets/{street}", "/models", "/history"):
        html = api.get(path).text
        assert 'href="/studio"' in html
        assert 'href="/datasets"' in html
        assert 'href="/models"' in html
        assert 'class="app__sidebar"' not in html
        assert "chat-history" not in html

    # /datasets is served natively (no /projects redirect shim).
    assert api.get("/datasets", follow_redirects=False).status_code == 200
    assert api.get("/projects", follow_redirects=False).status_code == 404

    # Settings keeps its own sidebar menu.
    settings_html = api.get("/settings/general").text
    assert 'class="app app--sidebar"' in settings_html
    assert 'class="app__sidebar"' in settings_html
