from __future__ import annotations

import pytest

from app.adguard.models import (
    BlockedServices,
    DnsSettings,
    Filter,
    QuerylogConfig,
    Rewrite,
    UpstreamDnsConfig,
)
from app.config import ScopeConfig, ScopeItem
from app.sync.differ import (
    diff_blocked_services,
    diff_dns_settings,
    diff_filter_interval,
    diff_filters,
    diff_host,
    diff_querylog,
    diff_rewrites,
    diff_upstream,
    diff_user_rules,
)
from app.sync.result import Domain, Op
from tests.conftest import snapshot


def test_diff_filters_add_update_prune_and_drift():
    result = diff_filters(
        [
            Filter(url="https://a.test/list.txt", name="A", enabled=True),
            Filter(url="https://b.test/list.txt", name="B", enabled=False),
        ],
        [
            Filter(url="https://b.test/list.txt", name="Old B", enabled=True),
            Filter(url="https://extra.test/list.txt", name="Extra", enabled=True),
        ],
        whitelist=False,
        prune=True,
    )

    assert [action.op for action in result.actions] == [Op.ADD, Op.UPDATE, Op.REMOVE]
    assert len(result.drift) == 3


def test_diff_filters_prune_off_retains_extra_but_reports_drift():
    result = diff_filters(
        [],
        [Filter(url="https://extra.test/list.txt", name="Extra")],
        whitelist=True,
        prune=False,
    )

    assert result.actions == []
    assert result.drift[0].kind == "extra"
    assert result.domain == Domain.ALLOWLISTS


def test_diff_filters_noop():
    item = Filter(url="https://a.test/list.txt", name="A", enabled=True)

    result = diff_filters([item], [item], whitelist=False, prune=True)

    assert result.actions == []
    assert result.drift == []


def test_diff_user_rules_replace_when_order_differs():
    result = diff_user_rules(["a", "b"], ["b", "a"], prune=True)

    assert result.actions[0].op == Op.REPLACE
    assert result.drift[0].target == "user_rules"


def test_diff_user_rules_noop():
    result = diff_user_rules(["a"], ["a"], prune=True)

    assert result.actions == []
    assert result.drift == []


def test_diff_rewrites_add_remove_and_prune_off():
    add_remove = diff_rewrites(
        [Rewrite(domain="a.test", answer="1.1.1.1")],
        [Rewrite(domain="b.test", answer="2.2.2.2")],
        prune=True,
    )
    keep_extra = diff_rewrites([], [Rewrite(domain="b.test", answer="2.2.2.2")], prune=False)

    assert [action.op for action in add_remove.actions] == [Op.ADD, Op.REMOVE]
    assert keep_extra.actions == []
    assert keep_extra.drift[0].kind == "extra"


def test_diff_rewrites_noop():
    rewrite = Rewrite(domain="a.test", answer="1.1.1.1")

    result = diff_rewrites([rewrite], [rewrite], prune=True)

    assert result.actions == []
    assert result.drift == []


def test_diff_upstream_replace_with_normalised_lists():
    primary = UpstreamDnsConfig(
        upstream_dns=["1.1.1.1", "8.8.8.8"],
        bootstrap_dns=["9.9.9.9"],
        fallback_dns=[],
        upstream_mode="parallel",
    )
    same = UpstreamDnsConfig(
        upstream_dns=["8.8.8.8", "1.1.1.1"],
        bootstrap_dns=["9.9.9.9"],
        fallback_dns=[],
        upstream_mode="parallel",
    )
    different = UpstreamDnsConfig(upstream_dns=["1.1.1.1"], upstream_mode="load_balance")

    assert diff_upstream(primary, same).actions == []
    assert diff_upstream(primary, different).actions[0].op == Op.REPLACE


def test_diff_blocked_services_replace_when_ids_or_schedule_differ():
    primary = BlockedServices(ids=["facebook", "tiktok"], schedule={"time_zone": "Local"})
    changed_ids = BlockedServices(ids=["facebook"], schedule={"time_zone": "Local"})
    changed_schedule = BlockedServices(
        ids=["facebook", "tiktok"],
        schedule={"time_zone": "Local", "mon": {"start": 0, "end": 3600000}},
    )

    ids_result = diff_blocked_services(primary, changed_ids)
    schedule_result = diff_blocked_services(primary, changed_schedule)

    assert ids_result.actions[0].op == Op.REPLACE
    assert ids_result.actions[0].detail == {
        "ids": ["facebook", "tiktok"],
        "schedule": {"time_zone": "Local"},
    }
    assert ids_result.drift[0].target == "blocked_services"
    assert schedule_result.actions[0].op == Op.REPLACE


def test_diff_blocked_services_noop_ignores_id_order():
    primary = BlockedServices(ids=["facebook", "tiktok"], schedule={"time_zone": "Local"})
    follower = BlockedServices(ids=["tiktok", "facebook"], schedule={"time_zone": "Local"})

    result = diff_blocked_services(primary, follower)

    assert result.actions == []
    assert result.drift == []


@pytest.mark.parametrize(
    "follower_schedule",
    [None, {"time_zone": "UTC"}, {"time_zone": "UTC", "mon": {"start": 0, "end": 0}}],
)
def test_diff_blocked_services_ignores_time_zone_without_hours(follower_schedule):
    primary = BlockedServices(ids=["facebook"], schedule={"time_zone": "Local"})
    follower = BlockedServices(ids=["facebook"], schedule=follower_schedule)

    result = diff_blocked_services(primary, follower)

    assert result.actions == []
    assert result.drift == []


def test_diff_blocked_services_compares_time_zone_with_hours():
    hours = {"mon": {"start": 0, "end": 3600000}}
    primary = BlockedServices(schedule={"time_zone": "Local", **hours})
    follower = BlockedServices(schedule={"time_zone": "UTC", **hours})

    result = diff_blocked_services(primary, follower)

    # Sent as the primary has it: no zone is guessed or substituted.
    assert result.actions[0].detail["schedule"] == {"time_zone": "Local", **hours}


def test_diff_host_honours_scope():
    primary = snapshot(blocklists=[Filter(url="https://a.test/list.txt", name="A")])
    follower = snapshot()
    scope = ScopeConfig(
        blocklists=ScopeItem(enabled=False, prune=True),
        allowlists=ScopeItem(enabled=False, prune=True),
        user_rules=ScopeItem(enabled=False, prune=False),
        rewrites=ScopeItem(enabled=False, prune=True),
        upstream_dns=ScopeItem(enabled=False, prune=False),
        blocked_services=ScopeItem(enabled=False, prune=False),
    )

    assert diff_host(primary, follower, scope) == []


def test_diff_dns_settings_pushes_only_changed_fields():
    primary = DnsSettings(ratelimit=0, dnssec_enabled=True, cache_optimistic=True)
    follower = DnsSettings(ratelimit=20, dnssec_enabled=True, cache_optimistic=False)

    result = diff_dns_settings(primary, follower)

    assert [action.op for action in result.actions] == [Op.REPLACE]
    assert result.actions[0].detail == {"ratelimit": 0, "cache_optimistic": True}
    assert result.drift[0].follower_value == {"ratelimit": 20, "cache_optimistic": False}


def test_diff_dns_settings_skips_fields_either_host_lacks():
    primary = DnsSettings(ratelimit=0, ratelimit_whitelist=["192.168.1.10"])
    follower = DnsSettings(ratelimit=0)

    result = diff_dns_settings(primary, follower)

    assert result.actions == []
    assert result.drift == []


def test_diff_dns_settings_noop_ignores_whitelist_order():
    primary = DnsSettings(ratelimit_whitelist=["10.0.0.1", "10.0.0.2"])
    follower = DnsSettings(ratelimit_whitelist=["10.0.0.2", "10.0.0.1"])

    assert diff_dns_settings(primary, follower).actions == []


def test_diff_querylog_replace_when_interval_differs():
    primary = QuerylogConfig(interval=2592000000)
    follower = QuerylogConfig(interval=7776000000)

    result = diff_querylog(primary, follower)

    assert [action.op for action in result.actions] == [Op.REPLACE]
    assert result.actions[0].detail["interval"] == 2592000000
    assert result.drift[0].target == "querylog"


def test_diff_querylog_noop_ignores_ignored_order():
    primary = QuerylogConfig(ignored=["a.test", "b.test"])
    follower = QuerylogConfig(ignored=["b.test", "a.test"])

    assert diff_querylog(primary, follower).actions == []


def test_diff_host_skips_new_scopes_by_default_and_when_unsupported():
    primary = snapshot(host="primary")
    primary.dns_settings = DnsSettings(ratelimit=0)
    primary.querylog = QuerylogConfig(interval=1)
    follower = snapshot(host="follower")
    follower.dns_settings = DnsSettings(ratelimit=20)
    follower.querylog_supported = False

    default_domains = {result.domain for result in diff_host(primary, follower, ScopeConfig())}
    enabled = ScopeConfig(
        dns_settings=ScopeItem(enabled=True, prune=False),
        querylog=ScopeItem(enabled=True, prune=False),
    )
    enabled_domains = {result.domain for result in diff_host(primary, follower, enabled)}

    assert Domain.DNS_SETTINGS not in default_domains
    assert Domain.QUERYLOG not in default_domains
    assert Domain.DNS_SETTINGS in enabled_domains
    assert Domain.QUERYLOG not in enabled_domains


def test_user_rules_prune_off_adds_missing_and_keeps_follower_only_rules():
    result = diff_user_rules(["a", "b"], ["x", "a"], prune=False)

    assert result.actions[0].op == Op.REPLACE
    assert result.actions[0].detail["rules"] == ["a", "b", "x"]
    assert result.drift


def test_user_rules_prune_off_follower_only_extras_is_drift_without_action():
    result = diff_user_rules(["a"], ["a", "x"], prune=False)

    assert result.actions == []
    assert result.drift


def test_user_rules_prune_off_ignores_order_only_difference():
    result = diff_user_rules(["a", "b"], ["b", "a"], prune=False)

    assert result.actions == []
    assert result.drift == []


def test_user_rules_prune_on_removes_follower_only_rules():
    result = diff_user_rules(["a"], ["a", "x"], prune=True)

    assert result.actions[0].detail["rules"] == ["a"]


def test_filter_interval_replaces_and_preserves_follower_enabled_flag():
    primary = snapshot().model_copy(update={"filter_interval": 12, "filtering_enabled": True})
    follower = snapshot().model_copy(update={"filter_interval": 24, "filtering_enabled": False})

    result = diff_filter_interval(primary, follower)

    assert result.actions[0].detail == {"interval": 12, "enabled": False}
    assert result.drift[0].primary_value == 12


def test_filter_interval_skipped_when_unreported_or_equal():
    reported = snapshot().model_copy(update={"filter_interval": 12, "filtering_enabled": True})
    unreported = snapshot()

    assert diff_filter_interval(reported, unreported).actions == []
    assert diff_filter_interval(unreported, reported).actions == []
    assert diff_filter_interval(reported, reported).actions == []


def test_diff_rewrites_syncs_enabled_flag_only_when_both_hosts_report_it():
    primary = [Rewrite(domain="a.lan", answer="1.1.1.1", enabled=False)]

    changed = diff_rewrites(
        primary, [Rewrite(domain="a.lan", answer="1.1.1.1", enabled=True)], prune=True
    )
    legacy = diff_rewrites(primary, [Rewrite(domain="a.lan", answer="1.1.1.1")], prune=True)

    assert changed.actions[0].op == Op.UPDATE
    assert changed.actions[0].detail["enabled"] is False
    assert legacy.actions == []
