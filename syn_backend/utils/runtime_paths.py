"""Runtime-writable paths for development and packaged launches."""

from __future__ import annotations

import os
from pathlib import Path


def runtime_data_dir() -> Path:
    explicit = os.getenv("SYNAPSE_DATA_DIR")
    if explicit:
        return Path(explicit)

    try:
        from fastapi_app.core.config import settings

        return Path(settings.DATA_DIR)
    except Exception:
        pass

    appdata = os.getenv("APPDATA")
    if appdata and (os.getenv("SYNAPSE_APP_ROOT") or os.getenv("SYNAPSE_RESOURCES_PATH")):
        return Path(appdata) / "数智自动化平台" / "data"

    # Standalone development scripts retain the historical project-local fallback.
    return Path(__file__).resolve().parents[1]


def runtime_logs_dir(*parts: str) -> Path:
    path = runtime_data_dir() / "logs"
    if parts:
        path = path.joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def runtime_database_path(filename: str = "database.db") -> Path:
    path = runtime_data_dir() / "db" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def runtime_profiles_dir() -> Path:
    path = runtime_data_dir() / "browser_profiles"
    path.mkdir(parents=True, exist_ok=True)
    return path
