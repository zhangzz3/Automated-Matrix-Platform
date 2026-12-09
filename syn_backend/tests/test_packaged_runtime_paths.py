import os
import sqlite3
import subprocess
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_backend_port_prefers_packaged_environment(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["SYN_BACKEND_PORT"] = "7310"
    env["BACKEND_PORT"] = "7320"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from fastapi_app.core.config import settings; print(settings.PORT)",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "7310"


def test_manual_tasks_table_uses_synapse_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SYNAPSE_DATA_DIR", str(tmp_path))
    from db.create_manual_tasks_table import create_manual_tasks_table

    create_manual_tasks_table()

    db_path = tmp_path / "db" / "task_queue.db"
    assert db_path.is_file()
    with sqlite3.connect(db_path) as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='manual_tasks'"
        ).fetchone()
    assert table == ("manual_tasks",)


def test_douyin_tiktok_log_path_uses_synapse_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SYNAPSE_DATA_DIR", str(tmp_path))
    module_path = BACKEND_ROOT / "douyin_tiktok_api" / "crawlers" / "utils" / "logger.py"
    source = module_path.read_text(encoding="utf-8")

    assert 'os.getenv("SYNAPSE_DATA_DIR")' in source
    assert 'Path(data_dir) / "logs" / "douyin_tiktok_api"' in source


def test_explicit_data_dir_does_not_restore_canonical_fingerprints(tmp_path):
    source = (BACKEND_ROOT / "fastapi_app" / "main.py").read_text(encoding="utf-8")

    assert "if not _is_canonical_app_data_dir(new_path.parent):" in source
    assert "new_path.mkdir(parents=True, exist_ok=True)" in source


def test_desktop_runtime_redirects_chromium_log_to_data_dir():
    source = (BACKEND_ROOT.parent / "desktop-electron" / "src" / "main" / "index.js").read_text(
        encoding="utf-8"
    )

    assert "env.CHROME_LOG_FILE = path.join(runtimeLogsDir, 'chromium.log')" in source


def test_runtime_writable_modules_use_synapse_data_dir(tmp_path):
    env = os.environ.copy()
    data_dir = tmp_path / "runtime-data"
    env["SYNAPSE_DATA_DIR"] = str(data_dir)
    env["SYNAPSE_DATABASE_PATH"] = str(data_dir / "db" / "database.db")
    env["PYTHONPATH"] = str(BACKEND_ROOT)

    code = (
        "from pathlib import Path; "
        "from utils.runtime_paths import runtime_logs_dir, runtime_database_path; "
        "from ai_service.ai_logger import AILogger; "
        "from db.create_manual_tasks_table import _default_db_path; "
        "from myUtils.browser_context import PersistentBrowserManager; "
        "import myUtils.guide_learner as guide; "
        "paths = [runtime_logs_dir(), runtime_database_path('ai_logs.db'), "
        "_default_db_path(), PersistentBrowserManager().base_dir, guide.LEARNING_LOG]; "
        "print('\\n'.join(str(Path(p).resolve()) for p in paths)); "
        "assert all(str(Path(p).resolve()).startswith(str(Path(r'" + str(data_dir) + "').resolve())) for p in paths); "
        "assert AILogger().db_path == runtime_database_path('ai_logs.db')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert str(data_dir.resolve()) in result.stdout
