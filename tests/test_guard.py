from __future__ import annotations

import copy

import pytest

from tests.fakes import FakeAdGuard, Lab, filters


def populated() -> FakeAdGuard:
    return FakeAdGuard(
        blocklists=filters(10, "block"),
        allowlists=filters(4, "allow"),
        user_rules=[f"||r{i}.test^" for i in range(20)],
        rewrites=[{"domain": f"h{i}.test", "answer": "192.0.2.1"} for i in range(8)],
        dns={
            "upstream_dns": [f"https://up{i}.test/dns-query" for i in range(4)],
            "bootstrap_dns": ["192.0.2.53"],
            "fallback_dns": ["192.0.2.54"],
            "ratelimit": 0,
            "ratelimit_whitelist": ["192.0.2.9"],
            "cache_size": 1000,
        },
        services=["a", "b", "c", "d", "e"],
        querylog={
            "enabled": True,
            "interval": 2592000000,
            "anonymize_client_ip": True,
            "ignored": ["x.test", "y.test", "z.test"],
        },
    )


def sparse() -> FakeAdGuard:
    """Every list is under the guard's 3-entry minimum."""
    return FakeAdGuard(
        blocklists=filters(2, "block"),
        rewrites=[{"domain": "h.test", "answer": "192.0.2.1"}],
        dns={"upstream_dns": ["https://up.test/dns-query"]},
        services=["a"],
    )


def factory_default() -> FakeAdGuard:
    """Not empty: a new AdGuard Home ships with block lists and an upstream."""
    return FakeAdGuard(
        blocklists=[*filters(1, "default"), {**filters(2, "default")[1], "enabled": False}],
        dns={
            "bootstrap_dns": [f"192.0.2.{i}" for i in range(60, 64)],
            "ratelimit": 20,
            "ratelimit_whitelist": [],
            "cache_size": 4000,
        },
    )


def enable_everything(lab: Lab) -> None:
    lab.config.scope.user_rules.prune = True
    lab.config.scope.dns_settings.enabled = True
    lab.config.scope.querylog.enabled = True


@pytest.mark.asyncio
@pytest.mark.parametrize("make_follower", [populated, sparse])
@pytest.mark.parametrize("all_scopes", [True, False])
async def test_factory_default_primary_writes_nothing(tmp_path, make_follower, all_scopes):
    lab = Lab(tmp_path, factory_default(), make_follower())
    if all_scopes:
        enable_everything(lab)

    assert await lab.sync(3) == ["primary_suspect"] * 3
    assert lab.followers[0].writes == []
    assert lab.events() == ["primary_suspect"]
    assert lab.storage.current_drift()


@pytest.mark.asyncio
async def test_suspect_primary_pauses_every_follower_then_recovers(tmp_path):
    good = populated()
    # The follower that reveals the problem is last; the first would lose nothing itself.
    lab = Lab(tmp_path, factory_default(), FakeAdGuard(), copy.deepcopy(good))

    await lab.sync(2)
    assert [f.writes for f in lab.followers] == [[], []]
    assert lab.run(0)["status"] == lab.run(1)["status"] == "primary_suspect"
    assert lab.events() == ["primary_suspect"]

    lab.primary = good
    assert await lab.sync(1) == ["drift_corrected"]
    assert len(lab.followers[0].filtering["filters"]) == 10
    assert lab.run(1)["status"] == "in_sync"
    assert "sync_recovered" in lab.events()


@pytest.mark.asyncio
async def test_small_edits_in_every_area_still_sync(tmp_path):
    lab = Lab(tmp_path, populated(), populated())
    enable_everything(lab)
    p = lab.primary
    p.filtering["filters"].pop()
    p.filtering["whitelist_filters"].pop()
    p.filtering["user_rules"].pop()
    p.rewrites[0]["answer"] = "192.0.2.2"
    p.dns["upstream_dns"].pop()
    p.dns["cache_size"] = 2000
    p.blocked["ids"].pop()
    p.querylog["ignored"].pop()

    assert await lab.sync(2) == ["drift_corrected", "in_sync"]
    assert lab.alerts == []


@pytest.mark.asyncio
async def test_two_tiny_lists_can_change_together(tmp_path):
    lab = Lab(tmp_path, sparse(), sparse())
    lab.primary.rewrites[0]["answer"] = "192.0.2.2"
    lab.primary.blocked["ids"] = []

    assert await lab.sync(2) == ["drift_corrected", "in_sync"]


@pytest.mark.asyncio
async def test_swapping_all_upstreams_is_not_a_shrink(tmp_path):
    lab = Lab(tmp_path, populated(), populated())
    lab.primary.dns["upstream_dns"] = [f"https://new{i}.test/dns-query" for i in range(4)]

    assert await lab.sync(2) == ["drift_corrected", "in_sync"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("area", "shrink"),
    [
        ("user_rules", lambda p: p.filtering.update(user_rules=[])),
        ("upstream_dns", lambda p: p.dns.update(upstream_dns=["https://up0.test/dns-query"])),
        ("blocked_services", lambda p: p.blocked.update(ids=["a"])),
        ("querylog", lambda p: p.querylog.update(ignored=[])),
    ],
)
async def test_one_shrinking_area_is_held_and_the_rest_sync(tmp_path, area, shrink):
    lab = Lab(tmp_path, populated(), populated())
    enable_everything(lab)
    shrink(lab.primary)
    lab.primary.filtering["filters"] += filters(1, "extra")

    assert await lab.sync(2) == ["partial"] * 2
    assert {path for path, _ in lab.followers[0].writes} == {
        "/filtering/add_url",
        "/filtering/refresh",
    }
    assert area in lab.run(0)["error"]
    assert lab.events() == ["sync_problem"]


@pytest.mark.asyncio
async def test_rate_limit_allowlist_shrink_is_held(tmp_path):
    lab = Lab(tmp_path, populated(), populated())
    enable_everything(lab)
    lab.followers[0].dns["ratelimit_whitelist"] = [f"192.0.2.{i}" for i in range(9)]

    assert await lab.sync(1) == ["partial"]
    assert lab.followers[0].writes == []


@pytest.mark.asyncio
async def test_emptied_upstream_is_held_even_when_tiny(tmp_path):
    lab = Lab(tmp_path, sparse(), sparse())
    lab.primary.dns["upstream_dns"] = []

    assert await lab.sync(1) == ["partial"]
    assert lab.followers[0].writes == []


@pytest.mark.asyncio
async def test_user_rules_without_prune_lose_nothing(tmp_path):
    lab = Lab(tmp_path, populated(), populated())
    lab.primary.filtering["user_rules"] = ["||new.test^"]

    assert await lab.sync(1) == ["drift_corrected"]
    assert len(lab.followers[0].filtering["user_rules"]) == 21


@pytest.mark.asyncio
async def test_limit_100_disables_both_checks(tmp_path):
    lab = Lab(tmp_path, factory_default(), populated())
    lab.config.max_prune_percent = 100

    assert await lab.sync(3) == ["drift_corrected", "drift_corrected", "in_sync"]


@pytest.mark.asyncio
async def test_dry_run_reports_a_suspect_primary_without_alerting(tmp_path):
    lab = Lab(tmp_path, factory_default(), populated())
    lab.config.dry_run = True

    assert await lab.sync(1) == ["drift_detected"]
    assert "suspect" in lab.run(0)["error"]
    assert lab.followers[0].writes == []
    assert lab.alerts == []
