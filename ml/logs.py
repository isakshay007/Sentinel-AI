"""Log lines → Drain3 templates, without Spark (P4-T2). ``ml/spark/log_features.py`` runs these functions per
partition; tests run them directly.

Drain is sequential: it learns templates one line at a time. To spread it over a cluster, each partition mines
its own templates, the driver merges the partitions' templates with a second Drain pass, and every line is then
matched (no learning) against the merged set. Template ids are a hash of the template text, so the same template
has the same id in every run and in the backend.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from drain3 import TemplateMiner
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

# Variable parts replaced before mining, most specific first. Drain also turns numeric tokens into <*>.
MASKS: tuple[tuple[str, str], ...] = (
    (r"blk_-?\d+(\s+blk_-?\d+)*", "BLK"),  # a list of blocks is one parameter
    (r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "UUID"),
    (r"/?\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(:\d+)?", "IP"),
    (r"\b[0-9a-f]{16,}\b", "HEX"),
    (r"(?<![\w.])-?\d+(\.\d+)?(ms|s|m|h|%|KB|MB|GB|B)?(?![\w.])", "NUM"),
)
SIM_TH = 0.5
DEPTH = 4

# HDFS (LogHub): "081109 203615 148 INFO dfs.DataNode$PacketResponder: PacketResponder 1 for block blk_38 terminating"
HDFS_LINE = re.compile(
    r"^(?P<date>\d{6}) (?P<time>\d{6}) (?P<pid>\d+) (?P<level>\w+) (?P<component>[^:]+): (?P<content>.*)$"
)
BLOCK = re.compile(r"blk_-?\d+")


def config() -> TemplateMinerConfig:
    c = TemplateMinerConfig()
    c.drain_sim_th = SIM_TH
    c.drain_depth = DEPTH
    c.masking_instructions = [MaskingInstruction(p, m) for p, m in MASKS]
    c.parametrize_numeric_tokens = True
    c.profiling_enabled = False
    return c


def miner() -> TemplateMiner:
    """A Drain3 miner with no persistence (its state is never loaded from a file: drain3 uses jsonpickle)."""
    return TemplateMiner(persistence_handler=None, config=config())


def template_id(template: str) -> str:
    return hashlib.sha1(template.encode()).hexdigest()[:12]  # noqa: S324 - an id, not a security hash


def mine(contents: Iterable[str]) -> Counter[str]:
    """Templates of these lines, with how many lines each covered."""
    m = miner()
    for line in contents:
        m.add_log_message(line)
    return Counter({c.get_template(): c.size for c in m.drain.clusters})


def merge(partials: Iterable[tuple[str, int]]) -> dict[str, int]:
    """Merge templates mined on separate partitions into one set, keeping line counts."""
    m = miner()
    counts: Counter[int] = Counter()
    for template, n in sorted(partials):  # sorted: the same partials give the same templates
        result = m.add_log_message(template)
        counts[result["cluster_id"]] += n
    return {c.get_template(): counts[c.cluster_id] for c in m.drain.clusters}


@dataclass
class Matcher:
    """Matches lines against a fixed set of templates (no learning)."""

    templates: list[str]

    def __post_init__(self) -> None:
        self._miner = miner()
        for t in self.templates:
            self._miner.add_log_message(t)
        # after every add: a later template can generalize an earlier cluster's text
        self._ids = {c.cluster_id: template_id(c.get_template()) for c in self._miner.drain.clusters}

    def match(self, content: str) -> str | None:
        cluster = self._miner.match(content, full_search_strategy="fallback")
        return self._ids.get(cluster.cluster_id) if cluster is not None else None

    def final_templates(self) -> dict[str, str]:
        """id -> template text, after merging templates that Drain considers the same."""
        return {self._ids[c.cluster_id]: c.get_template() for c in self._miner.drain.clusters}


def parse_hdfs(line: str) -> dict[str, Any] | None:
    m = HDFS_LINE.match(line.rstrip("\n"))
    if not m:
        return None
    out: dict[str, Any] = m.groupdict()
    out["blocks"] = sorted(set(BLOCK.findall(out["content"])))
    return out


def contents(lines: Iterable[str]) -> Iterator[str]:
    for line in lines:
        parsed = parse_hdfs(line)
        if parsed:
            yield parsed["content"]


def grouping_accuracy(predicted: list[str | None], truth: list[str]) -> float:
    """LogHub's parsing metric: a line counts as correct when the set of lines sharing its predicted template is
    exactly the set sharing its true template."""
    by_pred: dict[str | None, set[int]] = {}
    by_true: dict[str, set[int]] = {}
    for i, (p, t) in enumerate(zip(predicted, truth, strict=True)):
        by_pred.setdefault(p, set()).add(i)
        by_true.setdefault(t, set()).add(i)
    correct = sum(1 for i, (p, t) in enumerate(zip(predicted, truth, strict=True)) if by_pred[p] == by_true[t])
    return correct / len(truth) if truth else 0.0
