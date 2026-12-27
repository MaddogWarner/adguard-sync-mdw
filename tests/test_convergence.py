from __future__ import annotations

import logging

import pytest

from tests.fakes import FakeAdGuard, Lab

HOURS = {"mon": {"start": 0, "end": 3600000}}


def tz_lab(tmp_path, *, hours: bool) -> Lab:
    """Primary says "Local"; the follower always answers "UTC"."""
    schedule = {"time_zone": "Local", **(HOURS if hours else {})}
    return Lab(
        tmp_path,
        FakeAdGuard(services=["a"], schedule=schedule),
        FakeAdGuard(services=["a"], schedule={**schedule, "time_zone": "UTC"}, time_zone="UTC"),
    )


@pytest.mark.asyncio
async def test_empty_schedule_time_zone_difference_is_never_written(tmp_path):
    lab = tz_lab(tmp_path, hours=False)

    assert await lab.sync(6) == ["in_sync"] * 6
    assert lab.followers[0].writes == []
    assert lab.alerts == []


@pytest.mark.asyncio
async def test_unmatched_time_zone_with_hours_stops_after_three_writes(tmp_path):
    lab = tz_lab(tmp_path, hours=True)

    statuses = await lab.sync(6)

    assert statuses == ["drift_corrected"] * 3 + ["not_converging"] * 3
    assert len(lab.followers[0].writes) == 3
    assert lab.events() == ["not_converging"]
    assert "blocked_services" in lab.alerts[0]["message"]
    assert lab.storage.current_drift()  # still visible on the dashboard


@pytest.mark.asyncio
async def test_at_most_three_writes_when_follower_starts_out_different(tmp_path):
    lab = tz_lab(tmp_path, hours=True)
    lab.followers[0].blocked = {"ids": [], "schedule": {"time_zone": "UTC"}}

    await lab.sync(6)

    assert len(lab.followers[0].writes) == 3
    assert lab.followers[0].blocked["ids"] == ["a"]
    assert lab.events() == ["not_converging"]


@pytest.mark.asyncio
async def test_not_converging_survives_restart_and_offline_follower(tmp_path):
    lab = tz_lab(tmp_path, hours=True)
    await lab.sync(2)
    await lab.sync(2)  # new engine
    lab.followers[0].online = False
    await lab.sync()
    lab.followers[0].online = True
    await lab.sync(2)

    assert len(lab.followers[0].writes) == 3
    assert lab.events().count("not_converging") == 1


@pytest.mark.asyncio
async def test_resumes_when_primary_value_changes(tmp_path):
    lab = tz_lab(tmp_path, hours=True)
    await lab.sync(5)
    lab.primary.blocked["schedule"]["time_zone"] = "UTC"

    assert await lab.sync(1) == ["in_sync"]
    assert lab.events() == ["not_converging", "sync_recovered"]

    lab.primary.blocked = {"ids": ["a", "b"], "schedule": {"time_zone": "Local", **HOURS}}
    assert await lab.sync(5) == ["drift_corrected"] * 3 + ["not_converging"] * 2
    assert len(lab.followers[0].writes) == 6
    assert lab.followers[0].blocked["ids"] == ["a", "b"]


@pytest.mark.asyncio
async def test_resumes_when_follower_value_changes(tmp_path):
    lab = tz_lab(tmp_path, hours=True)
    await lab.sync(5)
    lab.followers[0].blocked["ids"] = []  # someone edits the follower by hand

    await lab.sync(1)

    assert lab.followers[0].blocked["ids"] == ["a"]


@pytest.mark.asyncio
async def test_other_settings_keep_syncing_past_a_stuck_dns_field(tmp_path):
    primary = FakeAdGuard(dns={"cache_size": 100, "ratelimit": 1})
    follower = FakeAdGuard(dns={"cache_size": 50, "ratelimit": 1})
    follower.pinned_dns = {"cache_size": 50}
    lab = Lab(tmp_path, primary, follower)
    lab.config.scope.dns_settings.enabled = True
    await lab.sync(5)
    assert len(follower.writes) == 3

    primary.dns["ratelimit"] = 2
    assert await lab.sync(3) == ["not_converging"] * 3

    assert follower.writes[3:] == [("/dns_config", {"ratelimit": 2})]
    assert lab.events() == ["not_converging"]


@pytest.mark.asyncio
async def test_converging_change_repeated_later_is_not_flagged(tmp_path):
    lab = Lab(tmp_path, FakeAdGuard(services=["a"]), FakeAdGuard(services=["a"]))
    for _ in range(5):
        lab.followers[0].blocked["ids"] = []
        assert await lab.sync(2) == ["drift_corrected", "in_sync"]


@pytest.mark.asyncio
async def test_failed_writes_keep_retrying(tmp_path):
    lab = Lab(tmp_path, FakeAdGuard(services=["a"]), FakeAdGuard())
    lab.followers[0].failing_paths = {"/blocked_services/update"}

    assert await lab.sync(5) == ["partial"] * 5
    lab.followers[0].failing_paths = set()
    assert await lab.sync(2) == ["drift_corrected", "in_sync"]


@pytest.mark.asyncio
async def test_dry_run_neither_writes_nor_counts(tmp_path):
    lab = tz_lab(tmp_path, hours=True)
    lab.config.dry_run = True
    assert await lab.sync(5) == ["drift_detected"] * 5
    assert lab.followers[0].writes == []

    lab.config.dry_run = False
    assert await lab.sync(1) == ["drift_corrected"]


@pytest.mark.asyncio
async def test_warns_when_primary_uses_local_with_hours(tmp_path, caplog):
    lab = tz_lab(tmp_path, hours=True)
    lab.followers[0].time_zone = "Local"  # the names match, but may mean different hours

    with caplog.at_level(logging.WARNING):
        assert await lab.sync(3) == ["in_sync"] * 3

    assert [r.message for r in caplog.records].count("blocked_services_local_time_zone") == 1
    assert "Local" in lab.run(0)["error"]
    assert lab.followers[0].writes == []


@pytest.mark.asyncio
async def test_no_local_warning_without_hours(tmp_path):
    lab = tz_lab(tmp_path, hours=False)
    await lab.sync()
    assert lab.run(0)["error"] is None
