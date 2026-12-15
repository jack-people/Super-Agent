"""Create and verify a consistent SQLite backup using SQLite's online backup API."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quick_check(connection: sqlite3.Connection) -> None:
    result = connection.execute("PRAGMA quick_check").fetchone()
    if not result or result[0] != "ok":
        raise RuntimeError(f"SQLite quick_check failed: {result[0] if result else 'no result'}")


def backup_sqlite(source_path: Path, destination_path: Path) -> dict[str, object]:
    source_path = source_path.expanduser().resolve()
    destination_path = destination_path.expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"SQLite source database does not exist: {source_path}")
    if source_path == destination_path:
        raise ValueError("Backup destination must differ from the source database")
    if destination_path.exists():
        raise FileExistsError(f"Refusing to overwrite an existing backup: {destination_path}")

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = sqlite3.connect(str(source_path), timeout=30)
        try:
            _quick_check(source)
            destination = sqlite3.connect(str(destination_path), timeout=30)
            try:
                source.backup(destination, pages=256, sleep=0.05)
                _quick_check(destination)
                table_count = destination.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone()[0]
                row = destination.execute("PRAGMA user_version").fetchone()
                schema_version = int(row[0]) if row else 0
            finally:
                destination.close()
        finally:
            source.close()
        size = destination_path.stat().st_size
        checksum = sha256_file(destination_path)
        manifest = {
            "format": "sqlite-online-backup-v1",
            "source": str(source_path),
            "backup": str(destination_path),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "size_bytes": size,
            "sha256": checksum,
            "table_count": int(table_count),
            "user_version": schema_version,
            "quick_check": "ok",
        }
        manifest_path = destination_path.with_suffix(destination_path.suffix + ".manifest.json")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return manifest
    except BaseException:
        destination_path.unlink(missing_ok=True)
        destination_path.with_suffix(destination_path.suffix + ".manifest.json").unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("log/super-agent.sqlite")
                        if Path("log/super-agent.sqlite").exists() else Path("data/super-agent.sqlite"))
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    manifest = backup_sqlite(args.source, args.destination)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
