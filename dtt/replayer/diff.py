"""Structural diff between two traces, matched by sequence number."""
from __future__ import annotations

import difflib
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from dtt.recorder.trace import TraceReader, canonical_json, record_key

CLASSIFICATIONS = ("missing", "extra", "value_changed", "kind_changed")


@dataclass
class TraceDiff:
    """Result of comparing two record streams."""

    identical: bool
    differences: list[dict[str, Any]] = field(default_factory=list)
    first_divergence: int | None = None
    left_count: int = 0
    right_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "differences": self.differences,
            "first_divergence": self.first_divergence,
            "left_count": self.left_count,
            "right_count": self.right_count,
        }


def _by_seq(records: Iterable[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {int(record["seq"]): record for record in records}


def _first_divergence(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> int | None:
    left_keys = [record_key(record) for record in left]
    right_keys = [record_key(record) for record in right]
    matcher = difflib.SequenceMatcher(a=left_keys, b=right_keys, autojunk=False)
    for tag, left_start, _left_end, right_start, _right_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if left_start < len(left):
            return int(left[left_start]["seq"])
        if right_start < len(right):
            return int(right[right_start]["seq"])
    return None


def diff_records(left: Iterable[dict[str, Any]], right: Iterable[dict[str, Any]]) -> TraceDiff:
    """Classify differences by seq: missing, extra, kind_changed, value_changed."""
    left_list = list(left)
    right_list = list(right)
    left_by_seq = _by_seq(left_list)
    right_by_seq = _by_seq(right_list)
    differences: list[dict[str, Any]] = []
    for seq in sorted(set(left_by_seq) | set(right_by_seq)):
        left_record = left_by_seq.get(seq)
        right_record = right_by_seq.get(seq)
        if left_record is None:
            differences.append({"seq": seq, "classification": "extra", "left": None, "right": right_record})
            continue
        if right_record is None:
            differences.append({"seq": seq, "classification": "missing", "left": left_record, "right": None})
            continue
        if left_record.get("kind") != right_record.get("kind") or left_record.get("name") != right_record.get("name"):
            differences.append(
                {"seq": seq, "classification": "kind_changed", "left": left_record, "right": right_record}
            )
            continue
        if left_record.get("args_digest") != right_record.get("args_digest") or canonical_json(
            left_record.get("result")
        ) != canonical_json(right_record.get("result")):
            differences.append(
                {"seq": seq, "classification": "value_changed", "left": left_record, "right": right_record}
            )
    return TraceDiff(
        identical=not differences,
        differences=differences,
        first_divergence=_first_divergence(left_list, right_list),
        left_count=len(left_list),
        right_count=len(right_list),
    )


def diff_traces(left_path: Any, right_path: Any) -> TraceDiff:
    """Load two trace files and compare their record streams."""
    return diff_records(TraceReader(left_path).records, TraceReader(right_path).records)
