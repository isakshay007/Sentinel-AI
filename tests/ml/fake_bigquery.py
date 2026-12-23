"""An in-memory BigQuery REST API, enough for ml/bq.py: load jobs (multipart NDJSON), the MERGE statements
``BigQuery.merge`` writes, SELECT * FROM a table, and table deletes."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

MERGE = re.compile(
    r"MERGE `[^`]+\.(?P<target>\w+)` T USING `[^`]+\.(?P<scratch>\w+)` S ON (?P<on>.+?)\n"
    r"(?P<matched>WHEN MATCHED THEN UPDATE SET .+?\n)?WHEN NOT MATCHED",
    re.S,
)
SELECT = re.compile(r"SELECT \* FROM `[^`]+\.(?P<table>\w+)`")


class FakeBigQuery:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.queries: list[str] = []
        self.loads = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/jobs") and "upload" in path:
            return self._load(request)
        if request.method == "POST" and path.endswith("/queries"):
            return self._query(json.loads(request.content))
        if request.method == "GET" and "/jobs/" in path:
            return httpx.Response(200, json={"jobReference": {"jobId": "j"}, "status": {"state": "DONE"}})
        if request.method == "DELETE" and "/tables/" in path:
            self.tables.pop(path.rsplit("/", 1)[-1], None)
            return httpx.Response(204)
        return httpx.Response(404, json={"error": {"message": f"fake has no {request.method} {path}"}})

    def _load(self, request: httpx.Request) -> httpx.Response:
        self.loads += 1
        body = request.content.decode()
        boundary = request.headers["content-type"].split("boundary=")[1]
        parts = [p for p in body.split(f"--{boundary}") if p.strip() and p.strip() != "--"]
        config = json.loads(parts[0].split("\r\n\r\n", 1)[1])
        data = parts[1].split("\r\n\r\n", 1)[1]
        table = config["configuration"]["load"]["destinationTable"]["tableId"]
        self.tables[table] = [json.loads(line) for line in data.splitlines() if line.strip()]
        return httpx.Response(200, json={"jobReference": config["jobReference"], "status": {"state": "DONE"}})

    def _query(self, body: dict[str, Any]) -> httpx.Response:
        sql = body["query"]
        self.queries.append(sql)
        if m := MERGE.search(sql):
            keys = re.findall(r"T\.(\w+) = S\.\1", m["on"])
            target = self.tables.setdefault(m["target"], [])
            for row in self.tables.get(m["scratch"], []):
                found = next((t for t in target if all(t[k] == row[k] for k in keys)), None)
                if found is None:
                    target.append(dict(row))
                elif m["matched"]:
                    found.update(row)
            return httpx.Response(200, json={"jobComplete": True, "jobReference": {"jobId": "q"}})
        if m := SELECT.search(sql):
            rows = self.tables.get(m["table"], [])
            names = list(rows[0]) if rows else []
            return httpx.Response(
                200,
                json={
                    "jobComplete": True,
                    "jobReference": {"jobId": "q"},
                    "schema": {"fields": [{"name": n, "type": "STRING"} for n in names]},
                    "rows": [{"f": [{"v": None if r[n] is None else str(r[n])} for n in names]} for r in rows],
                },
            )
        return httpx.Response(400, json={"error": {"message": f"fake cannot run {sql[:60]}"}})
