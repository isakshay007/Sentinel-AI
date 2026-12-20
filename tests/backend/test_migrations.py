"""The Alembic migrations and the ORM models must describe the same schema."""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine

from backend.database import Base


def test_models_match_migrations(pg_engine: Engine) -> None:
    import backend.models  # noqa: F401 - registers every table on Base.metadata

    with pg_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migrations differ; add a migration: {diff}"


def test_downgrade_then_upgrade_round_trips(pg_url: str, pg_engine: Engine) -> None:
    import os
    import subprocess
    import sys

    env = {**os.environ, "DATABASE_URL": pg_url}
    for args in (["downgrade", "base"], ["upgrade", "head"]):
        subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", *args],
            env=env,
            check=True,
            capture_output=True,
        )
