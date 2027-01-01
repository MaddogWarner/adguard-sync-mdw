# Changelog

All notable changes to this project will be documented in this file.

## [1.4.1] - 01/01/2027

### Fixed

- Cache-bust `/static/style.css` and `/static/htmx.min.js` with `?v={{ app_version }}` so browsers automatically pick up updated stylesheets after container upgrades instead of serving stale cached CSS.
- Added explicit `width` and `height` HTML attributes on all inline SVG icons as a safeguard against unstyled rendering.

## [1.4.0] - 01/01/2027

### Changed

- **Dashboard GUI redesigned to match modern AdGuard Home.**
  - Replaced the top header bar with a fixed left sidebar featuring the green shield `adguard sync` lockup, outline navigation icons, green active-route indicator, mobile drawer, and bottom theme toggle and version metadata.
  - Applied AdGuard Home's dark charcoal canvas (`#1b1b1b`) and rounded surface cards (`#202020`) alongside a matching light theme, preserving automatic `prefers-color-scheme` detection and the manual light/dark toggle.
  - Added a 4-card KPI summary strip to the Status page (configured hosts, hosts online, hosts offline, followers in sync) and refreshed the Sync now button styling.
  - Wrapped Status, Drift, History, and Settings tables in responsive cards with status dot badges, role/kind pills, and AdGuard-style pill toggle switches for all Settings checkboxes.
  - No functional, API, or sync engine behaviour changed.

## [1.3.1] - 31/12/2026

### Fixed

- **A setting the follower never reports back as written is no longer rewritten forever.**
  After the same primary value has been written in 3 runs in a row without the follower
  matching it, the setting is marked `not_converging`, is no longer written, and raises one
  alert. Other settings keep syncing. Writing resumes when the primary's or the follower's
  value changes. DNS settings are tracked per field.
- Blocked services schedules without any blocking hours now match whatever time zone each
  host reports. This stops the endless "Local" / "UTC" rewrite on followers running in a
  container with no local time zone.
- **A blank or factory-default primary no longer overwrites a populated follower.** The
  guard previously covered only block list, allowlist and rewrite removals.
  - `max_prune_percent` now also holds replacements that would shrink user rules, upstream
    DNS, blocked services, the rate-limit allowlist or the query log's ignored domains by 3
    or more entries and past the limit. Emptying the upstream DNS list is always held.
  - If several areas would shrink sharply on any follower, the primary is treated as
    suspect: nothing is written to any follower, runs are marked `primary_suspect`, and one
    alert is sent. `max_prune_percent: 100` disables both checks.

### Added

- Warning in the log and on the Status page when the primary's blocked services schedule has
  hours set in the "Local" time zone, which can mean different hours on each server.

### Security

- Runtime image now applies Debian security updates at build time, picking up the
  `zlib1g` fix for CVE-2026-76844 (code-scanning #344).

## [1.3.0] - 15/11/2026

### Changed

- **User rules now honour `prune`.** With `prune: false` (the default) missing primary
  rules are added and follower-only rules are kept; with `prune: true` the follower
  is an exact mirror, as before.
- Sync runs are serialised: a manual "Sync now" waits for a running scheduled sync
  instead of writing to followers concurrently. Followers sync up to 3 at a time.
- A failed change no longer stops the rest of a run. Each change records its own
  outcome (`success` / `failed`), and the run is marked `partial` with the errors.
- `/healthz` returns 503 when no sync run has been recorded for 3 intervals, so the
  container healthcheck catches a stuck scheduler.
- Dashboard "Sync now" runs in the background and the page polls for the result, instead of holding the request open. `POST /api/sync` is unchanged (blocking).
- SQLite connections are now closed after each operation.
- Dashboard login is throttled after 10 failed attempts in 5 minutes (HTTP 429).

### Added

- Prune guard (`max_prune_percent`, default 50): if a run would remove more than
  this share of a follower's block lists, allowlists or rewrites (3 or more
  removals), those removals are skipped and the run is marked `partial`. Protects
  against an empty or truncated primary response wiping followers. `100` disables it.
- Optional alerts (`notifications.webhook_url`, `format: json|ntfy`) on state changes:
  host down/up and sync partial/failed/recovered.
- Pre-apply follower snapshot stored for each run that wrote changes, readable at
  `GET /api/runs/{id}/snapshot` (purged with run history).
- Filter update interval is mirrored with the blocklists scope. The follower's own
  filtering enabled flag is preserved.
- DNS rewrite `enabled` flag is mirrored on AdGuard Home v0.107.68+ (skipped on older hosts).
- Opt-in `dns_settings` scope: syncs rate limit, rate-limit subnet lengths and
  whitelist, DNSSEC, and cache settings from the primary. Only changed fields are
  sent, and fields a host's AdGuard version does not report are skipped.
- Opt-in `querylog` scope: syncs query log enabled, retention interval, client IP
  anonymisation and ignored domains. Skipped on hosts without the
  `querylog/config` endpoints.

## [1.2.3] - 10/10/2026

### Security

Dashboard requests are now validated for origin and CSRF token, and stored host credentials are no longer reused when a host URL changes (GHSA-p2r5-c6vx-2ccj).

### Added

- Optional `DASHBOARD_ALLOWED_ORIGINS` lists exact dashboard origins and requires a matching Host, supporting reverse proxies that terminate TLS and restricting accepted dashboard POST hosts. Unset deployments retain the existing origin check.

## [1.2.2] - 2026-08-24

First release since 1.2.1. It carries a backlog of security and supply-chain work
that had accumulated on `main` but was never published as an image.

### Security

- `cryptography` raised to `>=50.0.0,<51`, closing the advisory affecting the `<49`
  range this project previously pinned.
- `jinja2` raised to `>=3.1.6`, `pyyaml` to `>=6.0.3`, `pydantic` to `>=2.13.4`.
- Runtime base image moved from `python:3.12-slim` to `python:3.14-slim`.
- `fastapi`, `uvicorn`, `httpx` and `apscheduler` moved to current maintained ranges.

### Added

- Container images are now built and pushed on every merge to `main`, tagged `main`
  and `sha-<short>`. Previously no image was produced until a version tag, so fixes
  merged to `main` never reached users. `latest` is unchanged and still tracks the
  most recent release.
- CodeQL analysis, Trivy image scanning gated on CRITICAL findings, mypy type
  checking, and dependency-review CI.
- Dependabot configuration and CODEOWNERS.

### Changed

- Release image tags are now derived by `docker/metadata-action`. Published tag names
  are unchanged (`v<version>` and `latest`).

## [1.2.1] - 2026-06-10

### Fixed

- Container now starts as root, fixes ownership of the `/config` and `/data` bind-mount directories, then drops to the `adguard-sync` non-root user before the app runs. This resolves the `PermissionError` when Docker creates the `./config` directory as root on a fresh host.

## [1.2.0] - 2026-06-10

### Added

- `config.yaml` is now seeded automatically from the bundled example on first run if the file is absent. No manual copy step required — run the container, open Settings, and configure your hosts from the dashboard.
- `.env.example` added to the repository.

### Changed

- Volume mount updated to a directory (`./config:/config` instead of `./config.yaml:/config/config.yaml`). Docker now creates `./config/` as a directory on the host when it does not exist, eliminating the Docker directory-creation trap that caused the v1.1.1 bug.

## [1.1.2] - 2026-06-10

### Fixed

- Config load now catches an empty or skeleton `config.yaml` (e.g. created with `touch`) and reports exactly which required fields are missing with a clear instruction to copy `config.example.yaml`.
- README Quick Start warning updated to cover both the directory and the empty-file traps.

## [1.1.1] - 2026-06-10

### Fixed

- Config load now emits a clear, actionable error when `config.yaml` is a directory instead of a file. This happens on a fresh install when Docker bind-mounts a non-existent host path and creates a directory there automatically. The message tells the user to stop the container, delete the directory, create the file from `config.example.yaml`, and start again.
- README Quick Start now warns that `config.yaml` must exist as a file on the host before starting the container.

## [1.1.0] - 2026-06-10

### Added

- Dashboard Settings page to edit the app-managed `config.yaml` live — sync interval, dry run, history retention, log level, TLS, hosts, and per-domain scope — without SSH. Each save writes a timestamped backup. TLS listener and database path changes are saved but require a container restart.

### Changed

- Settings page no longer renders password fields; passwords must be set and maintained in the `.env` file as `${ENV_VAR}` references, which are preserved on save.
- `config.yaml` is now mounted writable in the Docker Compose examples so the dashboard can save validated settings and create timestamped backups.
- Dashboard footer now shows version `1.1.0` and the updated Settings page attribution text.

## [1.0.0] - 2026-06-10

### Added

- Blocked services sync (a sixth sync domain): mirrors the primary's blocked-service IDs and their schedule to followers, with drift detection on the Drift page.
- Light/dark theme toggle in the dashboard header. The choice is remembered per browser and otherwise follows the system preference.
- HTTPS for the dashboard, enabled by default. A self-signed certificate is generated under the data directory when none is provided; a user-supplied PEM cert/key can be set via `tls.cert_file`/`tls.key_file` (or `TLS_CERT_FILE`/`TLS_KEY_FILE`). TLS can be disabled with `tls.enabled: false` when terminating TLS at a reverse proxy.
- App version shown in the dashboard footer.

### Changed

- Hosts that do not expose the `blocked_services/get` endpoint (older AdGuard Home versions) are detected gracefully: the blocked-services domain is skipped for them without marking the host unreachable or affecting other domains.

## [0.1.0] - 2026-06-10

### Added

- Initial AdGuard Sync implementation scaffold.
- Config validation, AdGuard API client, pure diff engine, SQLite persistence, sync engine, scheduler, FastAPI dashboard/API, container files, CI, and release workflow.
- Tolerant AdGuard API parsing for `null` list fields returned by some versions.
- Expandable Drift page details comparing primary and follower values.
- Automatic 14-day sync history retention with related change/drift purge.
- Status page host health for configured primary/follower AdGuard hosts, plus project footer links.
- Dashboard Sync now button now renders a readable result and refreshed status tables instead of raw API JSON.
