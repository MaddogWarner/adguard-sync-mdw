"""Stateful in-memory AdGuard Home, so tests can run several syncs against real behaviour."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import respx

from app.config import AppConfig, HostConfig, NotificationsConfig
from app.notify import Notifier
from app.runtime import build_clients
from app.storage import Storage
from app.sync.engine import SyncEngine

HOOK = "https://hooks.example/token-abc"


def filters(count: int, prefix: str = "f") -> list[dict[str, Any]]:
    return [
        {"url": f"https://{prefix}.test/{i}.txt", "name": f"{prefix}{i}", "enabled": True}
        for i in range(count)
    ]


class FakeAdGuard:
    def __init__(
        self,
        *,
        blocklists: list[dict[str, Any]] | None = None,
        allowlists: list[dict[str, Any]] | None = None,
        user_rules: list[str] | None = None,
        rewrites: list[dict[str, Any]] | None = None,
        dns: dict[str, Any] | None = None,
        services: list[str] | None = None,
        schedule: dict[str, Any] | None = None,
        querylog: dict[str, Any] | None = None,
        time_zone: str | None = None,
    ) -> None:
        self.filtering: dict[str, Any] = {
            "filters": blocklists or [],
            "whitelist_filters": allowlists or [],
            "user_rules": user_rules or [],
            "interval": 24,
            "enabled": True,
        }
        self.rewrites = rewrites or []
        self.dns: dict[str, Any] = {
            "upstream_dns": ["https://default.test/dns-query"],
            "bootstrap_dns": [],
            "fallback_dns": [],
            "upstream_mode": "",
            **(dns or {}),
        }
        self.blocked = {"ids": services or [], "schedule": schedule or {"time_zone": "UTC"}}
        self.querylog = querylog or {
            "enabled": True,
            "interval": 7776000000,
            "anonymize_client_ip": False,
            "ignored": [],
        }
        self.time_zone = time_zone  # always reported, whatever was written
        self.pinned_dns: dict[str, Any] = {}  # dns_config fields this host refuses to change
        self.failing_paths: set[str] = set()
        self.online = True
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.online:
            raise httpx.ConnectError("down")
        path = request.url.path.removeprefix("/control")
        if request.method == "GET":
            blocked = copy.deepcopy(self.blocked)
            if self.time_zone and blocked["schedule"]:
                blocked["schedule"]["time_zone"] = self.time_zone
            return httpx.Response(
                200,
                json={
                    "/status": {"version": "v0"},
                    "/filtering/status": self.filtering,
                    "/rewrite/list": self.rewrites,
                    "/dns_info": {**self.dns, **self.pinned_dns},
                    "/blocked_services/get": blocked,
                    "/querylog/config": self.querylog,
                }[path],
            )
        body = json.loads(request.content or b"{}")
        self.writes.append((path, body))
        if path in self.failing_paths:
            return httpx.Response(500)
        self._write(path, body)
        return httpx.Response(200)

    def _write(self, path: str, body: dict[str, Any]) -> None:
        if path in {"/filtering/add_url", "/filtering/remove_url", "/filtering/set_url"}:
            key = "whitelist_filters" if body["whitelist"] else "filters"
            if path == "/filtering/add_url":
                self.filtering[key].append(
                    {"url": body["url"], "name": body["name"], "enabled": True}
                )
            elif path == "/filtering/remove_url":
                self.filtering[key] = [f for f in self.filtering[key] if f["url"] != body["url"]]
            else:
                self.filtering[key] = [
                    body["data"] if f["url"] == body["url"] else f for f in self.filtering[key]
                ]
        elif path == "/filtering/config":
            self.filtering.update(body)
        elif path == "/filtering/set_rules":
            self.filtering["user_rules"] = body["rules"]
        elif path == "/rewrite/add":
            self.rewrites.append(body)
        elif path == "/rewrite/delete":
            self.rewrites.remove(body)
        elif path == "/dns_config":
            self.dns.update(body)
        elif path == "/blocked_services/update":
            self.blocked = body
        elif path == "/querylog/config/update":
            self.querylog = body
        elif path != "/filtering/refresh":
            raise AssertionError(f"unexpected write to {path}")


class Lab:
    """A primary, its followers and a webhook, all in memory."""

    def __init__(self, tmp_path: Any, primary: FakeAdGuard, *followers: FakeAdGuard) -> None:
        self.primary = primary
        self.followers = followers
        self.alerts: list[dict[str, Any]] = []
        self.config = AppConfig(
            interval_minutes=5,
            dry_run=False,
            database_path=str(tmp_path / "adguard-sync.db"),
            primary=self._host("primary"),
            followers=[self._host(f"follower-{i}") for i in range(len(followers))],
            notifications=NotificationsConfig(webhook_url=HOOK),
        )
        self.storage = Storage(self.config.database_path)
        self.storage.init_db()

    def _host(self, name: str) -> HostConfig:
        return HostConfig(name=name, url=f"http://{name}.test", username="u", password="p")

    def _webhook(self, request: httpx.Request) -> httpx.Response:
        self.alerts.append(json.loads(request.content))
        return httpx.Response(200)

    @contextmanager
    def _network(self) -> Iterator[None]:
        with respx.mock(assert_all_called=False) as router:
            router.post(HOOK).mock(side_effect=self._webhook)
            router.route(host="primary.test").mock(side_effect=self.primary)
            for i, follower in enumerate(self.followers):
                router.route(host=f"follower-{i}.test").mock(side_effect=follower)
            yield

    async def sync(self, runs: int = 1) -> list[str]:
        """Run syncs with a fresh engine (as after a restart); returns follower-0 statuses."""
        clients = build_clients(self.config)
        engine = SyncEngine(self.config, self.storage, clients, Notifier(self.config.notifications))
        statuses = []
        with self._network():
            for _ in range(runs):
                await engine.run_once()
                statuses.append(self.run(0)["status"])
        for client in clients.values():
            await client.aclose()
        return statuses

    def run(self, follower: int) -> dict[str, Any]:
        return {r["follower"]: r for r in self.storage.latest_run_per_follower()}[
            f"follower-{follower}"
        ]

    def events(self) -> list[str]:
        return [alert["event"] for alert in self.alerts]
