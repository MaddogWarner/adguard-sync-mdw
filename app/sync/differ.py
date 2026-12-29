from __future__ import annotations

from typing import Any

from app.adguard.models import (
    DNS_SETTINGS_FIELDS,
    BlockedServices,
    DnsSettings,
    Filter,
    HostSnapshot,
    QuerylogConfig,
    Rewrite,
    UpstreamDnsConfig,
)
from app.config import ScopeConfig
from app.sync.result import ChangeAction, Domain, DomainResult, DriftItem, Op


def _filter_value(item: Filter) -> dict[str, object]:
    return {"url": item.url, "name": item.name, "enabled": item.enabled}


def diff_filters(
    primary: list[Filter],
    follower: list[Filter],
    *,
    whitelist: bool,
    prune: bool,
) -> DomainResult:
    domain = Domain.ALLOWLISTS if whitelist else Domain.BLOCKLISTS
    result = DomainResult(domain)
    primary_by_url = {item.url: item for item in primary}
    follower_by_url = {item.url: item for item in follower}

    for url, primary_item in primary_by_url.items():
        follower_item = follower_by_url.get(url)
        if follower_item is None:
            result.actions.append(
                ChangeAction(
                    domain,
                    Op.ADD,
                    url,
                    {"url": url, "name": primary_item.name, "enabled": primary_item.enabled},
                )
            )
            result.drift.append(
                DriftItem(domain, "missing", url, _filter_value(primary_item), None)
            )
        elif (
            primary_item.name != follower_item.name or primary_item.enabled != follower_item.enabled
        ):
            result.actions.append(
                ChangeAction(
                    domain,
                    Op.UPDATE,
                    url,
                    {"url": url, "name": primary_item.name, "enabled": primary_item.enabled},
                )
            )
            result.drift.append(
                DriftItem(
                    domain,
                    "changed",
                    url,
                    _filter_value(primary_item),
                    _filter_value(follower_item),
                )
            )

    for url, follower_item in follower_by_url.items():
        if url in primary_by_url:
            continue
        result.drift.append(DriftItem(domain, "extra", url, None, _filter_value(follower_item)))
        if prune:
            result.actions.append(ChangeAction(domain, Op.REMOVE, url, {"url": url}))

    return result


def diff_filter_interval(primary: HostSnapshot, follower: HostSnapshot) -> DomainResult:
    """Mirror the filter update interval; the follower's own enabled flag is preserved."""
    result = DomainResult(Domain.FILTER_INTERVAL)
    p, f = primary.filter_interval, follower.filter_interval
    if p is None or f is None or follower.filtering_enabled is None or p == f:
        return result
    result.actions.append(
        ChangeAction(
            Domain.FILTER_INTERVAL,
            Op.REPLACE,
            "filter_interval",
            {"interval": p, "enabled": follower.filtering_enabled},
        )
    )
    result.drift.append(DriftItem(Domain.FILTER_INTERVAL, "changed", "filter_interval", p, f))
    return result


def diff_user_rules(primary: list[str], follower: list[str], *, prune: bool) -> DomainResult:
    """prune on: exact mirror. prune off: add missing primary rules, keep follower-only ones."""
    result = DomainResult(Domain.USER_RULES)
    primary_set, follower_set = set(primary), set(follower)
    missing = [rule for rule in primary if rule not in follower_set]
    extras = [rule for rule in follower if rule not in primary_set]
    if prune:
        needs_action = primary != follower
        desired = primary
    else:
        needs_action = bool(missing)
        desired = [*primary, *extras]
    if primary != follower and (needs_action or extras):
        result.drift.append(
            DriftItem(Domain.USER_RULES, "changed", "user_rules", primary, follower)
        )
    if needs_action:
        result.actions.append(
            ChangeAction(Domain.USER_RULES, Op.REPLACE, "user_rules", {"rules": desired})
        )
    return result


def _rewrite_key(item: Rewrite) -> tuple[str, str]:
    return (item.domain, item.answer)


def diff_rewrites(primary: list[Rewrite], follower: list[Rewrite], *, prune: bool) -> DomainResult:
    result = DomainResult(Domain.REWRITES)
    primary_by_key = {_rewrite_key(item): item for item in primary}
    follower_by_key = {_rewrite_key(item): item for item in follower}

    for key, primary_item in primary_by_key.items():
        target = " -> ".join(key)
        if key not in follower_by_key:
            detail: dict[str, object] = {
                "domain": primary_item.domain,
                "answer": primary_item.answer,
            }
            if primary_item.enabled is not None:
                detail["enabled"] = primary_item.enabled
            result.actions.append(ChangeAction(Domain.REWRITES, Op.ADD, target, detail))
            result.drift.append(DriftItem(Domain.REWRITES, "missing", target, detail, None))
        else:
            follower_enabled = follower_by_key[key].enabled
            if (
                primary_item.enabled is not None
                and follower_enabled is not None
                and primary_item.enabled != follower_enabled
            ):
                detail = {
                    "domain": primary_item.domain,
                    "answer": primary_item.answer,
                    "enabled": primary_item.enabled,
                }
                result.actions.append(ChangeAction(Domain.REWRITES, Op.UPDATE, target, detail))
                result.drift.append(
                    DriftItem(
                        Domain.REWRITES,
                        "changed",
                        target,
                        detail,
                        {**detail, "enabled": follower_enabled},
                    )
                )

    for key, follower_item in follower_by_key.items():
        target = " -> ".join(key)
        if key in primary_by_key:
            continue
        detail = {"domain": follower_item.domain, "answer": follower_item.answer}
        result.drift.append(DriftItem(Domain.REWRITES, "extra", target, None, detail))
        if prune:
            result.actions.append(ChangeAction(Domain.REWRITES, Op.REMOVE, target, detail))

    return result


def _normalise_upstream(value: UpstreamDnsConfig) -> dict[str, object]:
    return {
        "upstream_dns": sorted(value.upstream_dns),
        "bootstrap_dns": sorted(value.bootstrap_dns),
        "fallback_dns": sorted(value.fallback_dns),
        "upstream_mode": value.upstream_mode,
    }


def diff_upstream(primary: UpstreamDnsConfig, follower: UpstreamDnsConfig) -> DomainResult:
    result = DomainResult(Domain.UPSTREAM_DNS)
    primary_value = _normalise_upstream(primary)
    follower_value = _normalise_upstream(follower)
    if primary_value != follower_value:
        result.actions.append(
            ChangeAction(Domain.UPSTREAM_DNS, Op.REPLACE, "upstream_dns", primary.model_dump())
        )
        result.drift.append(
            DriftItem(Domain.UPSTREAM_DNS, "changed", "upstream_dns", primary_value, follower_value)
        )
    return result


def blocking_schedule(schedule: dict[str, Any] | None) -> dict[str, Any] | None:
    """The schedule without empty days, or None if it has no blocking hours at all.

    The time zone only matters when there are hours to interpret, and hosts may report a
    different zone from the one written (for example "UTC" for "Local" in a container).
    """
    active = {
        key: value
        for key, value in (schedule or {}).items()
        if not (isinstance(value, dict) and value.get("start") == value.get("end"))
    }
    return active if any(isinstance(value, dict) for value in active.values()) else None


def _normalise_blocked_services(value: BlockedServices) -> dict[str, object]:
    return {"ids": sorted(value.ids), "schedule": blocking_schedule(value.schedule)}


def diff_blocked_services(primary: BlockedServices, follower: BlockedServices) -> DomainResult:
    result = DomainResult(Domain.BLOCKED_SERVICES)
    primary_value = _normalise_blocked_services(primary)
    follower_value = _normalise_blocked_services(follower)
    if primary_value != follower_value:
        result.actions.append(
            ChangeAction(
                Domain.BLOCKED_SERVICES,
                Op.REPLACE,
                "blocked_services",
                {"ids": primary.ids, "schedule": primary.schedule},
            )
        )
        result.drift.append(
            DriftItem(
                Domain.BLOCKED_SERVICES,
                "changed",
                "blocked_services",
                primary_value,
                follower_value,
            )
        )
    return result


def diff_dns_settings(primary: DnsSettings, follower: DnsSettings) -> DomainResult:
    """Push primary values for fields both hosts report; skip fields either lacks."""
    result = DomainResult(Domain.DNS_SETTINGS)
    primary_value: dict[str, object] = {}
    follower_value: dict[str, object] = {}
    for name in DNS_SETTINGS_FIELDS:
        p, f = getattr(primary, name), getattr(follower, name)
        if p is None or f is None:
            continue
        if isinstance(p, list):
            p, f = sorted(p), sorted(f)
        if p != f:
            primary_value[name] = p
            follower_value[name] = f
    if primary_value:
        result.actions.append(
            ChangeAction(Domain.DNS_SETTINGS, Op.REPLACE, "dns_settings", primary_value)
        )
        result.drift.append(
            DriftItem(Domain.DNS_SETTINGS, "changed", "dns_settings", primary_value, follower_value)
        )
    return result


def _normalise_querylog(value: QuerylogConfig) -> dict[str, object]:
    data = value.model_dump(exclude_none=True)
    data["ignored"] = sorted(value.ignored)
    return data


def diff_querylog(primary: QuerylogConfig, follower: QuerylogConfig) -> DomainResult:
    result = DomainResult(Domain.QUERYLOG)
    primary_value = _normalise_querylog(primary)
    follower_value = _normalise_querylog(follower)
    if primary_value != follower_value:
        result.actions.append(
            ChangeAction(
                Domain.QUERYLOG, Op.REPLACE, "querylog", primary.model_dump(exclude_none=True)
            )
        )
        result.drift.append(
            DriftItem(Domain.QUERYLOG, "changed", "querylog", primary_value, follower_value)
        )
    return result


def diff_host(
    primary_snapshot: HostSnapshot,
    follower_snapshot: HostSnapshot,
    scope: ScopeConfig,
) -> list[DomainResult]:
    results: list[DomainResult] = []
    if scope.blocklists.enabled:
        results.append(
            diff_filters(
                primary_snapshot.blocklists,
                follower_snapshot.blocklists,
                whitelist=False,
                prune=scope.blocklists.prune,
            )
        )
        results.append(diff_filter_interval(primary_snapshot, follower_snapshot))
    if scope.allowlists.enabled:
        results.append(
            diff_filters(
                primary_snapshot.allowlists,
                follower_snapshot.allowlists,
                whitelist=True,
                prune=scope.allowlists.prune,
            )
        )
    if scope.user_rules.enabled:
        results.append(
            diff_user_rules(
                primary_snapshot.user_rules,
                follower_snapshot.user_rules,
                prune=scope.user_rules.prune,
            )
        )
    if scope.rewrites.enabled:
        results.append(
            diff_rewrites(
                primary_snapshot.rewrites,
                follower_snapshot.rewrites,
                prune=scope.rewrites.prune,
            )
        )
    if scope.upstream_dns.enabled:
        results.append(diff_upstream(primary_snapshot.upstream, follower_snapshot.upstream))
    if (
        scope.blocked_services.enabled
        and primary_snapshot.blocked_services_supported
        and follower_snapshot.blocked_services_supported
    ):
        results.append(
            diff_blocked_services(
                primary_snapshot.blocked_services,
                follower_snapshot.blocked_services,
            )
        )
    if scope.dns_settings.enabled:
        results.append(
            diff_dns_settings(primary_snapshot.dns_settings, follower_snapshot.dns_settings)
        )
    if (
        scope.querylog.enabled
        and primary_snapshot.querylog_supported
        and follower_snapshot.querylog_supported
    ):
        results.append(diff_querylog(primary_snapshot.querylog, follower_snapshot.querylog))
    return results
