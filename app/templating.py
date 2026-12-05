from contextlib import closing
from functools import cache
from urllib.parse import urlencode

from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app import annotators, config, datasets, db, formatting, jobs, media, settings


@cache
def logo() -> Markup:
    """The babasu logo, inlined like the icons; where it's shown sets its colour and line width."""
    return Markup((config.BRAND_DIR / "logo.svg").read_text())


def jobs_overview() -> dict:
    """Shell data for base.html: the jobs drawer and count are rendered with every page,
    so they're right before js/jobs.js runs."""
    with closing(db.connect()) as conn:
        return jobs.overview(conn)


def under(path: str, href: str) -> bool:
    """Whether a page is at href or below it: /datasets/3 is under /datasets."""
    return path == href or path.startswith(href + "/")


def section_of(path: str, crumbs: list[tuple[str, str | None]] = ()) -> dict | None:
    """The navigation item (of config.NAV) a page is in, if any: the one whose link is the longest
    match of its path, or else of where its breadcrumb starts (an image, /images/7, is in its
    dataset's: Datasets)."""
    for place in [path] + [href for _, href in crumbs if href][:1]:
        found = [item for group in config.NAV for item in group if under(place, item["href"])]
        if found:
            return max(found, key=lambda item: len(item["href"]))
    return None


def page_name(title: str) -> str:
    """A page's own name from its title: "COCO val · babasu" -> "COCO val"."""
    return title.strip().removesuffix(f" · {config.APP_NAME}")


def query(params: dict, **changes) -> str:
    """A link's query string: params with changes, leaving out empty values (None, "").
    query({"q": "night"}, show="labelled") -> "?q=night&show=labelled"; query({}) -> "?"."""
    kept = {k: v for k, v in (params | changes).items() if v not in (None, "")}
    return "?" + urlencode(kept)


def options(items, value: str, label: str) -> list[tuple]:
    """(value, label) pairs from dicts or objects, for the select() macro: models | options("id", "name")."""
    get = lambda item, key: item[key] if isinstance(item, dict) else getattr(item, key)
    return [(get(item, value), get(item, label)) for item in items]


templates = Jinja2Templates(directory=config.TEMPLATES_DIR)
templates.env.filters.update(formatting.FILTERS)
templates.env.globals.update(formatting.GLOBALS)
templates.env.filters["options"] = options
templates.env.globals["app_name"] = config.APP_NAME
templates.env.globals["nav"] = config.NAV
templates.env.globals["section_of"] = section_of
templates.env.globals["under"] = under
templates.env.globals["query"] = query
templates.env.globals["logo"] = logo
templates.env.globals["settings"] = settings.get
templates.env.globals["jobs_overview"] = jobs_overview
templates.env.globals["media_formats"] = media.FORMATS_TEXT
templates.env.globals["tasks"] = datasets.TASKS
templates.env.globals["annotators"] = annotators.FINDERS
templates.env.globals["media_suffixes"] = ",".join(sorted(media.SUFFIXES))
