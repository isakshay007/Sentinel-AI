"""Incident memory on pgvector: postmortems and outcomes of past incidents, searched by meaning.

The Diagnostician looks up incidents like the current one; the Scribe writes each outcome and postmortem back.
Embeddings come from Vertex AI through ``backend/llm.py`` (``embed``) and live in the ``memories`` table next to
everything else in Sentinel's Postgres (cosine distance, HNSW index). No embedding service, no second database.

When embeddings cannot be computed (no project, budget spent, API down) memories are still stored, without a
vector, and searches fall back to matching words, so the agents keep working. The next memory stored with one completes
those without.

Seed the synthetic history (agents/past_incidents.json, written for the demo, not real incidents):

  uv run python -m agents.memory --seed
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import text

from backend.database import SessionLocal
from backend.models import Memory

logger = logging.getLogger(__name__)

Embedder = Callable[[list[str], bool], Awaitable[list[list[float]]]]
SEED = Path(__file__).resolve().parent / "past_incidents.json"
SET_VECTOR = text("UPDATE memories SET embedding = CAST(:v AS vector) WHERE id = :id")
STOP = {"the", "and", "for", "with", "from", "that", "this", "was", "are", "not", "its", "has", "have"}


async def _vertex(texts: list[str], query: bool) -> list[list[float]]:
    from backend.llm import embed

    return await embed(texts, query=query)


def _literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.7g}" for v in vec) + "]"


class PgMemory:
    """The production ``Memory`` port (agents/ports.py)."""

    def __init__(self, embedder: Embedder | None = None) -> None:
        self.embedder = embedder or _vertex

    async def _embed(self, texts: list[str], query: bool) -> list[list[float]] | None:
        try:
            return await self.embedder(texts, query)
        except Exception as exc:
            logger.warning("[MEMORY] embeddings unavailable (%s); falling back to word search", str(exc)[:120])
            return None

    async def add(self, kind: str, text_: str, meta: dict[str, Any]) -> None:
        vectors = await self._embed([text_], False)
        await asyncio.to_thread(self._insert, kind, text_, meta, vectors[0] if vectors else None)
        if vectors:
            await self._complete()

    async def _complete(self, limit: int = 20) -> None:
        """Give the memories stored while there were no embeddings their vector: no search by meaning finds them until
        then (game day, 2026-12-27)."""
        rows = await asyncio.to_thread(self._without_vector, limit)
        vectors = await self._embed([t for _, t in rows], False) if rows else None
        for (id_, _), vec in zip(rows, vectors or [], strict=False):
            await asyncio.to_thread(self._set_vector, id_, vec)

    async def add_many(self, items: list[tuple[str, str, dict[str, Any]]]) -> int:
        vectors = await self._embed([t for _, t, _ in items], False)
        for i, (kind, text_, meta) in enumerate(items):
            await asyncio.to_thread(self._insert, kind, text_, meta, vectors[i] if vectors else None)
        return len(items)

    async def search(self, text_: str, k: int = 3, kind: str | None = None) -> list[dict[str, Any]]:
        vectors = await self._embed([text_], True)
        if vectors:
            return await asyncio.to_thread(self._nearest, vectors[0], k, kind)
        return await asyncio.to_thread(self._words, text_, k, kind)

    # --- SQL -------------------------------------------------------------------------------------------

    @staticmethod
    def _insert(kind: str, text_: str, meta: dict[str, Any], vec: list[float] | None) -> None:
        db = SessionLocal()
        try:
            row = Memory(kind=kind, service=meta.get("service"), text=text_, meta=meta)
            db.add(row)
            db.flush()
            if vec is not None:
                db.execute(SET_VECTOR, {"v": _literal(vec), "id": row.id})
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _without_vector(limit: int) -> list[tuple[str, str]]:
        sql = text("SELECT id, text FROM memories WHERE embedding IS NULL ORDER BY created_at DESC LIMIT :n")
        db = SessionLocal()
        try:
            return [(r.id, r.text) for r in db.execute(sql, {"n": limit})]
        finally:
            db.close()

    @staticmethod
    def _set_vector(id_: str, vec: list[float]) -> None:
        db = SessionLocal()
        try:
            db.execute(SET_VECTOR, {"v": _literal(vec), "id": id_})
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _row(r: Any, score: float | None) -> dict[str, Any]:
        meta = r.meta if isinstance(r.meta, dict) else json.loads(r.meta or "{}")
        return {"kind": r.kind, "text": r.text, "service": r.service, "similarity": score, **meta}

    def _nearest(self, vec: list[float], k: int, kind: str | None) -> list[dict[str, Any]]:
        where = "embedding IS NOT NULL" + (" AND kind = :kind" if kind else "")
        sql = text(
            f"SELECT kind, service, text, meta, 1 - (embedding <=> CAST(:v AS vector)) AS score "  # noqa: S608 - fixed SQL, values bound
            f"FROM memories WHERE {where} ORDER BY embedding <=> CAST(:v AS vector) LIMIT :k"
        )
        db = SessionLocal()
        try:
            rows = db.execute(sql, {"v": _literal(vec), "k": k, "kind": kind}).all()
            return [self._row(r, round(float(r.score), 4)) for r in rows]
        finally:
            db.close()

    def _words(self, text_: str, k: int, kind: str | None) -> list[dict[str, Any]]:
        words = [w for w in re.findall(r"[a-z][a-z_-]{2,}", text_.lower()) if w not in STOP][:8]
        db = SessionLocal()
        try:
            q = db.query(Memory)
            if kind:
                q = q.filter(Memory.kind == kind)
            rows = q.order_by(Memory.created_at.desc()).limit(500).all()
            scored = []
            for r in rows:
                hay = r.text.lower()
                hits = sum(1 for w in words if w in hay)
                if hits:
                    scored.append((hits / max(len(words), 1), r))
            scored.sort(key=lambda p: p[0], reverse=True)
            return [self._row(r, round(s, 4)) for s, r in scored[:k]]
        finally:
            db.close()


def seed_items(path: Path = SEED) -> list[tuple[str, str, dict[str, Any]]]:
    """The synthetic past incidents as memories: one postmortem each."""
    items = []
    for inc in json.loads(path.read_text()):
        body = (
            f"{inc['title']}. Symptoms: {inc['symptoms']} Root cause: {inc['root_cause']} "
            f"Resolution: {inc['resolution']}"
        )
        meta = {
            "service": inc["service"],
            "category": inc["type"],
            "title": inc["title"],
            "resolution": inc["resolution"],
            "source": "synthetic seed",
            "seed_id": inc["id"],
        }
        items.append(("postmortem", body, meta))
    return items


async def seed(memory: PgMemory | None = None) -> int:
    """Add the seed once: nothing if it is already there."""

    def present() -> bool:
        db = SessionLocal()
        try:
            return db.query(Memory).filter(Memory.kind == "postmortem").count() > 0
        finally:
            db.close()

    if await asyncio.to_thread(present):
        return 0
    return await (memory or PgMemory()).add_many(seed_items())


def main() -> None:
    parser = argparse.ArgumentParser(description="Sentinel incident memory")
    parser.add_argument("--seed", action="store_true", help="add the synthetic past incidents (once)")
    parser.add_argument("--query", help="search the memory")
    args = parser.parse_args()
    if args.seed:
        print(f"seeded {asyncio.run(seed())} memories")
    if args.query:
        for hit in asyncio.run(PgMemory().search(args.query, k=3)):
            print(f"{hit['similarity']}: {hit['text'][:120]}")


if __name__ == "__main__":
    main()
