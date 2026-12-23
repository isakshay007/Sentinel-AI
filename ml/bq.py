"""BigQuery over its REST API, with the same credentials as the telemetry reads (ADR-0005: ``httpx`` and
``google-auth``, no client library in the backend image).

Writes are load jobs, which are free (streaming inserts are not): rows go into a scratch table, then one MERGE
puts them into the target on its key columns, so exporting the same minutes twice never duplicates a row.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

import httpx

from backend import telemetry

logger = logging.getLogger(__name__)

DATASET = os.getenv("SENTINEL_ML_DATASET", "sentinel_ml")
LOCATION = os.getenv("SENTINEL_ML_LOCATION", "us-central1")
API = "https://bigquery.googleapis.com/bigquery/v2"
UPLOAD = "https://bigquery.googleapis.com/upload/bigquery/v2"
POLL_S = 1.0
JOB_TIMEOUT_S = 300.0


def configured() -> bool:
    """True when there is a project to write to (local runs without one keep only the local files)."""
    return bool(telemetry.PROJECT)


def table_ref(table: str) -> str:
    """`project.dataset.table` for SQL; table names come from code, never from input."""
    if not table.replace("_", "").isalnum():
        raise ValueError(f"invalid table name {table!r}")
    return f"`{telemetry._project()}.{DATASET}.{table}`"


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"cannot write {type(value).__name__} to BigQuery")


def ndjson(rows: Sequence[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r, default=_json_default) + "\n" for r in rows).encode()


def _value(field: dict[str, Any], raw: Any) -> Any:
    """A query result cell in Python terms (the REST API returns strings)."""
    if raw is None:
        return None
    kind = field.get("type")
    if field.get("mode") == "REPEATED":
        return [_value({**field, "mode": "NULLABLE"}, v["v"]) for v in raw]
    if kind in ("INTEGER", "INT64"):
        return int(raw)
    if kind in ("FLOAT", "FLOAT64", "NUMERIC", "BIGNUMERIC"):
        return float(raw)
    if kind in ("BOOLEAN", "BOOL"):
        return raw == "true"
    if kind == "TIMESTAMP":
        return datetime.fromtimestamp(float(raw), tz=UTC)
    if kind == "JSON":
        return json.loads(raw)
    return raw


def rows_of(response: dict[str, Any]) -> list[dict[str, Any]]:
    fields = response.get("schema", {}).get("fields", [])
    return [
        {f["name"]: _value(f, cell["v"]) for f, cell in zip(fields, row["f"], strict=True)}
        for row in response.get("rows", [])
    ]


class BigQuery:
    """A session against one project; use as ``async with BigQuery() as bq``."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._own = client is None

    async def __aenter__(self) -> BigQuery:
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
            raise RuntimeError("use BigQuery as an async context manager")
        return self._client

    def _url(self, path: str, base: str = API) -> str:
        return f"{base}/projects/{telemetry._project()}/{path}"

    async def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Run standard SQL; every row as a dict. ``params`` become named parameters (@name)."""
        body: dict[str, Any] = {"query": sql, "useLegacySql": False, "location": LOCATION, "timeoutMs": 30000}
        if params:
            body["parameterMode"] = "NAMED"
            body["queryParameters"] = [_param(k, v) for k, v in params.items()]
        resp = (await telemetry._send(self.client, "POST", self._url("queries"), json=body)).json()
        job_id = resp.get("jobReference", {}).get("jobId")
        while not resp.get("jobComplete"):
            await asyncio.sleep(POLL_S)
            resp = await self._results(job_id, None)
        rows = rows_of(resp)
        while token := resp.get("pageToken"):
            resp = await self._results(job_id, token)
            rows += rows_of(resp)
        return rows

    async def _results(self, job_id: str, token: str | None) -> dict[str, Any]:
        params = {"location": LOCATION, "timeoutMs": 30000, **({"pageToken": token} if token else {})}
        return (await telemetry._send(self.client, "GET", self._url(f"queries/{job_id}"), params=params)).json()

    async def load(self, table: str, rows: Sequence[dict[str, Any]], schema: list[dict[str, str]]) -> None:
        """Replace ``table`` (created if needed) with ``rows`` through a load job."""
        config = {
            "configuration": {
                "load": {
                    "destinationTable": {"projectId": telemetry._project(), "datasetId": DATASET, "tableId": table},
                    "sourceFormat": "NEWLINE_DELIMITED_JSON",
                    "writeDisposition": "WRITE_TRUNCATE",
                    "createDisposition": "CREATE_IF_NEEDED",
                    "schema": {"fields": schema},
                }
            },
            "jobReference": {"jobId": f"sentinel_load_{uuid.uuid4().hex}", "location": LOCATION},
        }
        boundary = f"sentinel{uuid.uuid4().hex}"
        body = (
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(config)}\r\n"
                f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n"
            ).encode()
            + ndjson(rows)
            + f"\r\n--{boundary}--\r\n".encode()
        )
        resp = await telemetry._send(
            self.client,
            "POST",
            self._url("jobs", UPLOAD),
            params={"uploadType": "multipart"},
            content=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        await self.wait(resp.json())

    async def wait(self, job: dict[str, Any]) -> dict[str, Any]:
        """Poll a job until it is done; raise with BigQuery's message if it failed."""
        ref = job.get("jobReference", {})
        waited = 0.0
        while job.get("status", {}).get("state") != "DONE":
            if waited > JOB_TIMEOUT_S:
                raise TimeoutError(f"BigQuery job {ref.get('jobId')} not done after {JOB_TIMEOUT_S:.0f} s")
            await asyncio.sleep(POLL_S)
            waited += POLL_S
            url = self._url(f"jobs/{ref['jobId']}")
            job = (await telemetry._send(self.client, "GET", url, params={"location": LOCATION})).json()
        if error := job.get("status", {}).get("errorResult"):
            raise RuntimeError(f"BigQuery job {ref.get('jobId')} failed: {error.get('message')}")
        return job

    async def drop(self, table: str) -> None:
        resp = await self.client.delete(self._url(f"datasets/{DATASET}/tables/{table}"))
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    async def merge(
        self,
        table: str,
        rows: Sequence[dict[str, Any]],
        schema: list[dict[str, str]],
        keys: Sequence[str],
        update: bool = False,
    ) -> int:
        """Insert ``rows`` into ``table`` unless a row with the same ``keys`` is there; with ``update``, overwrite
        that row instead. Returns the number of rows sent."""
        if not rows:
            return 0
        scratch = f"_load_{table}_{uuid.uuid4().hex[:12]}"
        await self.load(scratch, rows, schema)
        try:
            await self.query(merge_sql(table, scratch, [f["name"] for f in schema], keys, update))
        finally:
            await self.drop(scratch)
        return len(rows)


def merge_sql(table: str, scratch: str, columns: Sequence[str], keys: Sequence[str], update: bool) -> str:
    """MERGE of ``scratch`` into ``table`` on ``keys``. Every name comes from code (schemas, table names)."""
    on = " AND ".join(f"T.{k} = S.{k}" for k in keys)
    sql = f"MERGE {table_ref(table)} T USING {table_ref(scratch)} S ON {on}\n"
    if update:
        sets = ", ".join(f"{c} = S.{c}" for c in columns if c not in keys)
        sql += f"WHEN MATCHED THEN UPDATE SET {sets}\n"
    values = ", ".join("S." + c for c in columns)
    insert = f"WHEN NOT MATCHED THEN INSERT ({', '.join(columns)}) VALUES ({values})"  # noqa: S608 - names from code
    return sql + insert


def _param(name: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        kind, text = "BOOL", str(value).lower()
    elif isinstance(value, int):
        kind, text = "INT64", str(value)
    elif isinstance(value, float):
        kind, text = "FLOAT64", repr(value)
    elif isinstance(value, datetime):
        kind, text = "TIMESTAMP", value.isoformat()
    else:
        kind, text = "STRING", str(value)
    return {"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": text}}
