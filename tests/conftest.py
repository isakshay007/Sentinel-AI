"""Shared pytest fixtures.

Database tests run against a real Postgres 16 with pgvector, started with Testcontainers and migrated with Alembic, so they
exercise the same schema as production. Set ``TEST_DATABASE_URL`` to reuse an existing database instead
(it is migrated and its tables are truncated between tests, so never point it at real data).

Modules import ``SessionLocal`` by name, so the fixture re-binds that one sessionmaker in place rather than
replacing it.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text

# Never call a real model or start the watcher from tests.
os.environ["WATCHER_ENABLED"] = "0"

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        yield url
        return
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16", username="sentinel", password="sentinel", dbname="sentinel") as pg:
        yield pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")


@pytest.fixture(scope="session")
def pg_engine(pg_url: str) -> Iterator[Engine]:
    os.environ["DATABASE_URL"] = pg_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": pg_url},
        check=True,
        capture_output=True,
    )
    from backend import database

    engine = create_engine(pg_url, pool_pre_ping=True)
    database.engine = engine
    database.SessionLocal.configure(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db(pg_engine: Engine) -> Iterator[None]:
    """Empty every table before the test; the test uses the app's own SessionLocal."""
    import backend.models  # noqa: F401 - registers the tables, whatever the test itself imports
    from backend.database import Base

    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with pg_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables}"))
    yield


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _no_real_fault_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fault records go to a temporary file and never to BigQuery (tests that need either set them up)."""
    from faults import journal
    from ml import bq

    monkeypatch.setattr(journal, "LOCAL", tmp_path / "fault_events.jsonl")
    monkeypatch.setattr(bq, "configured", lambda: False)


@pytest.fixture
def champion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, list[dict]]]:
    """A tiny champion detector (tests/tiny_detector.py) and the minutes it reads: append rows to
    ``state["rows"]``. No scikit-learn, no trained model, no Prometheus."""
    from backend import detection
    from tests.tiny_detector import write_models

    write_models(tmp_path / "models")
    monkeypatch.setattr(detection, "MODEL_DIR", tmp_path / "models")
    monkeypatch.setattr(detection, "CHALLENGER_DIR", None)
    detection.reset()
    state: dict[str, list[dict]] = {"rows": []}

    async def metric_rows(start, end):
        return list(state["rows"])

    monkeypatch.setattr("ml.export.metric_rows", metric_rows)
    yield state
    detection.reset()
