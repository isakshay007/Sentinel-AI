"""Incident memory on pgvector, with a deterministic stand-in for the embedding model."""

from __future__ import annotations

import hashlib
import math

import pytest

from agents import memory
from agents.memory import PgMemory
from backend.database import SessionLocal
from backend.models import Memory

pytestmark = pytest.mark.anyio

TOPICS = ["memory", "cpu", "deploy", "network", "disk", "cache"]


async def embedder(texts: list[str], query: bool) -> list[list[float]]:
    """768-d vectors: one axis per topic word present, plus a little hash noise, normalised."""
    out = []
    for t in texts:
        v = [0.0] * 768
        for i, topic in enumerate(TOPICS):
            if topic in t.lower():
                v[i] = 1.0
        h = hashlib.sha256(t.encode()).digest()
        for i in range(16):
            v[100 + i] = h[i] / 2550.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out


async def broken(texts: list[str], query: bool) -> list[list[float]]:
    raise RuntimeError("SENTINEL_GCP_PROJECT is not set")


async def test_search_returns_the_nearest_memories(db: None) -> None:
    m = PgMemory(embedder)
    await m.add("postmortem", "Memory leak in cart: memory grew to 98%", {"service": "cart"})
    await m.add("postmortem", "Bad deploy of payment raised errors", {"service": "payment"})
    await m.add("outcome", "CPU saturation on frontend fixed by scaling", {"service": "frontend"})

    hits = await m.search("memory climbing on cart", k=2)
    assert hits[0]["service"] == "cart" and hits[0]["kind"] == "postmortem"
    assert hits[0]["similarity"] > hits[1]["similarity"]
    assert [h["service"] for h in await m.search("cpu", k=3, kind="outcome")] == ["frontend"]


async def test_without_embeddings_it_stores_and_matches_words(db: None) -> None:
    m = PgMemory(broken)
    await m.add("outcome", "Restart of checkout did not hold: memory_percent=96", {"service": "checkout"})
    await m.add("outcome", "Scaled frontend for cpu", {"service": "frontend"})
    with SessionLocal() as s:
        assert s.query(Memory).count() == 2
    hits = await m.search("checkout memory_percent high", k=3)
    assert [h["service"] for h in hits] == ["checkout"]


async def test_what_was_stored_without_embeddings_is_found_once_they_are_back(db: None) -> None:
    await PgMemory(broken).add("postmortem", "CPU saturation on frontend, fixed by a restart", {"service": "frontend"})
    m = PgMemory(embedder)
    assert await m.search("cpu", k=3) == []
    await m.add("outcome", "Bad deploy of payment", {"service": "payment"})
    assert (await m.search("cpu", k=1))[0]["service"] == "frontend"


async def test_seed_adds_the_synthetic_history_once(db: None) -> None:
    m = PgMemory(embedder)
    n = await memory.seed(m)
    assert n == len(memory.seed_items()) >= 10
    assert await memory.seed(m) == 0
    [hit] = await m.search("Memory leak in recommendation connection pool", k=1)
    assert hit["source"] == "synthetic seed" and hit["category"]
