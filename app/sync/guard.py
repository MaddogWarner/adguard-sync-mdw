"""PURE checks that stop a blank or truncated primary from wiping a populated follower."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from app.adguard.models import HostSnapshot
from app.sync.result import ChangeAction, Domain, Op

# Losses smaller than this never hold an area on their own (small lists are noisy).
PRUNE_GUARD_MIN_REMOVALS = 3
# This many areas shrinking sharply marks the primary as suspect, however small the lists.
SUSPECT_MIN_AREAS = 3


@dataclass
class GuardResult:
    kept: list[ChangeAction] = field(default_factory=list)
    blocked: list[ChangeAction] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Areas losing more than the limit, whatever their size.
    shrinking: list[str] = field(default_factory=list)
    suspect: bool = False


def _replaced_lists(
    action: ChangeAction, follower: HostSnapshot
) -> Iterator[tuple[str, list[str], list[str]]]:
    """Yield (name, follower's current entries, entries after the write) per list replaced."""
    detail = action.detail
    if action.domain == Domain.USER_RULES:
        yield "user_rules", follower.user_rules, detail["rules"]
    elif action.domain == Domain.UPSTREAM_DNS:
        for name in ("upstream_dns", "bootstrap_dns", "fallback_dns"):
            yield name, getattr(follower.upstream, name), detail[name]
    elif action.domain == Domain.BLOCKED_SERVICES:
        yield "blocked_services", follower.blocked_services.ids, detail["ids"]
    elif action.domain == Domain.DNS_SETTINGS and "ratelimit_whitelist" in detail:
        current = follower.dns_settings.ratelimit_whitelist or []
        yield "ratelimit_whitelist", current, detail["ratelimit_whitelist"]
    elif action.domain == Domain.QUERYLOG:
        yield "ignored", follower.querylog.ignored, detail["ignored"]


def check_actions(actions: list[ChangeAction], follower: HostSnapshot, limit: int) -> GuardResult:
    """Hold back changes that would cost the follower too much of its configuration.

    One area over ``limit`` percent is held while the rest sync. Several at once mean the
    primary itself is suspect, and the caller must write nothing. ``limit`` 100 disables both.
    """
    result = GuardResult()
    if limit >= 100:
        result.kept = list(actions)
        return result

    held: set[tuple[Domain, Op]] = set()
    shrinking: set[Domain] = set()

    totals = {
        Domain.BLOCKLISTS: len(follower.blocklists),
        Domain.ALLOWLISTS: len(follower.allowlists),
        Domain.REWRITES: len(follower.rewrites),
    }
    for domain, total in totals.items():
        removals = sum(1 for a in actions if a.domain == domain and a.op == Op.REMOVE)
        if removals * 100 <= limit * total:
            continue
        shrinking.add(domain)
        if removals >= PRUNE_GUARD_MIN_REMOVALS:
            held.add((domain, Op.REMOVE))
            result.errors.append(
                f"prune guard: skipped {removals} {domain.value} removals "
                f"(follower has {total}, limit {limit}%)"
            )

    for action in actions:
        if action.op != Op.REPLACE:
            continue
        for name, current, new in _replaced_lists(action, follower):
            total = len(current)
            wanted = set(new)
            # Entries lost also catches a short list swapped for the factory default.
            if sum(1 for entry in current if entry not in wanted) * 100 > limit * total:
                shrinking.add(action.domain)
            # Holding needs a real drop in size, so swapping one provider for another syncs.
            drop = total - len(new)
            emptied_upstream = name == "upstream_dns" and total > 0 and not new
            if emptied_upstream or (
                drop >= PRUNE_GUARD_MIN_REMOVALS and drop * 100 > limit * total
            ):
                shrinking.add(action.domain)
                held.add((action.domain, action.op))
                label = action.domain.value
                if name != label:
                    label = f"{label} ({name})"
                result.errors.append(
                    f"prune guard: held {label} replacement "
                    f"(follower has {total}, primary would leave {len(new)}, limit {limit}%)"
                )

    result.kept = [a for a in actions if (a.domain, a.op) not in held]
    result.blocked = [a for a in actions if (a.domain, a.op) in held]
    result.shrinking = [domain.value for domain in Domain if domain in shrinking]
    result.suspect = len(shrinking) >= SUSPECT_MIN_AREAS or (len(shrinking) >= 2 and bool(held))
    return result
