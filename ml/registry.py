"""Vertex AI Model Registry and the artifacts in Cloud Storage, over REST (httpx and google-auth, as ml/bq.py), so
the backend can load the champion without the Vertex AI SDK (P4-T6, ADR-0009).

One registered model, ``sentinel-models``, holds every trained set (detectors, incident type, recovery, log
clusters) as versions; each version's artifact URI is a Cloud Storage directory laid out like ``ml/models/``.
Aliases say which version does what: ``champion`` decides in the Watcher, ``challenger`` runs in shadow (P4-T7).
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from backend import telemetry

logger = logging.getLogger(__name__)

LOCATION = os.getenv("SENTINEL_ML_LOCATION", "us-central1")
MODEL_NAME = os.getenv("SENTINEL_MODEL_NAME", "sentinel-models")
STORAGE = "https://storage.googleapis.com/storage/v1"
DOWNLOAD = "https://storage.googleapis.com/download/storage/v1"
LRO_POLL_S = 2.0
LRO_TIMEOUT_S = 300.0


def _api() -> str:
    return f"https://{LOCATION}-aiplatform.googleapis.com/v1"


def _parent() -> str:
    return f"projects/{telemetry._project()}/locations/{LOCATION}"


def split_gcs(uri: str) -> tuple[str, str]:
    """gs://bucket/a/b → (bucket, "a/b/")."""
    if not uri.startswith("gs://"):
        raise ValueError(f"not a Cloud Storage URI: {uri!r}")
    bucket, _, prefix = uri[5:].partition("/")
    return bucket, (prefix.rstrip("/") + "/") if prefix else ""


class Registry:
    """``async with Registry() as r``; every call is one REST request (or a few, for an operation)."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._own = client is None

    async def __aenter__(self) -> Registry:
        if self._client is None:
            self._client = await telemetry._async_client()
            self._client.timeout = httpx.Timeout(60.0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._own and self._client is not None:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("use Registry as an async context manager")
        return self._client

    async def _call(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        r = await telemetry._send(self.client, method, url, **kwargs)
        r.raise_for_status()
        return r.json() if r.content else {}

    # --- models and versions -------------------------------------------------------------------------------

    async def find(self, display_name: str = MODEL_NAME) -> dict[str, Any] | None:
        """The registered model with this display name (its default version), or None."""
        body = await self._call(
            "GET", f"{_api()}/{_parent()}/models", params={"filter": f'display_name="{display_name}"'}
        )
        models = body.get("models") or []
        return models[0] if models else None

    async def version(self, alias: str, display_name: str = MODEL_NAME) -> dict[str, Any] | None:
        """The version carrying ``alias`` (champion, challenger), or None when there is no model or no such alias."""
        model = await self.find(display_name)
        if model is None:
            return None
        try:
            r = await telemetry._send(self.client, "GET", f"{_api()}/{model['name'].split('@', 1)[0]}@{alias}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:  # no version holds that alias
                return None
            raise
        body: dict[str, Any] = r.json()
        return body

    async def upload(
        self,
        artifact_uri: str,
        image: str,
        aliases: list[str],
        labels: dict[str, str],
        description: str,
        display_name: str = MODEL_NAME,
    ) -> dict[str, Any]:
        """A new version (the first creates the model), with ``aliases``; the uploaded version's model resource."""
        existing = await self.find(display_name)
        model: dict[str, Any] = {
            "displayName": display_name,
            "description": description,
            "artifactUri": artifact_uri,
            "labels": labels,
            "versionAliases": aliases,
            # never deployed to an endpoint (the backend scores in process, ADR-0009); the ml image is the honest
            # answer to "what runs this model"
            "containerSpec": {"imageUri": image, "command": ["python", "-m", "ml.steps", "describe"]},
        }
        body: dict[str, Any] = {"model": model}
        if existing:
            body["parentModel"] = existing["name"]
        op = await self._call("POST", f"{_api()}/{_parent()}/models:upload", json=body)
        done = await self._wait(op)
        name = done["response"]["model"]
        version = done["response"].get("modelVersionId", "1")
        return await self._call("GET", f"{_api()}/{name}@{version}")

    async def set_aliases(self, model_name: str, version_id: str, add: list[str], remove: list[str]) -> list[str]:
        """Move aliases onto a version (an alias held by another version moves) and drop ``remove`` from it; the
        version's aliases after. ``model_name`` may already name a version (``…/models/ID@3``)."""
        versioned = f"{_api()}/{model_name.split('@', 1)[0]}@{version_id}"
        held = set((await self._call("GET", versioned)).get("versionAliases") or [])
        body = {"versionAliases": [*add, *[f"-{a}" for a in remove if a in held]]}  # "-a" only for an alias it holds
        out = await self._call("POST", f"{versioned}:mergeVersionAliases", json=body)
        return list(out.get("versionAliases") or [])

    async def _wait(self, op: dict[str, Any]) -> dict[str, Any]:
        waited = 0.0
        while not op.get("done"):
            if waited > LRO_TIMEOUT_S:
                raise TimeoutError(f"operation {op.get('name')} still running after {LRO_TIMEOUT_S:.0f} s")
            await asyncio.sleep(LRO_POLL_S)
            waited += LRO_POLL_S
            op = await self._call("GET", f"{_api()}/{op['name']}")
        if op.get("error"):
            raise RuntimeError(f"operation failed: {op['error']}")
        return op

    # --- artifacts in Cloud Storage ------------------------------------------------------------------------

    async def download(self, uri: str, dest: Path) -> list[Path]:
        """Every object under a gs:// directory into ``dest``, keeping the relative paths."""
        bucket, prefix = split_gcs(uri)
        names: list[str] = []
        token: str | None = None
        while True:
            params = {"prefix": prefix, **({"pageToken": token} if token else {})}
            page = await self._call("GET", f"{STORAGE}/b/{bucket}/o", params=params)
            names += [o["name"] for o in page.get("items", []) if not o["name"].endswith("/")]
            token = page.get("nextPageToken")
            if not token:
                break
        out = []
        for name in names:
            target = _inside(dest, name[len(prefix) :])
            r = await telemetry._send(
                self.client, "GET", f"{DOWNLOAD}/b/{bucket}/o/{quote(name, safe='')}", params={"alt": "media"}
            )
            r.raise_for_status()
            _write(target, r.content)
            out.append(target)
        return out

    async def upload_dir(self, src: Path, uri: str) -> int:
        """Every file under ``src`` to a gs:// directory; the number of files."""
        bucket, prefix = split_gcs(uri)
        count = 0
        for rel, content in _files(src):
            r = await telemetry._send(
                self.client,
                "POST",
                f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
                params={"uploadType": "media", "name": prefix + rel},
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
            r.raise_for_status()
            count += 1
        return count


def _inside(dest: Path, rel: str) -> Path:
    """dest/rel, refusing a name that would land outside dest (an object named ../x)."""
    target = (dest / rel).resolve()
    if not rel or dest.resolve() not in target.parents:
        raise ValueError(f"refusing to write {rel!r} outside {dest}")
    return target


def _write(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def _files(src: Path) -> list[tuple[str, bytes]]:
    return [(p.relative_to(src).as_posix(), p.read_bytes()) for p in sorted(src.rglob("*")) if p.is_file()]


async def fetch(alias: str, dest: Path) -> dict[str, Any] | None:
    """Download the version with ``alias`` into ``dest``; its version resource, or None without one."""
    async with Registry() as r:
        version = await r.version(alias)
        if version is None:
            return None
        await r.download(version["artifactUri"], dest)
        return version
