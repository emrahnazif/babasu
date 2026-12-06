"""Command-line interface for babasu (`babasu`, `babasu serve`, `babasu mcp`, `babasu skill`, and
JSON-first agent/developer commands talking to a running babasu server).

Keeps heavy imports lazy so CLI queries (`babasu datasets list`, `babasu query`, `babasu mcp`)
start in milliseconds without importing FastAPI or PyTorch.
"""

import argparse
import ipaddress
import json
import os
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8000"
SKILL_SOURCE = Path(__file__).resolve().parent / "skills" / "babasu" / "SKILL.md"
# Where each agent looks for skills, under the home folder.
SKILL_HOMES = {"claude": ".claude", "codex": ".codex", "cursor": ".cursor", "antigravity": ".gemini/antigravity-cli"}


def _is_loopback(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _configure_env(data_dir: str | None = None, token: str | None = None) -> None:
    if data_dir:
        os.environ["BABASU_DATA_DIR"] = data_dir
    if token is not None:
        os.environ["BABASU_TOKEN"] = token


def _desktop_available() -> bool:
    try:
        import webview  # noqa: F401
        return True
    except ImportError:
        return False


class CliError(Exception):
    """A failure to report: what went wrong, and how to fix it."""

    def __init__(self, message: str, fix: str | None = None):
        super().__init__(message)
        self.fix = fix


def _http_json(url: str, method: str = "GET", body: object = None, token: str = "", timeout: float = 120.0) -> object:
    headers = {"Accept": "application/json", "X-Babasu-Client": "cli"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw).get("detail", raw)
        except ValueError:
            detail = raw or exc.reason
        fix = "Pass --token <TOKEN> or set BABASU_TOKEN." if exc.code == 401 else None
        raise CliError(f"HTTP {exc.code}: {detail}", fix) from None
    except urllib.error.URLError as exc:
        raise CliError(
            f"Could not reach babasu at {url}: {exc.reason}",
            "Start babasu first (`babasu` or `babasu serve`) or pass --url <URL>.",
        ) from None


def _out(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _api_call(args: argparse.Namespace, method: str, path: str, body: object = None, params: dict | None = None) -> object:
    base = (args.url or os.environ.get("BABASU_URL") or DEFAULT_URL).rstrip("/")
    token = (args.token or os.environ.get("BABASU_TOKEN") or "").strip()
    clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    qs = f"?{urllib.parse.urlencode(clean)}" if clean else ""
    return _http_json(f"{base}{path}{qs}", method=method, body=body, token=token)


# --- App / Serve / MCP / Skill commands ---


def _run_app(args: argparse.Namespace) -> None:
    _configure_env(args.data_dir)
    if not args.browser and _desktop_available():
        from app.desktop import main as desktop_main

        desktop_main()
        return

    import uvicorn
    from app import config
    from app.server import app

    url = f"http://{config.HOST}:{args.port}/"
    print(f"babasu running at {url} (workspace: {config.DATA_DIR})")
    if not args.no_open:
        webbrowser.open(url)
    uvicorn.run(app, host=config.HOST, port=args.port)


def _run_serve(args: argparse.Namespace) -> None:
    token = args.token if args.token is not None else os.environ.get("BABASU_TOKEN", "").strip()
    if not _is_loopback(args.host) and not token and not args.no_auth:
        token = secrets.token_urlsafe(24)
    _configure_env(args.data_dir, token or None)

    import uvicorn
    from app import config
    from app.server import app

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{args.port}/"
    print(f"babasu server listening on http://{args.host}:{args.port}/")
    print(f"Workspace: {config.DATA_DIR}")
    if token:
        print(f"Auth token: {token}")
        print(f"Open in browser: {url}?token={token}")
    uvicorn.run(app, host=args.host, port=args.port)


def _run_mcp(args: argparse.Namespace) -> None:
    """Stdio JSON-RPC bridge forwarding MCP messages to a running babasu server's POST /mcp."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            print(json.dumps(resp), flush=True)
            continue
        try:
            reply = _api_call(args, "POST", "/mcp", body=msg)
        except CliError as exc:
            if msg.get("id") is not None:
                err = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": str(exc)}}
                print(json.dumps(err), flush=True)
            continue
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False), flush=True)


def _skill_show(args: argparse.Namespace) -> None:
    print(SKILL_SOURCE.read_text())


def _skill_install(args: argparse.Namespace) -> None:
    home = SKILL_HOMES.get(args.target)
    target = Path.home() / home / "skills" / "babasu" / "SKILL.md" if home else Path(args.target).expanduser()
    if target.is_dir():
        target = target / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SKILL_SOURCE, target)
    _out({"installed": str(target), "source": str(SKILL_SOURCE)})


# --- JSON-first client commands ---


def _call(method: str, path: str, **params: str):
    """A command that calls one endpoint: `path` and each param value are formatted from args."""
    def run(args: argparse.Namespace) -> None:
        values = vars(args)
        _out(_api_call(args, method, path.format(**values), params={k: values[v] for k, v in params.items()}))
    return run


def _datasets_get(args: argparse.Namespace) -> None:
    data = _api_call(args, "GET", f"/api/datasets/{args.dataset_id}", params={
        "where": args.where, "page": args.page, "images": args.images, "annotations": 1 if args.annotations else 0,
    })
    if args.stats:
        data["stats"] = _api_call(args, "GET", f"/api/datasets/{args.dataset_id}/stats", params={"field": "class", "where": args.where})
    _out(data)


def _datasets_create(args: argparse.Namespace) -> None:
    classes = [{"name": c.strip()} for c in args.classes.split(",") if c.strip()]
    _out(_api_call(args, "POST", "/api/datasets", body={
        "name": args.name, "description": args.description, "kind": args.kind, "classes": classes,
    }))


def _datasets_import(args: argparse.Namespace) -> None:
    resolved = [str(Path(p).expanduser().resolve()) for p in args.paths]
    _out(_api_call(args, "POST", f"/api/datasets/{args.dataset_id}/import", body={"paths": resolved}))


def _datasets_export(args: argparse.Namespace) -> None:
    body = {"path": str(Path(args.path).expanduser().resolve()), "format": args.format, "where": args.where}
    started = _api_call(args, "POST", f"/api/datasets/{args.dataset_id}/export", body=body)
    if args.wait:
        started["job"] = _poll_job(args, started["job_id"], args.timeout)
    _out(started)


def _datasets_to_dataset(args: argparse.Namespace) -> None:
    body = {"name": args.name} if args.name else {}
    _out(_api_call(args, "POST", f"/api/datasets/{args.dataset_id}/to-dataset", body=body))


def _read_doc(file: str) -> object:
    return json.load(sys.stdin) if file == "-" else json.loads(Path(file).read_text())


def _workflows_check(args: argparse.Namespace) -> None:
    _out(_api_call(args, "POST", "/api/workflows/check", body=_read_doc(args.file)))


def _workflows_save(args: argparse.Namespace) -> None:
    doc = _read_doc(args.file)
    if args.workflow_id:
        _out(_api_call(args, "PUT", f"/api/workflows/{args.workflow_id}", body=doc))
    else:
        _out(_api_call(args, "POST", "/api/workflows", body=doc))


def _run(args: argparse.Namespace) -> None:
    images = {k: v for k, v in {"dataset_id": args.dataset, "where": args.where, "count": args.count}.items() if v not in (None, "")}
    if not images:
        raise CliError("Specify which images to run on.", "Pass --dataset <ID> and/or --where <FILTER>.")
    classes = [c.strip() for c in (args.classes or "").split(",") if c.strip()]
    body = {k: v for k, v in {"images": images, "workflow_id": args.workflow, "classes": classes, "again": args.again}.items() if v}
    started = _api_call(args, "POST", "/api/annotate", body=body)
    if args.wait:
        started["job"] = _poll_job(args, started["job_id"], args.timeout)
    _out(started)


def _poll_job(args: argparse.Namespace, job_id: int, timeout: int) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        job = _api_call(args, "GET", f"/api/jobs/{job_id}")
        if not job.get("active") or time.monotonic() >= deadline:
            return job
        time.sleep(0.5)


def _jobs_wait(args: argparse.Namespace) -> None:
    _out(_poll_job(args, args.job_id, args.timeout))


def _models_unload(args: argparse.Namespace) -> None:
    if args.family and args.variant:
        _out(_api_call(args, "DELETE", f"/api/models/loaded/{args.family}/{args.variant}"))
    else:
        _out(_api_call(args, "DELETE", "/api/models/loaded"))


def _undo(args: argparse.Namespace) -> None:
    _out(_api_call(args, "POST", f"/api/history/{args.action_id}/undo" if args.action_id else "/api/history/undo"))


# --- Argument parser ---


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="babasu", description="Local-first computer vision platform.")
    parser.add_argument("--data-dir", default=None, help="Workspace folder (overrides BABASU_DATA_DIR).")
    parser.add_argument("--port", type=int, default=8000, help="Port when running in browser mode (default: 8000).")
    parser.add_argument("--browser", action="store_true", help="Open in a browser instead of a desktop window.")
    parser.add_argument("--no-open", action="store_true", help="Do not automatically open the browser.")
    parser.set_defaults(func=_run_app)

    # The flags of every command that talks to a running server.
    client = argparse.ArgumentParser(add_help=False)
    client.add_argument("--url", default=None, help=f"Running babasu server URL (default: $BABASU_URL or {DEFAULT_URL}).")
    client.add_argument("--token", default=None, help="Bearer token (default: $BABASU_TOKEN).")

    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run babasu headless as a local or LAN web server.")
    serve.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1; use 0.0.0.0 for LAN).")
    serve.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000).")
    serve.add_argument("--data-dir", default=None, help="Workspace folder (overrides BABASU_DATA_DIR).")
    serve.add_argument("--token", default=None, help="Bearer token (generated automatically when binding beyond localhost).")
    serve.add_argument("--no-auth", action="store_true", help="Disable token auth even when binding beyond localhost.")

    serve.set_defaults(func=_run_serve)

    sub.add_parser("mcp", parents=[client], help="Run the stdio MCP bridge forwarding to a running babasu server.").set_defaults(func=_run_mcp)

    skill_p = sub.add_parser("skill", help="Show or install the babasu SKILL.md for coding agents.")
    skill_sub = skill_p.add_subparsers(dest="skill_cmd", required=True)
    skill_sub.add_parser("show", help="Print SKILL.md to stdout.").set_defaults(func=_skill_show)
    sk_inst = skill_sub.add_parser("install", help="Install SKILL.md for claude, codex, cursor, antigravity, or a path.")
    sk_inst.add_argument("target", nargs="?", default="claude", help="Target agent name or destination file/dir (default: claude).")
    sk_inst.set_defaults(func=_skill_install)

    sub.add_parser("status", parents=[client], help="Show the open browser view, workspace counts, jobs, and loaded models as JSON.").set_defaults(func=_call("GET", "/api/view"))

    ds = sub.add_parser("datasets", help="List, inspect, create, or import datasets and batches (JSON).")
    ds_sub = ds.add_subparsers(dest="ds_cmd", required=True)
    ds_l = ds_sub.add_parser("list", parents=[client])
    ds_l.add_argument("--kind", choices=["dataset", "batch"], default="dataset")
    ds_l.add_argument("--limit", type=int, default=50)
    ds_l.set_defaults(func=_call("GET", "/api/datasets", kind="kind", limit="limit"))
    ds_g = ds_sub.add_parser("get", parents=[client])
    ds_g.add_argument("dataset_id", type=int)
    ds_g.add_argument("--where", default="")
    ds_g.add_argument("--page", type=int, default=1)
    ds_g.add_argument("--images", type=int, default=24)
    ds_g.add_argument("--annotations", action="store_true")
    ds_g.add_argument("--stats", action="store_true")
    ds_g.set_defaults(func=_datasets_get)
    ds_c = ds_sub.add_parser("create", parents=[client])
    ds_c.add_argument("name")
    ds_c.add_argument("--description", default="")
    ds_c.add_argument("--kind", choices=["dataset", "batch"], default="dataset")
    ds_c.add_argument("--classes", default="", help="Comma-separated class names.")
    ds_c.set_defaults(func=_datasets_create)
    ds_i = ds_sub.add_parser("import", parents=[client])
    ds_i.add_argument("dataset_id", type=int)
    ds_i.add_argument("paths", nargs="+")
    ds_i.set_defaults(func=_datasets_import)
    ds_e = ds_sub.add_parser("export", parents=[client], help="Export to COCO, YOLO, or CSV in a new or empty folder.")
    ds_e.add_argument("dataset_id", type=int)
    ds_e.add_argument("path", help="A new or empty folder.")
    ds_e.add_argument("--format", choices=["coco", "yolo", "csv"], default="coco")
    ds_e.add_argument("--where", default="", help="Only the images matching this filter, e.g. 'split:val'.")
    ds_e.add_argument("--wait", action="store_true")
    ds_e.add_argument("--timeout", type=int, default=300)
    ds_e.set_defaults(func=_datasets_export)
    ds_t = ds_sub.add_parser("to-dataset", parents=[client])
    ds_t.add_argument("dataset_id", type=int)
    ds_t.add_argument("--name", default="")
    ds_t.set_defaults(func=_datasets_to_dataset)

    q = sub.add_parser("query", parents=[client], help="Query media across datasets using the filter grammar (JSON).")
    q.add_argument("--dataset", type=int, default=None)
    q.add_argument("--where", default="")
    q.add_argument("--count", type=int, default=None)
    q.set_defaults(func=_call("GET", "/api/images", dataset_id="dataset", where="where", count="count"))

    wf = sub.add_parser("workflows", help="List, inspect, check, or save mozo workflows (JSON).")
    wf_sub = wf.add_subparsers(dest="wf_cmd", required=True)
    wf_sub.add_parser("list", parents=[client]).set_defaults(func=_call("GET", "/api/workflows"))
    wf_g = wf_sub.add_parser("get", parents=[client])
    wf_g.add_argument("workflow_id")
    wf_g.set_defaults(func=_call("GET", "/api/workflows/{workflow_id}"))
    wf_n = wf_sub.add_parser("nodes", parents=[client])
    wf_n.add_argument("--names", default=None, help="Comma-separated node names to inspect in full.")
    wf_n.set_defaults(func=_call("GET", "/api/workflows/nodes", names="names"))
    wf_ck = wf_sub.add_parser("check", parents=[client])
    wf_ck.add_argument("file", help="Workflow JSON file path, or '-' for stdin.")
    wf_ck.set_defaults(func=_workflows_check)
    wf_sv = wf_sub.add_parser("save", parents=[client])
    wf_sv.add_argument("file", help="Workflow JSON file path, or '-' for stdin.")
    wf_sv.add_argument("--id", dest="workflow_id", default=None)
    wf_sv.set_defaults(func=_workflows_save)

    rn = sub.add_parser("run", parents=[client], help="Run a mozo workflow or auto-annotator over images (JSON).")
    rn.add_argument("--dataset", type=int, default=None)
    rn.add_argument("--where", default="")
    rn.add_argument("--count", type=int, default=None)
    rn.add_argument("--workflow", default=None)
    rn.add_argument("--classes", default=None, help="Comma-separated class names.")
    rn.add_argument("--again", action="store_true")
    rn.add_argument("--wait", action="store_true")
    rn.add_argument("--timeout", type=int, default=300)
    rn.set_defaults(func=_run)

    jb = sub.add_parser("jobs", help="Inspect, wait for, cancel, or retry background jobs (JSON).")
    jb_sub = jb.add_subparsers(dest="job_cmd", required=True)
    jb_l = jb_sub.add_parser("list", parents=[client])
    jb_l.add_argument("--limit", type=int, default=20)
    jb_l.set_defaults(func=_call("GET", "/api/jobs", limit="limit"))
    for name, method, path in (("get", "GET", ""), ("cancel", "POST", "/cancel"), ("retry", "POST", "/retry")):
        p = jb_sub.add_parser(name, parents=[client])
        p.add_argument("job_id", type=int)
        p.set_defaults(func=_call(method, "/api/jobs/{job_id}" + path))
    jb_w = jb_sub.add_parser("wait", parents=[client])
    jb_w.add_argument("job_id", type=int)
    jb_w.add_argument("--timeout", type=int, default=300)
    jb_w.set_defaults(func=_jobs_wait)
    jb_lg = jb_sub.add_parser("log", parents=[client])
    jb_lg.add_argument("job_id", type=int)
    jb_lg.add_argument("--offset", type=int, default=0)
    jb_lg.set_defaults(func=_call("GET", "/api/jobs/{job_id}/log", offset="offset"))

    md = sub.add_parser("models", help="List, download, or unload mozo CV models (JSON).")
    md_sub = md.add_subparsers(dest="mod_cmd", required=True)
    md_l = md_sub.add_parser("list", parents=[client])
    md_l.add_argument("--task", default=None)
    md_l.set_defaults(func=_call("GET", "/api/models", task="task"))
    md_sub.add_parser("loaded", parents=[client]).set_defaults(func=_call("GET", "/api/models/loaded"))
    md_d = md_sub.add_parser("download", parents=[client])
    md_d.add_argument("family")
    md_d.add_argument("variant")
    md_d.set_defaults(func=_call("POST", "/api/models/{family}/{variant}/download"))
    md_u = md_sub.add_parser("unload", parents=[client])
    md_u.add_argument("family", nargs="?", default=None)
    md_u.add_argument("variant", nargs="?", default=None)
    md_u.set_defaults(func=_models_unload)

    hs = sub.add_parser("history", parents=[client], help="List recent undoable actions (JSON).")
    hs.add_argument("--limit", type=int, default=25)
    hs.set_defaults(func=_call("GET", "/api/history", limit="limit"))

    un = sub.add_parser("undo", parents=[client], help="Undo the latest action (or a specific action id).")
    un.add_argument("action_id", nargs="?", default=None)
    un.set_defaults(func=_undo)

    sub.add_parser("redo", parents=[client], help="Redo the latest undone action.").set_defaults(func=_call("POST", "/api/history/redo"))

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except CliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if exc.fix:
            print(f"Fix: {exc.fix}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
