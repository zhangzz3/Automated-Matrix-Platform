from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


_TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="synapse-pytest-"))
os.environ["SYNAPSE_DATA_DIR"] = str(_TEST_DATA_DIR)
os.environ["SYNAPSE_DATABASE_PATH"] = str(_TEST_DATA_DIR / "db" / "database.db")


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)
