from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path


DATA_DIRS = ("cookiesFile", "fingerprints", "browser_profiles", "videoFile", "uploads")
MARKER_NAME = ".project-data-migration-v1.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_tree(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _table_names(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return [row[0] for row in rows]


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    escaped = table.replace('"', '""')
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{escaped}")')]


def _merge_database(source: Path, target: Path, backup_target: Path) -> dict[str, int]:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        return {"tables": 0, "rows_added": 0}
    if not target.exists():
        shutil.copy2(source, target)
        return {"tables": 0, "rows_added": 0}

    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".db", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        shutil.copy2(source, temporary)
        connection = sqlite3.connect(temporary)
        try:
            connection.execute("ATTACH DATABASE ? AS old_target", (str(backup_target),))
            source_tables = set(_table_names(connection))
            target_tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM old_target.sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            rows_added = 0
            tables_merged = 0
            for table in sorted(target_tables - source_tables):
                schema_row = connection.execute(
                    "SELECT sql FROM old_target.sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not schema_row or not schema_row[0]:
                    continue
                connection.execute(schema_row[0])
                escaped = table.replace('"', '""')
                connection.execute(
                    f'INSERT INTO main."{escaped}" SELECT * FROM old_target."{escaped}"'
                )
                rows_added += connection.execute(
                    f'SELECT COUNT(*) FROM main."{escaped}"'
                ).fetchone()[0]
                tables_merged += 1
            for table in sorted(source_tables & target_tables):
                main_columns = _columns(connection, table)
                escaped = table.replace('"', '""')
                target_columns = [
                    row[1]
                    for row in connection.execute(f'PRAGMA old_target.table_info("{escaped}")')
                ]
                common = [column for column in main_columns if column in target_columns]
                if not common:
                    continue
                quoted = ", ".join(f'"{column.replace(chr(34), chr(34) * 2)}"' for column in common)
                before = connection.total_changes
                connection.execute(
                    f'INSERT OR IGNORE INTO main."{escaped}" ({quoted}) '
                    f'SELECT {quoted} FROM old_target."{escaped}"'
                )
                rows_added += connection.total_changes - before
                tables_merged += 1
            connection.commit()
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"database integrity check failed for {target.name}: {integrity}")
        finally:
            connection.close()
        os.replace(temporary, target)
        return {"tables": tables_merged, "rows_added": rows_added}
    finally:
        temporary.unlink(missing_ok=True)


def migrate(source: Path, target: Path, force: bool = False) -> dict[str, object]:
    source = source.resolve()
    target = target.resolve()
    marker = target / MARKER_NAME
    if marker.exists() and not force:
        return {"status": "already_migrated", "marker": str(marker)}
    if source == target:
        return {"status": "same_directory"}

    target.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = target.parent / "data-migration-backups" / timestamp
    source_backup = backup_root / "project-data"
    target_backup = backup_root / "appdata-before-merge"
    backup_root.mkdir(parents=True, exist_ok=False)

    source_db = source / "db"
    target_db = target / "db"
    _backup_tree(source_db, source_backup / "db")
    _backup_tree(target_db, target_backup / "db")
    for name in DATA_DIRS:
        _backup_tree(target / name, target_backup / name)

    database_results: dict[str, dict[str, int]] = {}
    target_db.mkdir(parents=True, exist_ok=True)
    for source_path in sorted(source_db.glob("*.db")):
        target_path = target_db / source_path.name
        backup_target = target_backup / "db" / source_path.name
        if target_path.exists() and not backup_target.exists():
            raise RuntimeError(f"missing database backup: {backup_target}")
        database_results[source_path.name] = _merge_database(
            source_path,
            target_path,
            backup_target if backup_target.exists() else target_path,
        )

    copied = 0
    conflicts = 0
    for name in DATA_DIRS:
        source_dir = source / name
        if not source_dir.exists():
            continue
        target_dir = target / name
        for source_file in source_dir.rglob("*"):
            if not source_file.is_file():
                continue
            relative = source_file.relative_to(source_dir)
            target_file = target_dir / relative
            target_file.parent.mkdir(parents=True, exist_ok=True)
            if target_file.exists() and _sha256(source_file) != _sha256(target_file):
                conflicts += 1
            if not target_file.exists() or _sha256(source_file) != _sha256(target_file):
                shutil.copy2(source_file, target_file)
                copied += 1

    result = {
        "status": "migrated",
        "source": str(source),
        "target": str(target),
        "backup": str(backup_root),
        "databases": database_results,
        "files_copied": copied,
        "file_conflicts": conflicts,
        "completed_at": datetime.now().isoformat(timespec="seconds"),
    }
    marker.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Safely merge project runtime data into AppData.")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    print(json.dumps(migrate(args.source, args.target, args.force), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
