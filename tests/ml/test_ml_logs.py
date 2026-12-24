"""P4-T2: Drain3 template mining (ml/logs.py) and the Spark job (ml/spark/log_features.py) on a local Spark."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

pytest.importorskip("drain3")
from ml import logs

HDFS = [
    "081109 203615 148 INFO dfs.DataNode$PacketResponder: PacketResponder 1 for block blk_38865049064139660 terminating",
    "081109 203807 222 INFO dfs.DataNode$PacketResponder: PacketResponder 0 for block blk_-6952295868487656571 terminating",
    "081109 204005 35 INFO dfs.FSNamesystem: BLOCK* NameSystem.addStoredBlock: blockMap updated: 10.251.73.220:50010 "
    "is added to blk_7128370237687728475 size 67108864",
    "081109 204015 308 INFO dfs.DataNode$PacketResponder: PacketResponder 2 for block blk_8229193803249955061 terminating",
    "081109 204106 329 INFO dfs.DataNode$PacketResponder: PacketResponder 2 for block blk_-6670958622368987959 terminating",
    "081109 204132 26 INFO dfs.FSNamesystem: BLOCK* NameSystem.addStoredBlock: blockMap updated: 10.251.43.115:50010 "
    "is added to blk_3050920587428079149 size 67108864",
    "081109 204324 34 INFO dfs.FSNamesystem: BLOCK* ask 10.250.11.53:50010 to delete blk_-1 blk_-2 blk_-3",
    "081109 204325 34 INFO dfs.FSNamesystem: BLOCK* ask 10.250.11.54:50010 to delete blk_-4",
    "081109 204453 34 WARN dfs.DataNode$DataXceiver: 10.251.30.85:50010:Got exception while serving "
    "blk_-7057732666118938934 to /10.251.30.85:",
]


def test_parse_hdfs_reads_the_fields_and_every_block() -> None:
    p = logs.parse_hdfs(HDFS[6])
    assert p is not None
    assert (p["level"], p["component"]) == ("INFO", "dfs.FSNamesystem")
    assert p["blocks"] == ["blk_-1", "blk_-2", "blk_-3"]
    assert logs.parse_hdfs("not an hdfs line") is None


def test_lines_differing_only_in_variables_share_a_template() -> None:
    contents = list(logs.contents(HDFS))
    templates = logs.mine(contents)
    assert "PacketResponder <NUM> for block <BLK> terminating" in templates
    assert templates["PacketResponder <NUM> for block <BLK> terminating"] == 4
    assert "BLOCK* ask <IP> to delete <BLK>" in templates  # one block or a list: the same template
    assert len(templates) == 4


def test_partitions_merge_into_the_same_templates_as_one_pass() -> None:
    contents = list(logs.contents(HDFS))
    one = set(logs.mine(contents))
    partials = [(t, n) for part in (contents[0::2], contents[1::2]) for t, n in logs.mine(part).items()]
    merged = logs.merge(partials)
    assert set(merged) == one
    assert sum(merged.values()) == len(contents)


def test_matching_gives_stable_ids_and_none_for_the_unknown() -> None:
    contents = list(logs.contents(HDFS))
    m = logs.Matcher(list(logs.mine(contents)))
    a = m.match("PacketResponder 7 for block blk_123 terminating")
    assert a == logs.template_id("PacketResponder <NUM> for block <BLK> terminating")
    assert a == logs.Matcher(list(logs.mine(contents))).match(contents[0])  # same id in another process
    assert m.match("completely different text with nothing in common") is None
    assert set(m.final_templates()) >= {a}


def test_grouping_accuracy_is_lines_whose_groups_match_exactly() -> None:
    assert logs.grouping_accuracy(["a", "a", "b"], ["x", "x", "y"]) == 1.0
    assert logs.grouping_accuracy(["a", "a", "a"], ["x", "x", "y"]) == 0.0
    assert logs.grouping_accuracy(["a", "b", "c"], ["x", "x", "y"]) == pytest.approx(1 / 3)


# --- the Spark job ---------------------------------------------------------------------------------------

needs_spark = pytest.mark.skipif(shutil.which("java") is None, reason="Spark needs Java")


@pytest.fixture(scope="module")
def spark():
    pyspark = pytest.importorskip("pyspark.sql")
    session = (
        pyspark.SparkSession.builder.master("local[2]")
        .appName("test")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.shuffle.partitions", "2")
        .getOrCreate()
    )
    yield session
    session.stop()


@needs_spark
def test_spark_job_writes_block_features_with_labels_and_demo_minutes(spark, tmp_path: Path) -> None:
    from ml.spark import log_features

    (tmp_path / "HDFS.log").write_text("\n".join(HDFS * 3) + "\n")
    (tmp_path / "labels.csv").write_text("BlockId,Label\nblk_38865049064139660,Normal\nblk_-1,Anomaly\n")
    demo = [
        {
            "ts": "2026-12-23T10:00:05Z",
            "service": "payment",
            "severity": "ERROR",
            "message": "charge failed for order 17",
        },
        {
            "ts": "2026-12-23T10:00:40Z",
            "service": "payment",
            "severity": "ERROR",
            "message": "charge failed for order 18",
        },
        {"ts": "2026-12-23T10:01:10Z", "service": "cart", "severity": "INFO", "message": "cart emptied for user 9"},
    ]
    (tmp_path / "demo.jsonl").write_text("".join(json.dumps(d) + "\n" for d in demo))
    out = tmp_path / "out"
    args = log_features.parser().parse_args(
        [
            "--hdfs",
            str(tmp_path / "HDFS.log"),
            "--hdfs-labels",
            str(tmp_path / "labels.csv"),
            "--demo-logs",
            str(tmp_path / "demo.jsonl"),
            "--out",
            str(out),
        ]
    )
    counts = log_features.run(args, spark)
    assert set(counts) == {"hdfs_blocks", "log_minutes", "log_templates"}

    blocks = {r["block_id"]: r for r in spark.read.parquet(str(out / "hdfs_blocks")).collect()}
    assert blocks["blk_-1"]["anomaly"] is True and blocks["blk_38865049064139660"]["anomaly"] is False
    assert blocks["blk_38865049064139660"]["lines"] == 3  # the line appears three times
    templates = spark.read.parquet(str(out / "log_templates")).collect()
    assert {r["source"] for r in templates} == {"hdfs", "demo"}
    by_text = {r["template"]: r for r in templates}
    assert by_text["PacketResponder <NUM> for block <BLK> terminating"]["lines"] == 12

    minutes = spark.read.parquet(str(out / "log_minutes")).collect()
    payment = [r for r in minutes if r["service"] == "payment"]
    assert len(payment) == 1 and payment[0]["n"] == 2 and payment[0]["severity"] == "ERROR"
