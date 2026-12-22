"""The Alembic migrations and the ORM models must describe the same schema."""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine

from backend.database import Base


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    return not (type_ == "table" and name is not None and name.startswith("checkpoint"))  # LangGraph's own


@pytest.mark.filterwarnings("ignore:Did not recognize type 'vector'")  # pgvector's type; models.Vector declares it
def test_models_match_migrations(pg_engine: Engine) -> None:
    import backend.models  # noqa: F401 - registers every table on Base.metadata

    with pg_engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_name": include_name})
        diff = compare_metadata(ctx, Base.metadata)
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
