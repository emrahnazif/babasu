"""Settings pages. Forms post, then redirect back to where the user came from (?next=)."""

from typing import Annotated, get_args

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import config, settings
from app.routes import safe_next
from app.templating import query, templates

router = APIRouter(prefix="/settings")

GENERAL = {"label": "General", "href": "/settings/general"}
SECTIONS = [GENERAL]


def _page(request: Request, template: str, section: dict, next: str | None, **context):
    next = safe_next(next)
    return templates.TemplateResponse(
        request, template, {"sections": SECTIONS, "section": section, "next": next, "back": query({"next": next}), **context}
    )


@router.get("/general", response_class=HTMLResponse)
def general(request: Request, next: str | None = None):
    return _page(request, "settings/general.html", GENERAL, next, current=settings.get(),
                 themes=[(t, t.capitalize()) for t in get_args(settings.Theme)], data_dir=config.DATA_DIR)


@router.post("/general")
def save_general(theme: Annotated[settings.Theme, Form()], next: str | None = None):
    settings.update(theme=theme)
    return RedirectResponse(safe_next(next), status_code=303)
