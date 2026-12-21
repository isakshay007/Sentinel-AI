"""The RAG seed describes the demo's services."""

from __future__ import annotations

from backend import telemetry
from rag.chroma_store import PAST_INCIDENTS


def test_seed_incidents_name_watched_services() -> None:
    assert {i["service"] for i in PAST_INCIDENTS} <= set(telemetry.SERVICES)


def test_seed_ids_are_unique() -> None:
    ids = [i["id"] for i in PAST_INCIDENTS]
    assert len(ids) == len(set(ids))
