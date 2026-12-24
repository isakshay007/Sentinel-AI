"""Spark job: logs → Drain3 templates → feature tables (P4-T2).

    spark-submit --py-files dist/log_features_deps.zip ml/spark/log_features.py \\
        --hdfs data/loghub/HDFS_v1/HDFS.log --hdfs-labels data/loghub/HDFS_v1/preprocessed/anomaly_label.csv \\
        [--demo-logs bigquery|<file.jsonl>] --out data/features [--bq-project p --bq-dataset sentinel_ml]

Two inputs, mined separately (different systems, different templates):
- **LogHub HDFS** (11 M lines, labelled per block): per-block template counts and the block's label, the
  classic log anomaly detection benchmark for the template features.
- **The OpenTelemetry Demo's container logs** (the Cloud Logging sink's ``stdout``/``stderr`` tables, or a JSONL
  file with ts, service, severity, message): per service, minute and template, the line count; the classifier's
  log features and the log clusters' input.

Mining is distributed in three steps (ml/logs.py): each partition mines templates, the driver merges them, and
every line is matched against the merged set. Outputs (Parquet under --out; BigQuery tables when --bq-dataset is
given): ``log_templates``, ``hdfs_blocks``, ``log_minutes``.

Runs locally (``local[*]``) and on Dataproc Serverless (``ml/spark/submit.sh``).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql import types as T

from ml import logs

# The sink writes one table per log name: container stdout/stderr, and `otel_demo` for the application logs the
# OTel collector exports (their schemas differ, so each is read through TO_JSON_STRING).
DEMO_LOG_TABLES = ("std*", "otel_demo*")
NOT_SERVICES = ("opentelemetry-collector", "otel-collector")
_DEMO_SELECT = """
SELECT
  timestamp AS ts,
  JSON_VALUE(TO_JSON_STRING(t), '$.resource.labels.container_name') AS service,
  severity,
  COALESCE(
    JSON_VALUE(TO_JSON_STRING(t), '$.textPayload'),
    JSON_VALUE(TO_JSON_STRING(t), '$.jsonPayload.message'),
    JSON_VALUE(TO_JSON_STRING(t), '$.jsonPayload.msg'),
    JSON_QUERY(TO_JSON_STRING(t), '$.jsonPayload')
  ) AS message
FROM `{project}.{dataset}.{table}` AS t
"""


def demo_logs_sql(project: str, dataset: str) -> str:
    return "UNION ALL".join(_DEMO_SELECT.format(project=project, dataset=dataset, table=t) for t in DEMO_LOG_TABLES)


TEMPLATE_SCHEMA = T.StructType(
    [
        T.StructField("template_id", T.StringType()),
        T.StructField("template", T.StringType()),
        T.StructField("source", T.StringType()),
        T.StructField("lines", T.LongType()),
    ]
)


# --- the three mining steps, on any RDD of strings ------------------------------------------------------


def _mine_partition(contents: Iterable[str]) -> Iterator[tuple[str, int]]:
    yield from logs.mine(contents).items()


def templates_of(contents_rdd: Any) -> logs.Matcher:
    """Mine each partition, merge on the driver; a Matcher over the merged templates."""
    partials = contents_rdd.mapPartitions(_mine_partition).collect()
    return logs.Matcher(list(logs.merge(partials)))


def _matcher_partition(templates: list[str]) -> Any:
    def run(rows: Iterable[Any]) -> Iterator[Any]:
        matcher = logs.Matcher(templates)  # one per partition; Drain3 objects are not shared between processes
        for key, content in rows:
            yield key, matcher.match(content)

    return run


def match_all(spark: SparkSession, keyed_contents: Any, matcher: logs.Matcher) -> Any:
    """(key, content) → (key, template_id) for every line."""
    templates = spark.sparkContext.broadcast(list(matcher.templates))
    return keyed_contents.mapPartitions(lambda rows: _matcher_partition(templates.value)(rows))


def template_frame(spark: SparkSession, matcher: logs.Matcher, counts: dict[str, int], source: str) -> DataFrame:
    rows = [(tid, text, source, int(counts.get(tid, 0))) for tid, text in matcher.final_templates().items()]
    return spark.createDataFrame(rows, TEMPLATE_SCHEMA)


# --- LogHub HDFS ------------------------------------------------------------------------------------------


def hdfs(spark: SparkSession, path: str, labels_path: str | None) -> tuple[DataFrame, DataFrame]:
    parsed = spark.sparkContext.textFile(path).flatMap(lambda line: [p] if (p := logs.parse_hdfs(line)) else [])
    contents = parsed.map(lambda p: p["content"])
    matcher = templates_of(contents)
    # one (block, content) per block the line mentions; lines without a block are not part of any trace
    keyed = parsed.flatMap(lambda p: [(b, p["content"]) for b in p["blocks"]])
    matched = match_all(spark, keyed, matcher).filter(lambda kv: kv[1] is not None)
    counts = dict(matched.map(lambda kv: (kv[1], 1)).reduceByKey(lambda a, b: a + b).collect())
    per_block = matched.map(lambda kv: ((kv[0], kv[1]), 1)).reduceByKey(lambda a, b: a + b)
    events = per_block.map(lambda kv: (kv[0][0], (kv[0][1], kv[1]))).groupByKey()
    block_schema = T.StructType(
        [
            T.StructField("block_id", T.StringType()),
            T.StructField(
                "events",
                T.ArrayType(
                    T.StructType([T.StructField("template_id", T.StringType()), T.StructField("n", T.LongType())])
                ),
            ),
            T.StructField("lines", T.LongType()),
        ]
    )
    blocks = spark.createDataFrame(
        events.map(lambda kv: (kv[0], sorted(kv[1]), sum(n for _, n in kv[1]))), block_schema
    )
    if labels_path:
        labels = (
            spark.read.option("header", True)
            .csv(labels_path)
            .select(F.col("BlockId").alias("block_id"), (F.col("Label") == "Anomaly").alias("anomaly"))
        )
        blocks = blocks.join(labels, "block_id", "left")
    else:
        blocks = blocks.withColumn("anomaly", F.lit(None).cast("boolean"))
    return template_frame(spark, matcher, counts, "hdfs"), blocks


# --- the demo's own logs ----------------------------------------------------------------------------------


def demo_lines(spark: SparkSession, source: str, project: str | None, dataset: str | None) -> DataFrame | None:
    """ts, service, severity, message; None when there are none yet (no window since the sink exists)."""
    if source == "bigquery":
        if not project or not dataset:
            raise SystemExit("--demo-logs bigquery needs --bq-project and --bq-dataset")
        try:
            return (
                spark.read.format("bigquery")
                .option("viewsEnabled", "true")
                .option("materializationDataset", dataset)
                .option("query", demo_logs_sql(project, dataset))
                .load()
            )
        except Exception as exc:  # the sink creates stdout/stderr with the first log line
            if "does not match any table" in str(exc) or "Not found" in str(exc):
                return None
            raise
    return spark.read.json(source).select(
        F.to_timestamp("ts").alias("ts"), "service", "severity", F.col("message").cast("string")
    )


def demo(spark: SparkSession, lines: DataFrame) -> tuple[DataFrame, DataFrame]:
    lines = lines.where(F.col("message").isNotNull() & F.col("service").isNotNull())
    # init containers and the collector's own lines are not a service's behaviour
    lines = lines.where(~F.col("service").startswith("wait-for-") & ~F.col("service").isin(*NOT_SERVICES))
    rdd = lines.select("ts", "service", "severity", "message").rdd.map(tuple)
    matcher = templates_of(rdd.map(lambda r: r[3]))
    keyed = rdd.map(lambda r: ((r[1], _minute(r[0]), _sev(r[2])), r[3]))
    matched = match_all(spark, keyed, matcher)
    counts = dict(
        matched.filter(lambda kv: kv[1] is not None)
        .map(lambda kv: (kv[1], 1))
        .reduceByKey(lambda a, b: a + b)
        .collect()
    )
    minute_schema = T.StructType(
        [
            T.StructField("service", T.StringType()),
            T.StructField("ts", T.TimestampType()),
            T.StructField("severity", T.StringType()),
            T.StructField("template_id", T.StringType()),
            T.StructField("n", T.LongType()),
        ]
    )
    per_minute = matched.map(lambda kv: ((*kv[0], kv[1] or "unmatched"), 1)).reduceByKey(lambda a, b: a + b)
    minutes = spark.createDataFrame(per_minute.map(lambda kv: (*kv[0], kv[1])), minute_schema)
    return template_frame(spark, matcher, counts, "demo"), minutes


def _minute(ts: Any) -> datetime:
    t = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(UTC).replace(second=0, microsecond=0, tzinfo=None)


def _sev(severity: Any) -> str:
    s = str(severity or "DEFAULT").upper()
    return "WARNING" if s == "WARN" else s


# --- outputs ----------------------------------------------------------------------------------------------


def write(frames: dict[str, DataFrame], out: str, project: str | None, dataset: str | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, frame in frames.items():
        frame = frame.cache()
        counts[name] = frame.count()
        frame.write.mode("overwrite").parquet(f"{out.rstrip('/')}/{name}")
        if dataset:
            (
                frame.write.format("bigquery")
                .option("table", f"{project}.{dataset}.{name}")
                .option("writeMethod", "direct")
                .mode("overwrite")
                .save()
            )
    return counts


def run(args: argparse.Namespace, spark: SparkSession) -> dict[str, int]:
    templates: list[DataFrame] = []
    frames: dict[str, DataFrame] = {}
    if args.hdfs:
        t, blocks = hdfs(spark, args.hdfs, args.hdfs_labels)
        templates.append(t)
        frames["hdfs_blocks"] = blocks
    if args.demo_logs:
        lines = demo_lines(spark, args.demo_logs, args.bq_project, args.bq_dataset)
        if lines is not None:
            t, minutes = demo(spark, lines)
            templates.append(t)
            frames["log_minutes"] = minutes
    if templates:
        all_templates = templates[0]
        for t in templates[1:]:
            all_templates = all_templates.unionByName(t)
        frames["log_templates"] = all_templates
    return write(frames, args.out, args.bq_project, args.bq_dataset)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Logs → Drain3 templates → feature tables")
    p.add_argument("--hdfs", help="LogHub HDFS.log (local path or gs://)")
    p.add_argument("--hdfs-labels", help="LogHub anomaly_label.csv")
    p.add_argument("--demo-logs", help="'bigquery' (the sink's tables) or a JSONL file")
    p.add_argument("--out", required=True, help="output directory (local or gs://)")
    p.add_argument("--bq-project")
    p.add_argument("--bq-dataset", help="also write the tables to this BigQuery dataset")
    return p


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    spark = SparkSession.builder.appName("sentinel-log-features").getOrCreate()
    counts = run(args, spark)
    print(json.dumps({"rows": counts, "templates_per_source": _per_source(spark, args.out)}))
    spark.stop()


def _per_source(spark: SparkSession, out: str) -> dict[str, int]:
    try:
        rows = spark.read.parquet(f"{out.rstrip('/')}/log_templates").groupBy("source").count().collect()
    except Exception:
        return {}
    return dict(Counter({r["source"]: r["count"] for r in rows}))


if __name__ == "__main__":
    main()
