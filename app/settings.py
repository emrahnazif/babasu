"""App settings, stored as JSON in the workspace: appearance and editor preferences."""

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from app import config

SETTINGS_FILE = config.DATA_DIR / "settings.json"

Theme = Literal["system", "light", "dark"]


class Settings(BaseModel):
    theme: Theme = "system"
    # The image editor's click-to-segment tool, on or off, and its model (segment.MODELS): its
    # toolbar menu, not the Settings form.
    segment_tool: bool = True
    click_model: str = "edgetam/edgetam"


def get() -> Settings:
    if SETTINGS_FILE.exists():
        return Settings.model_validate_json(SETTINGS_FILE.read_text())
    return Settings()


def write_file(path: Path, text: str) -> None:
    """Write a file whole: a temporary file, then renamed over it, so it's never half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def save(settings: Settings) -> None:
    write_file(SETTINGS_FILE, settings.model_dump_json(indent=2))


def update(**changes) -> Settings:
    """Apply changes, validated by the Settings model, and save. Raises ValidationError."""
    updated = Settings.model_validate(get().model_dump() | changes)
    save(updated)
    return updated


# What slug() makes, and what an id in a URL may be (a saved workflow's).
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def slug(name: str, taken: set[str]) -> str:
    """A short, readable id from a name ("Wing Check" -> "wing-check"), unique among `taken`."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "item"
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    return candidate
