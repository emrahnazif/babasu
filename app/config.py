"""App-wide settings and resource paths."""

import os
import sys
from pathlib import Path

import platformdirs

APP_NAME = "babasu"

WINDOW_SIZE = (1280, 800)
WINDOW_MIN_SIZE = (900, 600)

HOST = "127.0.0.1"

# The three top-level sections in the header bar (product.md "Navigation and mental model").
NAV = [
    [
        {"label": "Studio", "href": "/studio"},
        {"label": "Datasets", "href": "/datasets"},
        {"label": "Models", "href": "/models"},
    ],
]

# Works in dev, installed packages, and PyInstaller builds (bundled modules get __file__ under _MEIPASS).
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
BRAND_DIR = STATIC_DIR / "brand"
APP_ICON = BRAND_DIR / "app-icon.png"

# The user's workspace: settings, database, media, weights, and workflows.
# Override with BABASU_DATA_DIR (or `babasu serve --data-dir PATH`) for a Linux GPU box or external drive.
_env_dir = os.environ.get("BABASU_DATA_DIR", "").strip()
DATA_DIR = Path(_env_dir).expanduser().resolve() if _env_dir else Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))
DB_FILE = DATA_DIR / "babasu.db"
MEDIA_DIR = DATA_DIR / "media"
WEIGHTS_DIR = DATA_DIR / "weights"  # model weights mozo downloads
WORKFLOWS_DIR = DATA_DIR / "workflows"  # workflows the user saved (<id>.json)
TRASH_DIR = DATA_DIR / "trash"  # deleted files/workflows, for 30 days (<action id>/<their path>)

# Optional bearer token (BABASU_TOKEN / `babasu serve --token`); set automatically when binding beyond localhost.
AUTH_TOKEN = os.environ.get("BABASU_TOKEN", "").strip()

# The device vision models run on, one default per platform: Apple silicon, else an NVIDIA GPU.
DEVICE = "mps" if sys.platform == "darwin" else "cuda"
