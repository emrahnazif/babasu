"""Command-line interface for babasu (`babasu`, `babasu serve`, `babasu mcp`).

Sets BABASU_DATA_DIR and BABASU_TOKEN before importing the server so every module reads the same
workspace and auth settings, and avoids importing `pywebview` in headless server mode.
"""

import argparse
import ipaddress
import os
import secrets
import sys
import webbrowser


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
    _configure_env(args.data_dir, args.token)
    print("babasu MCP stdio bridge is planned for Step 7 (not implemented yet).", file=sys.stderr)
    raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="babasu", description="Local-first computer vision platform.")
    parser.add_argument("--data-dir", default=None, help="Workspace folder (overrides BABASU_DATA_DIR).")
    parser.add_argument("--port", type=int, default=8000, help="Port when running in browser mode (default: 8000).")
    parser.add_argument("--browser", action="store_true", help="Open in a browser instead of a desktop window.")
    parser.add_argument("--no-open", action="store_true", help="Do not automatically open the browser.")

    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run babasu headless as a local or LAN web server.")
    serve.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1; use 0.0.0.0 for LAN).")
    serve.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000).")
    serve.add_argument("--data-dir", default=None, help="Workspace folder (overrides BABASU_DATA_DIR).")
    serve.add_argument("--token", default=None, help="Bearer token (generated automatically when binding beyond localhost).")
    serve.add_argument("--no-auth", action="store_true", help="Disable token auth even when binding beyond localhost.")

    mcp = sub.add_parser("mcp", help="Run the stdio MCP bridge.")
    mcp.add_argument("--url", default="http://127.0.0.1:8000", help="Running babasu server URL.")
    mcp.add_argument("--token", default=None, help="Bearer token for the server.")
    mcp.add_argument("--data-dir", default=None, help="Workspace folder (overrides BABASU_DATA_DIR).")

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        _run_serve(args)
    elif args.command == "mcp":
        _run_mcp(args)
    else:
        _run_app(args)


if __name__ == "__main__":
    main()
