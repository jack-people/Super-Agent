from pathlib import Path
from ..domain.errors import UserError
from .sqlite_store import Store as SQLiteStore


def create_store(state_dir: Path, database_url: str | None = None, *, config=None):
    if database_url:
        if database_url.startswith(("postgresql://", "postgres://")):
            from .postgres_store import PostgresStore
            return PostgresStore(database_url, config=config)
        raise UserError("SUPER_AGENT_DATABASE_URL must use postgresql:// or postgres://")
    if getattr(config, "postgres_ha_system_id", ""):
        raise UserError("PostgreSQL HA requires a database URL")
    return SQLiteStore(Path(state_dir) / "super-agent.sqlite")
