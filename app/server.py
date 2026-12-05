"""FastAPI app, plus a helper that runs it with uvicorn in a background thread."""

import hmac
import threading
import time
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from urllib.parse import parse_qsl, urlencode

import uvicorn
from fastapi import Depends, FastAPI, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mozo.workflow.api import workflow_router

from app import config, db, events, history, jobs, mcp, segment, vision
from app import routes
from app.filters import FilterError
from app.routes import datasets, files, pages, settings
from app.routes import history as history_routes
from app.routes import jobs as jobs_routes
from app.routes import runs as runs_routes
from app.routes import vision as vision_routes


class AppFiles(StaticFiles):
    """The app's own static files (CSS, JS, vendor builds), checked again on every use: without a
    Cache-Control the browser guesses how long a file stays fresh and keeps old code after an update.
    Unchanged files answer 304, so asking costs nothing on localhost."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


AUTH_COOKIE = "babasu_token"


class AuthMiddleware:
    """When config.AUTH_TOKEN is set (e.g. `babasu serve --host 0.0.0.0`), require that token on
    requests via `Authorization: Bearer <token>` or the `babasu_token` cookie. Opening any GET URL
    with `?token=<token>` sets the cookie and redirects without the token in the URL."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not config.AUTH_TOKEN:
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path.startswith("/static/"):
            return await self.app(scope, receive, send)

        expected = config.AUTH_TOKEN
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}

        # Check ?token= on GET requests to establish a browser session cookie cleanly.
        raw_query = scope.get("query_string", b"").decode("latin-1")
        if scope["method"] == "GET" and raw_query:
            pairs = parse_qsl(raw_query, keep_blank_values=True)
            given = next((v for k, v in pairs if k == "token"), None)
            if given is not None and hmac.compare_digest(given, expected):
                rest = [(k, v) for k, v in pairs if k != "token"]
                target = path + (f"?{urlencode(rest)}" if rest else "")
                response = RedirectResponse(target or "/", status_code=303)
                response.set_cookie(AUTH_COOKIE, expected, httponly=True, samesite="lax")
                return await response(scope, receive, send)

        # Check Authorization: Bearer <token> or cookie.
        auth = headers.get("authorization", "")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        cookie_token = ""
        if raw_cookie := headers.get("cookie"):
            jar = SimpleCookie()
            jar.load(raw_cookie)
            if AUTH_COOKIE in jar:
                cookie_token = jar[AUTH_COOKIE].value

        if (bearer and hmac.compare_digest(bearer, expected)) or (cookie_token and hmac.compare_digest(cookie_token, expected)):
            return await self.app(scope, receive, send)

        denied = JSONResponse(
            {"detail": "Authentication required. Send Authorization: Bearer <token> or open /?token=<token>."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        return await denied(scope, receive, send)


class Actions:
    """Each request is one action in the history: what it writes is undone together (db.action)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if db.in_action():  # a call the agent makes through the API belongs to its turn
            return await self.app(scope, receive, send)
        with db.action("request", f"{scope['method']} {scope['path']}"):
            action_id = db.current_action().id
            await self.app(scope, receive, send)
        if scope["method"] != "GET":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            if headers.get("x-babasu-client") == "cli":
                events.notify_action(action_id, f"Updated via CLI ({scope['method']} {scope['path']})")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Owns startup and shutdown of everything long-lived (database schema, job workers, loaded models)."""
    db.migrate()
    history.purge()
    vision.setup()
    jobs.run_workers()
    yield
    jobs.shutdown()
    vision.unload_all()


app = FastAPI(title=config.APP_NAME, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
              dependencies=[Depends(routes.known_query)])
app.add_middleware(Actions)
app.add_middleware(AuthMiddleware)
app.mount("/static", AppFiles(directory=config.STATIC_DIR), name="static")
# check_dir=False: the folder appears with the first stored file.
app.mount("/media", StaticFiles(directory=config.MEDIA_DIR, check_dir=False), name="media")
app.include_router(pages.router)
app.include_router(files.router)
app.include_router(datasets.router)
app.include_router(settings.router)
app.include_router(jobs_routes.router)
app.include_router(vision_routes.router)
app.include_router(runs_routes.router)
app.include_router(history_routes.router)
app.include_router(events.router)
app.include_router(mcp.router)
# mozo's workflow editor and the routes it calls (the builder's canvas, /mozo/workflow): its Test
# loads models through ours, and whole runs are our jobs, so it offers no Run of its own.
app.include_router(workflow_router(models=vision.load, process=False), prefix="/mozo")
app.add_exception_handler(FilterError, datasets.filter_error)
app.add_exception_handler(segment.Loading, datasets.click_loading)
app.add_exception_handler(RequestValidationError, routes.refused)
routes.check_writes(app.openapi())
mcp.setup(app)


def start_server() -> tuple[uvicorn.Server, threading.Thread, str]:
    """Start uvicorn on a free localhost port. Returns the server, its thread and its URL.

    To stop: set `server.should_exit` and join the thread, so the lifespan's shutdown
    (which stops running jobs) completes before the process exits.
    """
    # port=0: the OS picks a free port. timeout_graceful_shutdown: open requests (e.g. a streaming
    # agent reply) get a few seconds to end before they're cancelled, so closing never hangs.
    server = uvicorn.Server(uvicorn.Config(app, host=config.HOST, port=0, timeout_graceful_shutdown=3))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("uvicorn failed to start")
        time.sleep(0.01)

    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://{config.HOST}:{port}/"
