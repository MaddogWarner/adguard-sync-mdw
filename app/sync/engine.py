from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from dataclasses import dataclass

from app.adguard.client import AdGuardClient
from app.adguard.models import (
    BlockedServices,
    HostSnapshot,
    QuerylogConfig,
    UpstreamDnsConfig,
)
from app.config import AppConfig
from app.notify import Alert, Notifier
from app.storage import Storage, utc_now
from app.sync.convergence import MAX_IDENTICAL_WRITES, next_counts, split_stuck
from app.sync.differ import blocking_schedule, diff_host
from app.sync.guard import GuardResult, check_actions
from app.sync.result import ChangeAction, Domain, DriftItem, Op

logger = logging.getLogger(__name__)

MAX_CONCURRENT_FOLLOWERS = 3
OUTCOME_SUCCESS = "success"
OUTCOME_FAILED = "failed"
OUTCOME_DRY_RUN = "skipped(dry_run)"
OUTCOME_PRUNE_GUARD = "skipped(prune_guard)"
OUTCOME_NOT_CONVERGING = "skipped(not_converging)"
OUTCOME_PRIMARY_SUSPECT = "skipped(primary_suspect)"
# Statuses that end each problem status. A setting that never matched only counts as
# recovered once it matches: "drift_corrected" just means it is being written again.
RECOVERED_BY = {
    "partial": {"in_sync", "drift_corrected", "drift_detected"},
    "primary_suspect": {"in_sync", "drift_corrected"},
    "not_converging": {"in_sync"},
}
LOCAL_ZONE_WARNING = (
    'warning: the primary\'s blocked services schedule uses the "Local" time zone, which can '
    "mean different hours on each server; set a named time zone on the primary"
)


@dataclass
class FollowerPlan:
    """What a run would change on one follower, worked out before anything is written."""

    follower: str
    started_at: str
    previous_status: str | None
    snapshot: HostSnapshot
    actions: list[ChangeAction]
    drift: list[DriftItem]
    guard: GuardResult
    warnings: list[str]


class SyncEngine:
    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        clients: dict[str, AdGuardClient],
        notifier: Notifier | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.clients = clients
        self.notifier = notifier
        self._local_zone_logged = False

    async def run_once(self) -> list[int]:
        primary = await self.clients[self.config.primary.name].snapshot()
        await self._record_host_health(primary, role="primary", url=self.config.primary.url)
        if not primary.reachable:
            return [
                self.storage.record_run(
                    follower=follower.name,
                    status="failed",
                    error="primary unreachable",
                )
                for follower in self.config.followers
            ]

        # Followers are independent, so handle a few at a time; gather keeps config order.
        limit = asyncio.Semaphore(MAX_CONCURRENT_FOLLOWERS)
        self._log_local_time_zone(primary)

        async def guarded(name: str, step: Awaitable[FollowerPlan | int]) -> FollowerPlan | int:
            async with limit:
                previous = self.storage.latest_run_status(name)
                try:
                    return await step
                except Exception as exc:  # noqa: BLE001
                    logger.exception("sync_follower_failed", extra={"follower": name})
                    run_id = self.storage.record_run(follower=name, status="failed", error=str(exc))
                    await self._alert_run(name, previous, "failed", str(exc))
                    return run_id

        # Check every follower before writing to any: one may reveal that the primary is
        # suspect, and then none of them should receive its configuration.
        names = [follower.name for follower in self.config.followers]
        planned = await asyncio.gather(
            *(guarded(name, self._plan_follower(primary, name)) for name in names)
        )
        plans = [plan for plan in planned if isinstance(plan, FollowerPlan)]
        suspect = self._suspect_reason(plans)
        if suspect and not self.config.dry_run:
            await self._alert_suspect(plans, suspect)

        async def finish(plan: FollowerPlan | int) -> int:
            if isinstance(plan, int):  # already recorded as failed
                return plan
            if suspect:
                return await self._record_suspect(plan, suspect)
            return await self._sync_follower(plan)

        results = await asyncio.gather(
            *(guarded(name, finish(plan)) for name, plan in zip(names, planned, strict=True))
        )
        return [run_id for run_id in results if isinstance(run_id, int)]

    async def _plan_follower(
        self, primary_snapshot: HostSnapshot, follower_name: str
    ) -> FollowerPlan | int:
        """Read a follower and work out its changes. Returns a run id if it is unreachable."""
        started_at = utc_now()
        previous_status = self.storage.latest_run_status(follower_name)
        follower_snapshot = await self.clients[follower_name].snapshot()
        follower_config = next(
            follower for follower in self.config.followers if follower.name == follower_name
        )
        await self._record_host_health(
            follower_snapshot,
            role="follower",
            url=follower_config.url,
        )
        if not follower_snapshot.reachable:
            return self.storage.record_run(
                follower=follower_name,
                status="failed",
                started_at=started_at,
                error="follower unreachable",
            )

        results = diff_host(primary_snapshot, follower_snapshot, self.config.scope)
        actions = [action for result in results for action in result.actions]
        return FollowerPlan(
            follower=follower_name,
            started_at=started_at,
            previous_status=previous_status,
            snapshot=follower_snapshot,
            actions=actions,
            drift=[item for result in results for item in result.drift],
            guard=check_actions(actions, follower_snapshot, self.config.max_prune_percent),
            warnings=[LOCAL_ZONE_WARNING] if self._uses_local_hours(primary_snapshot) else [],
        )

    async def _sync_follower(self, plan: FollowerPlan) -> int:
        actions = plan.guard.kept
        outcomes: list[tuple[ChangeAction, str]] = [
            (action, OUTCOME_PRUNE_GUARD) for action in plan.guard.blocked
        ]
        failures: list[str] = []
        stuck_errors: list[str] = []
        if self.config.dry_run:
            outcomes += [(action, OUTCOME_DRY_RUN) for action in actions]
        else:
            counts = self.storage.write_counts(plan.follower)
            converged = split_stuck(actions, plan.drift, counts)
            actions = converged.kept
            applied: list[tuple[ChangeAction, str]] = []
            if actions:
                applied, failures = await self._apply_actions(plan.follower, actions)
            outcomes += [(action, OUTCOME_NOT_CONVERGING) for action in converged.held]
            outcomes += applied
            self.storage.replace_write_counts(
                plan.follower,
                next_counts(
                    counts,
                    plan.drift,
                    written=[a for a, outcome in outcomes if outcome == OUTCOME_SUCCESS],
                    unwritten=[a for a, outcome in outcomes if outcome != OUTCOME_SUCCESS],
                    stuck=converged.stuck,
                ),
            )
            stuck_errors = [
                f"not converging: {name} was written {MAX_IDENTICAL_WRITES} times but "
                f"{plan.follower} still reports a different value; not writing it again until "
                "either value changes"
                for name in converged.stuck
            ]
            new = [
                message
                for name, message in zip(converged.stuck, stuck_errors, strict=True)
                if not counts[name].held
            ]
            if new:
                await self._alert(Alert("not_converging", plan.follower, "; ".join(new), "problem"))

        status = self._status(actions, plan.drift)
        if not self.config.dry_run:
            if failures or plan.guard.errors:
                status = "partial"
            elif stuck_errors:
                status = "not_converging"
        errors = [*plan.guard.errors, *failures, *stuck_errors, *plan.warnings]
        run_id = self._record_plan(plan, status, outcomes, errors)
        await self._alert_run(
            plan.follower, plan.previous_status, status, "; ".join(errors) or None
        )
        if actions and not self.config.dry_run:
            self.storage.record_snapshot(
                run_id,
                plan.follower,
                plan.snapshot.model_dump(exclude={"host", "reachable", "error"}),
            )
        return run_id

    def _record_plan(
        self,
        plan: FollowerPlan,
        status: str,
        outcomes: list[tuple[ChangeAction, str]],
        errors: list[str],
    ) -> int:
        counts = self._counts(
            [a for a, outcome in outcomes if outcome in (OUTCOME_SUCCESS, OUTCOME_DRY_RUN)]
        )
        run_id = self.storage.record_run(
            follower=plan.follower,
            status=status,
            started_at=plan.started_at,
            added=counts["added"],
            updated=counts["updated"],
            removed=counts["removed"],
            error="; ".join(errors) or None,
        )
        for outcome in dict.fromkeys(outcome for _, outcome in outcomes):
            self.storage.record_changes(
                run_id,
                [action for action, result in outcomes if result == outcome],
                outcome=outcome,
            )
        self.storage.record_drift(run_id, plan.follower, plan.drift)
        return run_id

    def _suspect_reason(self, plans: list[FollowerPlan]) -> str | None:
        found = [
            f"{plan.follower} ({', '.join(plan.guard.shrinking)})"
            for plan in plans
            if plan.guard.suspect
        ]
        if not found:
            return None
        return (
            f"primary suspect: nothing written to any follower, because several areas would "
            f"lose more than {self.config.max_prune_percent}% of their entries on "
            f"{', '.join(found)}"
        )

    async def _record_suspect(self, plan: FollowerPlan, reason: str) -> int:
        """Record a run that wrote nothing. Write counts are left as they were."""
        if not plan.drift:
            status = "in_sync"
        elif self.config.dry_run:
            status = "drift_detected"
        else:
            status = "primary_suspect"
        outcomes = [(action, OUTCOME_PRIMARY_SUSPECT) for action in plan.actions]
        return self._record_plan(plan, status, outcomes, [reason, *plan.warnings])

    async def _alert_suspect(self, plans: list[FollowerPlan], reason: str) -> None:
        if any(plan.previous_status == "primary_suspect" for plan in plans):
            return
        await self._alert(Alert("primary_suspect", self.config.primary.name, reason, "problem"))

    def _uses_local_hours(self, primary: HostSnapshot) -> bool:
        schedule = blocking_schedule(primary.blocked_services.schedule)
        return (
            self.config.scope.blocked_services.enabled
            and schedule is not None
            and schedule.get("time_zone") == "Local"
        )

    def _log_local_time_zone(self, primary: HostSnapshot) -> None:
        """Log when the condition starts, not on every interval."""
        uses_local = self._uses_local_hours(primary)
        if uses_local and not self._local_zone_logged:
            logger.warning(
                "blocked_services_local_time_zone",
                extra={"host": primary.host, "error": LOCAL_ZONE_WARNING},
            )
        self._local_zone_logged = uses_local

    def _status(self, actions: list[ChangeAction], drift: list[DriftItem]) -> str:
        if not drift:
            return "in_sync"
        if self.config.dry_run:
            return "drift_detected"
        if actions:
            return "drift_corrected"
        return "in_sync"

    def _counts(self, actions: list[ChangeAction]) -> dict[str, int]:
        return {
            "added": sum(1 for action in actions if action.op == Op.ADD),
            "updated": sum(1 for action in actions if action.op in {Op.UPDATE, Op.REPLACE}),
            "removed": sum(1 for action in actions if action.op == Op.REMOVE),
        }

    async def _alert(self, alert: Alert) -> None:
        if self.notifier is not None and self.notifier.enabled:
            await self.notifier.send(alert)

    async def _alert_run(
        self, follower: str, previous: str | None, status: str, error: str | None
    ) -> None:
        """Alert on transitions only, so a persistent problem does not repeat every interval."""
        if status in {"partial", "failed"} and previous != status:
            await self._alert(
                Alert(
                    "sync_problem",
                    follower,
                    f"Sync to {follower} {status}: {error or 'see dashboard'}",
                    "problem",
                )
            )
        elif status in RECOVERED_BY.get(previous or "", set()):
            await self._alert(
                Alert("sync_recovered", follower, f"Sync to {follower} recovered", "recovered")
            )

    async def _record_host_health(self, snapshot: HostSnapshot, *, role: str, url: str) -> None:
        previous = self.storage.host_status(snapshot.host)
        if not snapshot.reachable and previous != "offline":
            await self._alert(
                Alert(
                    "host_down",
                    snapshot.host,
                    f"{role.capitalize()} {snapshot.host} is unreachable: {snapshot.error}",
                    "problem",
                )
            )
        elif snapshot.reachable and previous == "offline":
            await self._alert(
                Alert("host_up", snapshot.host, f"{snapshot.host} is back online", "recovered")
            )
        self.storage.record_host_health(
            name=snapshot.host,
            role=role,
            url=url,
            online=snapshot.reachable,
            error=snapshot.error,
        )

    async def _apply_actions(
        self, follower_name: str, actions: list[ChangeAction]
    ) -> tuple[list[tuple[ChangeAction, str]], list[str]]:
        """Apply every action, continuing past failures. Returns per-action outcomes + errors."""
        client = self.clients[follower_name]
        outcomes: list[tuple[ChangeAction, str]] = []
        failures: list[str] = []
        refresh_blocklists = False
        refresh_allowlists = False
        for action in sorted(actions, key=self._apply_order):
            try:
                await self._apply_one(client, action)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "sync_action_failed",
                    extra={
                        "follower": follower_name,
                        "domain": action.domain.value,
                        "op": action.op.value,
                        "target": action.target,
                        "error": str(exc),
                    },
                )
                outcomes.append((action, OUTCOME_FAILED))
                failures.append(f"{action.domain.value}/{action.op.value} {action.target}: {exc}")
                continue
            outcomes.append((action, OUTCOME_SUCCESS))
            if action.domain == Domain.BLOCKLISTS:
                refresh_blocklists = True
            elif action.domain == Domain.ALLOWLISTS:
                refresh_allowlists = True

        for whitelist, needed in ((False, refresh_blocklists), (True, refresh_allowlists)):
            if not needed:
                continue
            try:
                await client.refresh_filters(whitelist=whitelist)
            except Exception as exc:  # noqa: BLE001
                kind = "allowlists" if whitelist else "blocklists"
                failures.append(f"{kind} refresh: {exc}")
        return outcomes, failures

    async def _apply_one(self, client: AdGuardClient, action: ChangeAction) -> None:
        if action.domain in {Domain.BLOCKLISTS, Domain.ALLOWLISTS}:
            whitelist = action.domain == Domain.ALLOWLISTS
            if action.op == Op.ADD:
                await client.add_filter(
                    action.detail["url"],
                    action.detail.get("name", ""),
                    whitelist=whitelist,
                )
            elif action.op == Op.UPDATE:
                await client.set_filter(
                    action.detail["url"],
                    action.detail.get("name", ""),
                    bool(action.detail.get("enabled", True)),
                    whitelist=whitelist,
                )
            elif action.op == Op.REMOVE:
                await client.remove_filter(action.detail["url"], whitelist=whitelist)
        elif action.domain == Domain.FILTER_INTERVAL:
            await client.set_filtering_interval(
                int(action.detail["interval"]), enabled=bool(action.detail["enabled"])
            )
        elif action.domain == Domain.USER_RULES:
            await client.set_user_rules(list(action.detail["rules"]))
        elif action.domain == Domain.REWRITES:
            if action.op == Op.ADD:
                await client.add_rewrite(
                    action.detail["domain"], action.detail["answer"], action.detail.get("enabled")
                )
            elif action.op == Op.UPDATE:
                await client.update_rewrite(
                    action.detail["domain"],
                    action.detail["answer"],
                    enabled=bool(action.detail["enabled"]),
                )
            elif action.op == Op.REMOVE:
                await client.delete_rewrite(action.detail["domain"], action.detail["answer"])
        elif action.domain == Domain.UPSTREAM_DNS:
            await client.set_dns_config(UpstreamDnsConfig.model_validate(action.detail))
        elif action.domain == Domain.BLOCKED_SERVICES:
            await client.set_blocked_services(BlockedServices.model_validate(action.detail))
        elif action.domain == Domain.DNS_SETTINGS:
            await client.set_dns_settings(dict(action.detail))
        elif action.domain == Domain.QUERYLOG:
            await client.set_querylog_config(QuerylogConfig.model_validate(action.detail))

    def _apply_order(self, action: ChangeAction) -> int:
        return {Op.REMOVE: 0, Op.UPDATE: 1, Op.REPLACE: 2, Op.ADD: 3}[action.op]
