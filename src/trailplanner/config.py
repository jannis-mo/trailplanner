"""Locate the project home, load .env and expose paths.

The MCP server is usually started by Claude Desktop with an unrelated working
directory, so we can't rely on the CWD. Lookup order for the home directory:

1. ``TRAILPLANNER_HOME`` environment variable
2. the repository root of an editable install (folder holding pyproject.toml)
3. the current working directory
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv


def _find_home() -> Path:
    env = os.getenv("TRAILPLANNER_HOME")
    if env:
        return Path(env).expanduser()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "trailplanner").is_dir():
            return parent
    return Path.cwd()


@dataclass(frozen=True)
class Settings:
    home: Path
    ors_api_key: str | None
    geocode_country: str | None
    garmin_email: str | None
    garmin_password: str | None
    ors_green_quiet: bool = False

    @property
    def output_dir(self) -> Path:
        return self.home / "output"

    @property
    def routes_dir(self) -> Path:
        return self.output_dir / "routes"

    @property
    def library_path(self) -> Path:
        return self.home / "data" / "library.sqlite3"

    @property
    def garmin_token_dir(self) -> Path:
        return self.home / ".garmin_tokens"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    home = _find_home()
    load_dotenv(home / ".env", override=False)
    return Settings(
        home=home,
        ors_api_key=os.getenv("ORS_API_KEY") or None,
        geocode_country=os.getenv("TRAILPLANNER_GEOCODE_COUNTRY") or None,
        ors_green_quiet=os.getenv("ORS_GREEN_QUIET", "").strip().lower() in ("1", "true", "yes"),
        garmin_email=os.getenv("GARMIN_EMAIL") or None,
        garmin_password=os.getenv("GARMIN_PASSWORD") or None,
    )
