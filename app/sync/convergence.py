"""PURE detection of settings a follower accepts but never reports back as written."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from app.sync.result import ChangeAction, Domain, DriftItem

MAX_IDENTICAL_WRITES = 3


@dataclass(frozen=True)
class WriteCount:
    """Runs in a row that wrote one primary value without the follower matching it."""

    primary_hash: str
    follower_hash: str
    writes: int
    held: bool = False


@dataclass
class ConvergenceResult:
    kept: list[ChangeAction] = field(default_factory=list)
    held: list[ChangeAction] = field(default_factory=list)
    stuck: list[str] = field(default_factory=list)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def _hashes(action: ChangeAction, drift: Iterable[DriftItem]) -> dict[str, tuple[str, str]]:
    """Map each setting an action writes to hashes of its (primary, follower) values."""
    item = next(d for d in drift if d.domain == action.domain and d.target == action.target)
    if action.domain == Domain.DNS_SETTINGS:
        # Fields are independent, so one that never matches must not stop the others.
        return {
            f"{action.domain.value}/{name}": (
                _hash(item.primary_value[name]),
                _hash(item.follower_value[name]),
            )
            for name in action.detail
        }
    name = action.domain.value
    if action.target != name:
        name = f"{name}/{action.target}"
    return {name: (_hash(item.primary_value), _hash(item.follower_value))}


def _is_stuck(seen: WriteCount | None, primary_hash: str, follower_hash: str) -> bool:
    if seen is None or seen.primary_hash != primary_hash or seen.writes < MAX_IDENTICAL_WRITES:
        return False
    # Once held, a new follower value is a separate edit, which should be corrected.
    return not seen.held or seen.follower_hash == follower_hash


def split_stuck(
    actions: list[ChangeAction], drift: list[DriftItem], counts: dict[str, WriteCount]
) -> ConvergenceResult:
    """Hold settings already written MAX_IDENTICAL_WRITES runs in a row to no effect."""
    result = ConvergenceResult()
    for action in actions:
        stuck = [
            name
            for name, hashes in _hashes(action, drift).items()
            if _is_stuck(counts.get(name), *hashes)
        ]
        result.stuck += stuck
        if not stuck:
            result.kept.append(action)
        elif action.domain == Domain.DNS_SETTINGS:
            fields = {name.partition("/")[2] for name in stuck}
            held = {k: v for k, v in action.detail.items() if k in fields}
            kept = {k: v for k, v in action.detail.items() if k not in fields}
            result.held.append(replace(action, detail=held))
            if kept:
                result.kept.append(replace(action, detail=kept))
        else:
            result.held.append(action)
    return result


def next_counts(
    counts: dict[str, WriteCount],
    drift: list[DriftItem],
    *,
    written: list[ChangeAction],
    unwritten: list[ChangeAction],
    stuck: list[str],
) -> dict[str, WriteCount]:
    """Counts to carry forward. Settings absent from this run's diff matched, so they drop out."""
    updated: dict[str, WriteCount] = {}
    for action in unwritten:
        for name, (_, follower_hash) in _hashes(action, drift).items():
            if name in stuck:
                updated[name] = replace(counts[name], follower_hash=follower_hash, held=True)
            elif name in counts:  # failed or guarded: neither a success nor a match
                updated[name] = counts[name]
    for action in written:
        for name, (primary_hash, follower_hash) in _hashes(action, drift).items():
            seen = counts.get(name)
            repeat = seen is not None and seen.primary_hash == primary_hash and not seen.held
            writes = seen.writes + 1 if seen is not None and repeat else 1
            updated[name] = WriteCount(primary_hash, follower_hash, writes)
    return updated
