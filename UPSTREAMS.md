# Upstream dependencies

Every pinned version in this repo, where it comes from, and what to watch for.

Two moving parts handle the automation:

- Dependabot auto-bumps the two things it can parse here: GitHub Actions versions in `.github/workflows/*.yml` and the diagram tools in `docs/images/`. It groups non-major bumps on one Monday PR, and the bumps ship with the next release.
- [`.github/workflows/label-major-bumps.yml`](.github/workflows/label-major-bumps.yml) adds the `breaking-candidate` label to any Dependabot PR crossing a major-version boundary. That label fires [`.github/workflows/claude-breaking-review.yml`](.github/workflows/claude-breaking-review.yml), which has Claude read the upstream changelog, grep this repo for the specific symbols flagged, and comment with a `REAL / NOT / UNCLEAR` verdict.

Dependabot does not read bash scripts, so the two Docker image tags encoded as `${VAR:-default}` inside `docker-stack-vm.sh` are **hand-bumped**. The monthly [`.github/workflows/external-upstream-watch.yml`](.github/workflows/external-upstream-watch.yml) opens a GitHub issue when the one externally-blocked item is ready (Debian starts signing cloud images). For the other image tags, this file is the companion recipe: each section below has the source link, the breaking signals, and the hand-bump steps.

## Container images (hand-bumped)

The following tags live inside `docker-stack-vm.sh` as `${VAR:-default}` bash defaults. Dependabot cannot parse these; a bump is a one-line edit per variable followed by a shellcheck pass.

### `fnsys/dockhand`

- **Pinned at:** `DOCKHAND_TAG` default (currently `v1.0.62`); image name in `DOCKHAND_IMAGE` (also published as `ghcr.io/finsys/dockhand`).
- **Source:** [`fnsys/dockhand`](https://hub.docker.com/r/fnsys/dockhand) on Docker Hub, [`Finsys/dockhand`](https://github.com/Finsys/dockhand) on GitHub. Business Source License 1.1; each version converts to Apache 2.0 four years after release.
- **Breaking signals:** first boot drives Dockhand through its HTTP API, so any change to these breaks it. Breakage fails closed: Dockhand stays on `127.0.0.1` and `journalctl -u initial-startup` shows the failing call.
  - `GET`/`POST /api/environments` (socket environment)
  - `POST /api/settings/general` (`externalStackPaths`, `defaultTimezone`)
  - `POST /api/environments/{id}/update-check` (`cron`, `autoUpdate`, `vulnerabilityCriteria: more_than_current`)
  - `GET`/`POST /api/notifications` (`type: apprise`, `config.urls`), and `GET`/`POST /api/environments/{id}/notifications` plus `PUT .../notifications/{notificationId}` (a second `POST` for the same channel returns 409)
  - the event types `batch_update_success`, `auto_update_success`, `auto_update_failed`, `auto_update_blocked`, `container_unhealthy`, `container_oom`, `disk_space_warning`, `newer_version_available`, `vulnerability_critical`. Dockhand stores an unknown name and then drops it when it reads the list, so a renamed event fails silently: compare with `NOTIFICATION_EVENT_TYPES` in `src/lib/server/db.ts`
  - which job sends what: the nightly environment update sends `batch_update_success` (failures included) and `auto_update_blocked`; `auto_update_success` and `auto_update_failed` come from per-container schedules (`src/lib/server/scheduler/tasks/`)
  - `POST`/`GET /api/environments/{id}/disk-warning` (`mode: absolute`, `thresholdGb`). It answers success even for a field it ignores, so first boot reads it back. Percentage mode needs a pool size that overlay2 and the containerd image store don't report
  - `POST /api/settings/semver` (`enabled`, `maxBump`, `matchFlavor`, `includePrerelease`; omitted fields are reset)
  - the URL schemes Dockhand can send to: the `switch` in `sendToAppriseUrl` (`src/lib/server/notifications/index.ts`). The wizard refuses any other scheme, so on a bump copy changes into `NOTIFICATION_SCHEMES` in `docker-stack-vm.sh`, the list in `tests/test_first_boot.py` and the README's formats answer. A scheme Dockhand gains and the wizard lacks is one it wrongly refuses
  - the `discord://ID/TOKEN` URL form. The wizard converts Discord's `https://` webhook URL to it, because Dockhand can't send to the `https://` one
  - `POST /api/stacks/scan` and `/api/stacks/adopt`, and `GET /api/stacks/sources`. `dockhand-adopt.service` keeps using these and `GET /api/environments` after first boot, so a Dockhand update on an existing VM can break automatic adoption too. `journalctl -u dockhand-adopt` then says so
  - `POST /api/auth/login`, `/api/auth/tokens` (needs the login's cookie and the password) and `/api/auth/logout`, for the API token. A failure here only turns automatic adoption off
  - the CPU its image needs. v1.0.62 exits at once on a CPU without x86-64-v2, which is why `cpu_check` in `docker-stack-vm.sh` sets the VM's CPU type. Running the first-boot script in a container on a modern host doesn't show this, so on a bump build a VM with the script and wait for port 3000
  - `GET`/`POST /api/users`: creating the first user without a session while no admin exists, and that user becoming Admin
  - `PUT /api/auth/settings` (`authEnabled`)
  - anonymous API requests returning 401 once authentication is on
  - the `DATA_DIR` and `STACKS_DIR` environment variables, and the 8-character password minimum the wizard mirrors
- **Bump by hand:** change `DOCKHAND_TAG`, then render the heredocs and run `initial-startup.sh` against the new image on a scratch Docker host to confirm first boot still completes with no `WARNING` lines, and that a new folder in `/opt/stacks` gets adopted. `tests/test_first_boot.py` uses a stand-in API, so it can't tell you the real one changed. On existing VMs, use Dockhand's own self-update, then set the same tag in `/opt/dockhand/compose.yaml`.

### `louislam/dockge`

- **Pinned at:** `DOCKGE_TAG` default (currently `1.5.0`). Optional: only installed when chosen in Advanced settings.
- **Source:** [`louislam/dockge`](https://hub.docker.com/r/louislam/dockge) on Docker Hub, [GitHub releases](https://github.com/louislam/dockge/releases)
- **Breaking signals:** major-version bumps; data-model changes documented in the release notes under "Migration" or "Breaking". Dockge's stack-folder layout is stable, but the UI auth model has moved before.
- **Bundled Compose:** Dockge runs its own copy of Docker Compose (v2.34.0 in 1.5.0), not the VM's `docker-compose-plugin`. When the two versions compute different `com.docker.compose.config-hash` values, a `docker compose up` from either side recreates every container the other side last created. On a bump, compare `docker exec dockge docker compose version` with `docker compose version` on the VM.
- **Bump by hand:** change the `DOCKGE_TAG` default, re-render `dockge-compose.yml` locally with the heredoc. On existing VMs, edit the tag in `/opt/stacks/dockge/compose.yaml` and `docker compose up -d` there.

## Non-container upstreams

### Debian 13 `nocloud` cloud image

- **Pinned at:** not pinned; downloaded from `cloud.debian.org/images/cloud/trixie/latest/debian-13-nocloud-$(arch).qcow2` on every run
- **Verified against:** published `SHA512SUMS` at the same path. GPG signature verification is not done; the Debian cloud team does not sign per-distribution images consistently. The monthly `external-upstream-watch` workflow checks for a signature file to appear.
- **Breaking signals:** a next-release name change (`trixie` → whatever the next stable codename is) would need the URL template updated. SHA512 verification fails hard on any mismatch, so a corrupt or substituted image won't silently install.
- **Bump by hand:** nothing to do unless Debian changes the release codename, in which case update `URL` in `docker-stack-vm.sh`.

### GitHub Actions

- **Pinned at:** inside `.github/workflows/*.yml` (`actions/checkout@v7`, `ludeeus/action-shellcheck@2.0.0`, `anthropics/claude-code-action@v1`)
- **Source:** each action's own GitHub repo.
- **Breaking signals:** `v1` → `v2` major on `claude-code-action` is the one most likely to actually require changes (prompt / input renames).
- **Auto-tracked:** yes, by Dependabot (`github-actions` ecosystem). Non-major bumps group on a Monday PR; majors land solo and get labelled `breaking-candidate` by `label-major-bumps.yml`.

### Diagram tools (`docs/images/`)

- **Pinned at:** `docs/images/package.json` and `package-lock.json`: `@mermaid-js/mermaid-cli` 12.2.0, `mermaid` 12.3.0 (an npm `overrides` entry) and `puppeteer` 25.19.0.
- **Used for:** rendering the README diagrams with `docs/images/render.sh` (see CONTRIBUTING.md, "Images and diagrams"). Nothing here runs on a Proxmox host or in the VM.
- **Breaking signals:** a Mermaid release that changes layout, the `classic` look or label wrapping shows up as different SVGs after a re-render; `postprocess.py` refuses to build the theme-aware SVG if the light and dark renders stop matching outside their stylesheet.
- **Bump by hand:** change the versions in `docs/images/package.json`, run `npm install --package-lock-only` in `docs/images/` to refresh the lock file, run `docs/images/render.sh`, and check every diagram again at phone width in both themes. Dependabot (`npm` ecosystem, `docs/images/`) opens the same bump in the development repository; do it by hand only when you need it sooner.

## How to add a new pinned dep

1. Add the `VAR="${VAR:-default}"` line to `docker-stack-vm.sh`.
2. Add a section here with a source link, breaking signals, and a bump-by-hand paragraph.
3. If the dep is externally-blocked on an upstream issue (like Tecnativa PR #183), add a check step to `.github/workflows/external-upstream-watch.yml` so a bump candidate shows up as a GitHub issue when the upstream is ready.

If a dep ever gains a form Dependabot can parse (a Dockerfile, a package manifest, a compose file), ask the maintainers to add that ecosystem to the Dependabot setup instead of hand-bumping.
