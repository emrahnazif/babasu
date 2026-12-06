"""Tests for Phase 2: MCP server (POST /mcp), SSE events + open-view tracking, CLI, and SKILL.md."""

import base64
import json

from app import cli, config, events, history


def _rpc(api, method: str, params: dict | None = None, req_id: int = 1, headers: dict | None = None):
    return api.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        headers=headers or {},
    )


def test_mcp_initialize_list_and_open_view(api, street):
    init = _rpc(api, "initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "Claude Code"}})
    assert init.status_code == 200
    body = init.json()["result"]
    assert body["serverInfo"]["name"] == "babasu"
    assert events.agent_status()["client"] == "Claude Code"

    listed = _rpc(api, "tools/list").json()["result"]["tools"]
    names = {t["name"] for t in listed}
    assert {"get_open_view", "list_datasets", "get_dataset", "query_media", "inspect_media",
            "create_dataset", "edit_dataset", "set_annotations", "list_workflows",
            "save_workflow", "run_workflow", "manage_job", "manage_history", "list_models"} <= names

    # Browser reports open view; MCP reads it cleanly.
    res = api.post("/api/view", json={"path": f"/datasets/{street}?where=car", "title": "Street · babasu", "where": "car"})
    assert res.status_code == 204
    view_call = _rpc(api, "tools/call", {"name": "get_open_view", "arguments": {}}).json()["result"]
    assert not view_call["isError"]
    payload = json.loads(view_call["content"][0]["text"])
    assert payload["open_view"]["dataset_id"] == street
    assert payload["open_view"]["where"] == "car"
    assert payload["datasets"] == 1


def test_mcp_inspect_media_returns_jpeg_image_content(api, conn, street):
    media_id = conn.execute("SELECT id FROM media WHERE dataset_id = ? AND name = 'big.png'", (street,)).fetchone()[0]
    res = _rpc(api, "tools/call", {
        "name": "inspect_media",
        "arguments": {"media_id": media_id, "object": 0, "include_image": True},
    }).json()["result"]
    assert not res["isError"]
    assert len(res["content"]) == 2
    meta = json.loads(res["content"][0]["text"])
    assert meta["filename"] == "big.png"
    img_part = res["content"][1]
    assert img_part["type"] == "image" and img_part["mimeType"] == "image/jpeg"
    raw = base64.b64decode(img_part["data"])
    assert raw[:2] == b"\xff\xd8"  # valid JPEG header


def test_mcp_mutations_preview_dry_run_and_undo_in_history(api, conn, street):
    # Dry run previews without changing DB.
    preview = _rpc(api, "tools/call", {
        "name": "edit_dataset",
        "arguments": {
            "dataset_id": street,
            "action": "bulk_change",
            "payload": {"action": "delete_objects", "where": "(person)"},
            "dry_run": True,
        },
    }).json()["result"]
    assert not preview["isError"]
    assert json.loads(preview["content"][0]["text"])["dry_run"] is True
    assert api.get("/api/images", params={"dataset_id": street, "where": "person"}).json()["count"] == 1

    # Applying records an undoable 'mcp' action in History.
    applied = _rpc(api, "tools/call", {
        "name": "edit_dataset",
        "arguments": {
            "dataset_id": street,
            "action": "bulk_change",
            "payload": {"action": "delete_objects", "where": "(person)"},
            "dry_run": False,
        },
    }).json()["result"]
    assert not applied["isError"]
    assert api.get("/api/images", params={"dataset_id": street, "where": "person"}).json()["count"] == 0

    latest = history.actions(conn, limit=1)[0]
    assert latest["source"] == "mcp"
    assert "edit_dataset" in latest["label"]

    # Undo via MCP restores the deleted annotation cleanly.
    undone = _rpc(api, "tools/call", {
        "name": "manage_history",
        "arguments": {"action": "undo"},
    }).json()["result"]
    assert not undone["isError"]
    assert api.get("/api/images", params={"dataset_id": street, "where": "person"}).json()["count"] == 1


def test_cli_writes_publish_changed_event_with_dataset_ids(api, monkeypatch, street):
    published = []
    monkeypatch.setattr(events, "publish", published.append)

    res = api.patch(
        f"/api/datasets/{street}",
        json={"name": "Street Renamed"},
        headers={"X-Babasu-Client": "cli"},
    )
    assert res.status_code == 200
    changed = [e for e in published if e.get("type") == "changed"]
    assert len(changed) == 1
    assert changed[0]["dataset_ids"] == [street]
    assert changed[0]["action_id"]


def test_mcp_respects_lan_bearer_auth(api, monkeypatch, street):
    monkeypatch.setattr(config, "AUTH_TOKEN", "lan-secret")
    assert _rpc(api, "tools/list").status_code == 401
    ok = _rpc(api, "tools/call", {"name": "list_datasets", "arguments": {}},
              headers={"Authorization": "Bearer lan-secret"})
    assert ok.status_code == 200
    assert not ok.json()["result"]["isError"]


def test_cli_skill_show_and_install(tmp_path, capsys):
    cli.main(["skill", "show"])
    shown = capsys.readouterr().out
    assert "name: babasu" in shown and "babasu datasets list" in shown

    dest = tmp_path / "custom" / "SKILL.md"
    cli.main(["skill", "install", str(dest)])
    installed = json.loads(capsys.readouterr().out)
    assert dest.is_file() and installed["installed"] == str(dest)


def test_top_bar_has_connect_agent_drawer(api):
    html = api.get("/").text
    assert 'popovertarget="agent-drawer"' in html
    assert "claude mcp add --transport http babasu" in html
    assert "babasu skill install" in html


def test_open_view_is_in_the_api(api, street):
    api.post("/api/view", json={"path": f"/datasets/{street}", "title": "Street"})
    view = api.get("/api/view").json()
    assert view["open_view"]["dataset_id"] == street
    assert view["datasets"] == 1 and view["batches"] == 0 and view["active_jobs"] == 0


def test_mcp_publishes_changed_only_when_history_was_written(api, monkeypatch, street):
    sent = []
    monkeypatch.setattr(events, "publish", sent.append)
    _rpc(api, "tools/call", {"name": "list_datasets", "arguments": {}})
    assert not [e for e in sent if e["type"] == "changed"]

    _rpc(api, "tools/call", {"name": "edit_dataset", "arguments": {
        "dataset_id": street, "action": "bulk_change",
        "payload": {"action": "delete_objects", "where": "(person)"}, "dry_run": False}})
    changed = [e for e in sent if e["type"] == "changed"]
    assert len(changed) == 1 and changed[0]["action_id"] and changed[0]["changed"]


def test_mcp_and_cli_export_a_dataset(api, street, tmp_path, workers, finished, capsys, monkeypatch):
    res = _rpc(api, "tools/call", {"name": "export_dataset", "arguments": {
        "dataset_id": street, "path": str(tmp_path / "mcp"), "format": "csv", "where": "car"}}).json()["result"]
    assert not res["isError"]
    job = finished(json.loads(res["content"][0]["text"])["job_id"])
    assert job["result"]["images"] == 2

    # The CLI sends the same request to a running server; here, to this app.
    sent = {}
    monkeypatch.setattr(cli, "_api_call", lambda args, method, path, body=None, params=None: sent.update(
        method=method, path=path, body=body) or {"job_id": 1})
    cli.main(["datasets", "export", str(street), str(tmp_path / "cli"), "--format", "yolo", "--where", "split:val"])
    assert sent == {"method": "POST", "path": f"/api/datasets/{street}/export",
                    "body": {"path": str((tmp_path / "cli").resolve()), "format": "yolo", "where": "split:val"}}
