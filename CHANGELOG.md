# Changelog

All notable changes to **gravitee-stacker** are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.13.1] — 2026-12-24

### Fixed
- **Port conflicts between Docker Compose and kind stacks.** Compose tools saw a kind cluster (or any
  non-compose holder) only as "(no compose project)", and `down_conflicting=true` then ran a no-op
  `docker compose down` that reported success — and launched the stack into the occupied port. Now one
  shared detector (`runner.port_holder`) names the holder — compose project, stacker kind cluster
  (APIM / AM / the long-lived hybrid gateway), foreign kind cluster, standalone container or non-Docker
  process — with a `stop_with` hint, and `apim_up` / `am_up` / `gamma_up` / `quicksetup_up` refuse
  (nothing stopped, nothing started) when a holder isn't a compose stack.
- **`helm_up()` no longer moves to another port band silently** when its canonical ports are taken: like
  the compose tools it returns `port_conflict` and lets the user choose (stop the other stack, or a named
  instance). Named instances still auto-allocate. `hybrid_up` names what holds its ports.

## [0.13.0] — 2026-12-24

### Added
- **Discoverability: clients now know every deployment type and feature up front.**
  - The server sends a capability map as its **MCP instructions** (deployment types, built-in
    features per product, workflows, and the rule "use a feature, don't hand-roll a service").
  - New **`stacker_capabilities`** tool: the full catalog, including your custom overlays in
    `~/.gravitee/stacker-features` (general-purpose ones described, ticket repros by name).
  - One source of truth: `FEATURE_INFO` per product + `gravitee_stacker/catalog.py`. The README's
    new **At a glance** section is generated from it, and CI fails if the README, the server
    instructions or an up-tool docstring drifts from the code.
  - Fix: `apim_up`'s feature list never mentioned **`mailpit`** (so clients set up mail capture by
    hand); `am_up` / `gamma_up` now lead with their built-in features too.
- **`helm_*` — self-hosted APIM on a local kind cluster with the official Helm chart.**
  `helm_up` / `helm_wait` / `helm_status` / `helm_list` / `helm_logs` / `helm_upgrade` / `helm_down`.
  Reproduce Kubernetes/Helm customers and test their values (`values_file` layered on stacker's base
  values). One kind cluster per instance on the same coexist port bands as `apim_up`; background
  provisioning with a readiness-aware wait; stop keeps data (persistent volumes), `volumes=True`
  deletes the cluster. Chart version = APIM version, APIM 4.1+. The chart's Bitnami subcharts stay off
  (official Mongo/Elasticsearch images instead); locally cached images are preloaded into the node
  (works around `kind load` failing on Docker Desktop's containerd store). Up-records persist to disk.
- **`backend="helm"` on `apim_tf_plan` / `apim_tf_apply` / `apim_tf_destroy` / `apim_tf_seed`.**
- **Fix (pre-release): the APIM console on kind couldn't log in** — it bootstrapped to the chart default
  `installation.api.url` (`https://apim.example.com`). Base values now set the installation API,
  console and portal URLs (and `api.portalURL`) to the localhost ports. Found by comparing with the
  APIM self-hosted Helm docs; console login + portal verified in a browser on 4.14.16.
- **AM on kind: `product="am"` on every `helm_*` tool** — the official `graviteeio/am` chart, AM 4.0+,
  gateway/management API/console on 8092/8093/8094 (+coexist bands), Mongo on a persistent volume,
  stacker-owned NodePort Services (the AM chart can't pin nodePorts), `mongo.uri` for every repository
  and the default data plane (as documented), console URLs wired for localhost. Resume pings Mongo before restarting AM (its
  management API otherwise hangs ~5 min after a node restart).
- **`hybrid_*` — a Next-Gen Cloud hybrid gateway on kind, connected to YOUR Gravitee Cloud.**
  `hybrid_up` / `hybrid_wait` / `hybrid_status` / `hybrid_logs` / `hybrid_down`. Requires your own
  Cloud account, the hybrid gateway's Cloud token (from a file → a Kubernetes Secret, never printed)
  and license; nothing is bundled. Gateway + Redis only; `gateway_port` must match an HTTP domain
  registered on the gateway in Cloud. Readiness reports `cloud: connected` from `/_node/health`.
  `gamma=True` targets a Gravitee **Gamma** control plane (sets `gamma.enabled`; 4.12+).
  **Long-lived and protected:** not part of "down all stacks" — `helm_list` lists hybrid gateways
  separately (`cloud_hybrid_gateways`), the server instructions say so, and `hybrid_down` needs
  `confirm=True`. Default `gateway_port` is **7082** (internal 17082), outside every APIM/AM band and the Kafka ports, so repro stacks never
  collide with it (register `localhost:7082` on the Cloud gateway).
  Credentials: `cloud_gateway="<name>"` → `~/.gravitee/cloud/<name>.token` + `<name>.license.key`; with
  nothing given and a single saved gateway, it's used automatically; `cloud_token_file=` still works.
- `config_status` treats running stacker kind clusters as up; `doctor` reports kind/helm/kubectl.

Verified end to end on 4.14.16: up → healthy (~2.5 min) → Terraform seed (gateway 200 with key / 401
without) → stop → resume → seeded API still served → `helm_upgrade` with a values file applied →
delete (tf state reset).
AM verified end to end on 4.14.2 (ready ~100 s → domain + app → gateway client_credentials token 200
→ stop/resume ~80 s with data kept → values-file upgrade → delete) and 4.6.35; charts render 4.0–4.14.
Hybrid verified live against Gravitee Cloud on 4.12.17: healthy in ~1.5 min, license + 14 APIs
synced from Cloud, Cloud reporter started, `cloud: connected`; a Cloud-defined keyless API
(`/echo/`) answered 200 through the local gateway → delete.
Dedicated-gateway workflow verified: created a hybrid gateway in the Cloud console (domains
`localhost:8082`, `localhost:28082`), saved its token/license to `~/.gravitee/cloud/`, `hybrid_up()` with
no credential args → Cloud shows it Connected (4.14.16), 14 APIs synced, `/echo/` 200. `gamma=True`
against a classic control plane: still syncs and routes.

### Changed
- Package metadata lists the author by name only (no email address).

### Fixed
- **Tools from Homebrew were invisible when the MCP client is a GUI app.** The Claude desktop app starts
  servers with macOS's minimal PATH (`/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`), so `kind`, `helm`
  and `terraform` in `/opt/homebrew/bin` looked missing — blocking `helm_*` / `hybrid_*` and the
  `apim_tf_*` tools (affected since 0.11). Stacker now appends the standard package-manager dirs that
  exist (Homebrew, MacPorts, Linuxbrew, `~/.local/bin`, `~/bin`) to its own PATH at startup; the
  user's order is preserved.

## [0.12.0] — 2026-12-21

### Added
- **`bridge` APIM feature — classic-hybrid topology, locally.** `apim_up(features=["bridge"])` adds a
  dedicated bridge-server gateway (bridge service on :18092, sync off) and switches `apim-gateway` to a
  data plane that reads its management repository over HTTP (`management.type=http`). This is the path a
  Classic Cloud hybrid customer's remote gateway uses, so classic-hybrid behavior (bridge sync, HTTP-mode
  gateway quirks) reproduces with no Cloud account. EE (requires a license); the bridge port shifts with a
  coexist offset; combine with `redis-rate-limit` for the usual hybrid rate-limit store. Verified live: the
  gateway logs `Repository [MANAGEMENT] loaded by http`, and an API seeded through the management API is
  served by the data-plane gateway via the bridge (200 with key, 401 without).

### Fixed
- **APIM `urls` now include feature endpoints.** `apim_up` / `apim_status` dropped the mailpit,
  alert-engine node API and (new) bridge-server URLs even though the ports were published.
- **A leftover `override.yml` can no longer silently re-apply.** Overrides are deleted on `*_down`,
  but a stop that bypasses stacker (raw `docker compose down`, a crash, a Docker restart) left them
  behind — and the next `*_up` layered them right back on (seen with a Gamma override). Every
  **fresh** `apim_up` / `am_up` / `gamma_up` now drops a leftover override and snapshot before
  assembling the stack. Reconfiguring a *running* APIM with `recreate=True` keeps its override, and
  Terraform state is kept (data-bound: preserved volumes = same data).
- **`config_status` now flags and prunes stale overrides** (and any leftover `tf/` folder) on stopped
  projects, alongside stale snapshots. Its docstring no longer claims overrides persist across down.

## [0.11.0] — 2026-12-21

### Added
- **Terraform automation (`apim_tf_plan` / `apim_tf_apply` / `apim_tf_destroy`) — declarative
  config via the Management API's Automation endpoint.** Point a tool at a folder of resource
  `.tf` files (the `gravitee-io/apim` provider block is generated for you) to stand up APIs,
  applications, subscriptions, etc. on a running stack. Positioned as **seed / declare**, not
  continuous reconcile: `plan` shows drift before any `apply`, and nothing is auto-applied on up.
  - **Auto-selects the provider version** for the running APIM (4.12+→1.2.x, 4.11→1.0.x,
    4.9/4.10→0.5.x) and **floor-gates** APIM <4.9 with a clean message; warns about resources
    that need a newer APIM (portals ≥4.13, authorization ≥4.14, MCP ≥4.13).
  - **State is data-bound:** kept in `~/.gravitee/stacker-config/<project>/tf/` and **reset when
    the instance's volumes are wiped** (`apim_down -v`), since the Mongo data it maps to is gone.
    Your `.tf` config is the durable, version-independent definition — re-apply onto a fresh stack.
  - `doctor` reports the `terraform` toolchain; `config_status` inventories TF state and flags it
    stale (present but its stack is down); shared `TF_PLUGIN_CACHE_DIR` avoids per-project downloads.
- **`apim_tf_seed(pack="demo")` — bundled seed packs.** Populate a fresh stack with realistic data
  in one call (the thing a raw stack lacks, vs. a guided-lab playground). The `demo` pack stands up
  the full governance chain — an API with an API-KEY plan, a consumer application, and a subscription
  with a working key — so the API is immediately callable (`X-Gravitee-Api-Key`). Packs ship in the
  wheel (`gravitee_stacker/tf-packs/`), use core resources only (version-safe), and run through the
  same provider selection + gating; re-seed any fresh stack in one command.

## [0.10.4] — 2026-11-17

### Fixed
- **Gamma: license is now mounted into the gateway too, not just the management-api.** `gamma-license.yml`
  previously mounted the license only into `management_api` (what Agent Management reads), so EE **gateway**
  plugins used by Gamma — e.g. the MCP proxy reactor (`apim-mcp-proxy-reactor`) — refused to load with a
  "not licensed" error. Now it mounts into both `gateway` and `management_api`, mirroring `apim-license.yml`
  and the Kafka stack (which already licensed both). Only applies when a license is resolved; OSS Gamma is
  unaffected.

## [0.10.3] — 2026-09-21

### Changed
- **Config override is now ephemeral, not persistent.** The `<project>/override.yml` written by
  `*_config` applies to the **currently-running** stack (edit → `apply`) and is now **deleted on
  `*_down`**, alongside the compose snapshot. A fresh `*_up` therefore starts from base + features
  and never silently inherits a stale override. Previously it auto-layered onto *every* future up,
  which meant a value captured in one session (e.g. a customer's sharding tag `gravitee_tags`)
  would quietly ride onto every new stack and, for a tagged gateway, make it skip untagged APIs.
  - **For config you want on every stack, use a feature overlay** (`~/.gravitee/stacker-features/
    <stack>-feature-<name>.yml`, passed via `features=[...]`) — that's the persistent layer by design.

## [0.10.2] — 2026-09-21

### Changed
- **Per-project config layout.** Each stack's config files now live in their own subfolder of
  `~/.gravitee/stacker-config/` — `<project>/override.yml`, `<project>/compose-snapshot.yml`,
  `<project>/<service>.gravitee.yml` — instead of scattering as flat `<project>.<kind>` files.
  One stack's files group together. **Legacy flat files migrate automatically on startup**
  (idempotent, never clobbers); nothing to do by hand.

### Added
- **`config_status(prune=False)` — inventory + janitor.** Lists every project's config folder and
  says which stacks are actually **deployed** (ground truth = running docker containers, not
  stacker's own records), flagging **stale snapshots** — a `compose-snapshot.yml` whose stack is
  down (left over from a raw `docker compose down`, a crash, or a pre-0.10.2 build). `prune=True`
  deletes the stale snapshots and any empty leftover folders; your `override.yml` and
  `gravitee.yml` dumps are never touched. Answers "what is currently running, and what's junk?"

## [0.10.1] — 2026-09-02

### Added
- **Read-only full-compose snapshot, auto-produced per stack.** Every `*_up` writes
  `~/.gravitee/stacker-config/<project>.compose-snapshot.yml` — the complete effective compose
  (`docker compose config` YAML): every service / image / port / volume / network + all env,
  fully interpolated from the base compose + feature overlays + license + config override.
  - **Read-only by design** — it's a frozen snapshot, not the config source (regenerating it
    would clobber edits). Config still lives in the editable `<project>.override.yml` diff,
    which survives version/feature/coexist changes. Named `compose-snapshot` (vs `override`)
    and headed with a ⚠ banner so the two files are unmistakable side by side.
  - **No staleness:** refreshed on config `apply`/`reset` and **deleted on `*_down`**, so it
    exists only while its stack is tracked and always matches the live config.
  - `*_config(compose=True)` force-refreshes the snapshot on demand. Opt out entirely with
    `STACKER_COMPOSE_DUMP=0`. New `rendered_compose()` per stack module.

## [0.10.0] — 2026-09-02

### Added
- **Config view/tweak on all three stacks — `apim_config` / `am_config` / `gamma_config`.**
  Surfaces the `gravitee_*` overrides stacker + overlays actually set (fully interpolated) —
  the top overrides layer, not the image's hidden gravitee.yml defaults — to an editable
  `~/.gravitee/stacker-config/<project>.override.yml`. `action="show"` (re)writes it (with
  `full=True` also dumping each service's in-image gravitee.yml so hidden defaults are
  visible); `action="apply"` recreates the config services so edits take effect (volumes
  kept); `action="reset"` reverts. The override file is auto-layered onto every up/recreate
  for the project (a one-line `compose_args` hook), so edits persist until reset. Config is
  startup-time, so "on the fly" means edit → recreate (~20s), not hot-reload. Verified live
  end-to-end on APIM and AM; Gamma validated (show + override merge; apply is the shared path).
- **`mailpit` feature on all three stacks** — local SMTP capture (Mailpit) + `email.enabled`
  on the management-api, so account flows that depend on email (registration, password
  reset, subscription/MFA notifications) are exercisable locally instead of silently
  no-opping. `apim_up(features=["mailpit"])`, `am_up(features=["mailpit"])`,
  `gamma_up(features=["mailpit"])`. Mail lands in the Mailpit web UI (SMTP `:1025` internal).
  Verified live: APIM end-to-end (password-reset mail delivered), AM (`EmailManager`
  initialized against `am-mailpit`), Gamma (same management-api image + config validated).
- **`features` system for AM and Gamma** — `am_up`/`gamma_up` gain a `features=[…]` param
  mirroring APIM's (validated overlay set, `am-feature-*.yml` / `gamma-feature-*.yml`,
  external `~/.gravitee/stacker-features` overlays win over bundled). New `gamma_list`
  already shipped; feature ports shift with the instance (Gamma by offset band, AM by the
  nginx-port delta) so they coexist. `*_down`/`*_logs`/`*_status` carry the instance's
  features so overlay services are cleanly removed (no orphans) and shown.

## [0.9.1] — 2026-08-29

### Added
- **Gamma coexist — named instances.** `gamma_up(instance=…)` now runs several Gamma
  platforms at once. A named instance gets its own project (`gravitee-gamma-public-<name>`),
  volumes, and an auto-allocated host-port band (+20000, +40000). All five host ports **and**
  the baked-in console/CORS URLs are parameterized so they shift together — so a named Gamma
  runs alongside a canonical standalone `apim_*`/`am_*` (Gamma bundles APIM, so same-band
  stacks collide → the offset) or a second Gamma **version** side by side. `gamma_status`,
  `gamma_wait`, `gamma_down`, `gamma_logs`, `gamma_license` all take `instance`; new
  `gamma_list` enumerates tracked instances. Offset allocation probes real port availability,
  so a named Gamma lands on a band nothing else holds. Coexist launches emit the
  browser-cookie-jar warning (open the 2nd console in Incognito). Verified live: two full
  Gamma platforms (default 8082–8086 + `b` 28082–28086) healthy at once, each console bound
  to its own shifted mgmt-api port.

## [0.9.0] — 2026-08-29

### Added
- **Public Gamma platform (`gamma_*`).** A self-contained Gamma stack built from the
  customer-facing docker-compose in the Gravitee docs — public Docker Hub images
  (`graviteeio/*`, `graviteeio/gamma-ui`), **no ACR, no license required**. Tools:
  `gamma_up` / `gamma_wait` / `gamma_status` / `gamma_down` / `gamma_logs`. Vendored as
  `gamma-compose.yml` (+ optional `gamma-license.yml` overlay), version-parameterized,
  project-isolated, with healthchecks so status/wait work.
- **License inspectors `apim_license` + `gamma_license`.** Surface a running stack's
  entitlements (tier / packs / features / expiry) from the management-api node license
  endpoint — so "is it my license / why is this module greyed out?" is one call. Backed by
  a generic `runner.read_stack_license(project)`.

### Removed
- **The Gravitee-internal Gamma SDK path (`stack_*`).** Superseded by the public `gamma_*`
  family, which needs none of its private dependencies. Dropped `stack_up`, `stack_status`,
  `stack_wait`, `stack_setup`, `stack_down`, `stack_logs`, `stack_ports`,
  `stack_install_daemon`, `stack_uninstall_daemon`, the `state` module, and the
  `run.sh`/`GAMMA_STACK_DIR`/ACR plumbing in `runner.py`. **`stack_preflight` stays** (it's
  the APIM/AM guided-launch helper, unrelated to the SDK). `GAMMA_STACK_DIR`, `ESM_MESH`,
  and `REGISTRY` env vars are no longer used; `GAMMA_MCP_STATE_DIR` still applies.

## [0.8.7] — 2026-08-20

### Added
- **`quicksetup_up(fetch=False)`** reuses the on-disk workdir as-is — no re-clone, no
  autofix re-apply — so local edits (instrumentation, tweaks) are preserved across runs.
  `fetch=True` (default) still re-fetches upstream but now WARNS when it overwrites an
  existing workdir. Fixes the silent loss of workdir edits, making quicksetups usable for
  investigation. New `quicksetup.reuse()` / `workdir_present()`.

### Fixed
- **User feature overlays can reference `${APIM_LICENSE}`.** `_env` only defined it for
  kafka / alert-engine / an explicit license, so a plain-default overlay mirroring the
  built-in `apim-license.yml` failed `docker compose config` with "empty section between
  colons". `_env` now ALWAYS defines `APIM_LICENSE` (resolved license or the conventional
  path). `apim_up`'s custom-overlay note documents the portable vars overlays may use.
- **`apim_plugin_search` empty results no longer read as "doesn't exist".** A zero-result
  response now carries a `no_results_note`: the catalog only covers the artifact families,
  and NODE-level plugins (`gravitee-node-*`: cluster/cache standalone, DSP sync) are
  bundled in the images (use `apim_plugin_bundled`), not published to the catalog.

### Changed
- **`apim_up` reconfigures a running instance in place.** When the requested
  version/variant/features DIFFER from what's running and `recreate=True`, it does the
  down+up (volumes kept) in ONE call instead of returning `already_running` — the fast
  path for config iteration. The `already_running` response now surfaces `running_config`
  vs `requested_config` + `same_config` so the diff is visible.

## [0.8.6] — 2026-08-19

### Added
- **`apim_wait` / `am_wait` / `stack_wait` — readiness-aware waits.** The tool launches
  stacks asynchronously but previously offered only a one-shot `*_status`, so agents
  hand-rolled `while ps -p <pid>; do sleep 20; done` loops with 30-minute deadlines —
  and watched the launcher PID, which dies right after `up -d`, *before* the stack is
  healthy. The new `*_wait` tools poll REAL container health (the existing `overall`
  verdict) at a short interval and return the MOMENT it flips to `healthy`; they fail
  FAST on a non-zero launcher exit (`failed`), nothing running (`down`), or an
  unreadable stack (`error`, e.g. never started) instead of burning the cap.
  `timeout_seconds` is a SAFETY CEILING, not a fixed sleep (raise it for a first-ever
  cold pull; `stack_wait` defaults higher since Gamma's first build is slow). The
  `*_up` results and docstrings now steer to these ("do NOT write your own sleep loop").
  The wait loop tolerates a transient probe hiccup after a first good read (retries to
  the cap) rather than crashing.

## [0.8.5] — 2026-08-19

### Fixed
- **`stack_preflight` no longer offers an impossible coexist path for kafka (bug).** On a
  port conflict (and in the already-running branch), the message template always suggested
  "coexist mode (a named instance on shifted ports)" even though the `options` dict
  correctly omitted it for kafka — so an agent trusting the prose over the structure would
  offer a path that can't work. Both messages now branch on `can_coexist` and, for kafka,
  state *why* coexist is unavailable. Added `can_coexist` to the payloads.

### Changed
- **Custom feature overlays are now discoverable at the MCP surface.** The
  `~/.gravitee/stacker-features/` mechanism (drop an `apim-feature-<name>.yml`, override
  the dir with `APIM_FEATURES_DIR`, a user overlay shadows a bundled one, overlays survive
  upgrades because they live outside the package) was documented only in a Python docstring
  that never reached the client. Added a "Custom overlays" paragraph to `apim_up`, enriched
  the unknown-feature error to point at `features_dir()` (and return it as a field), and
  cross-referenced it from `apim_plugin_add` as the answer to "how do I mount an extra file
  into the gateway".
- **The kafka single-instance restriction now states its mechanism, not just "fixed
  ports".** "Fixed ports" invited the wrong inference that a port offset would help; the
  `apim_up` block message and variant docstring now cite the real blocker — fixed
  `*.kafka.local` certs + literal broker ports (9091, 9093–9096) that a port offset can't
  reconcile.

## [0.8.4] — 2026-08-18

### Added
- **Coexist cookie-jar disclaimer.** Running two APIM consoles in one browser silently
  shares a login: browser cookies are host-scoped, not port-scoped, so `localhost:8084`
  and `localhost:28084` share one jar and the console auth cookie (`Auth-Graviteeio-APIM`)
  is overwritten on each sign-in. `apim_up` now emits a `warnings` note whenever it starts
  a coexist instance (offset > 0), advising Incognito / a separate browser profile for the
  second console. Documented in the README's multiple-stacks section.

### Changed
- **Packaging: wheel is robustly clean.** Removed `artifacts = ["*.yml", …]` from the
  wheel target — Hatchling already ships tracked non-`.py` assets under `packages` and
  respects `.gitignore`, so the extension glob was the only thing force-including
  git-ignored scratch overlays into local builds. Released wheels (built from a clean tag
  checkout) were already unaffected. Added a `.gitignore` guard against scratch overlays
  (`apim-feature-<ticket>`/`mcd*`, `otel-collector-*`) landing in the package dir.

## [0.8.3] — 2026-08-13

### Changed
- Docs/notes only. Completed the `ee-with-alert-engine` gotcha note with the remaining
  reference details from the end-to-end writeup: config quirks (`frontend`/`storage`
  external:true must pre-exist; AE healthcheck baked into the image, not compose-overridable;
  `./.plugins` inert for AE; AE has no Mongo/ES dependency by design; alerts are manual
  console work) and diagnostic signals (`Register trigger` = reached engine; alert HISTORY
  populated = evaluated; `Channel is ready`/`Events successfully sent.` = bootstrap/heartbeat
  only, not event flow). `quicksetup_up`'s `port_conflict` message now notes that
  `down_conflicting` STOPS the running stack (data volumes kept, but no longer running).

## [0.8.2] — 2026-08-03

### Fixed
- **`apim_list` now reflects reality, not just run-records.** It was blind to quick-setups
  and reported stale records as authoritative (e.g. a tracked instance shown "down" while
  a `gravitee-qs-*` quick-setup actually held 8082–8085 — trusting it and running `apim_up`
  would port-conflict with no explanation). `apim_list` now also returns
  `other_stacks_on_apim_ports`: any Docker project holding the canonical APIM ports that
  isn't a tracked instance, with a note to use `stack_preflight`.
- **`apim_up` warns before taking over an existing instance with a different version.** When
  the requested version differs from the instance's last-tracked one on EXISTING volumes it
  now reports `version_change` and warns — and for a **downgrade** (an older management-api
  against Mongo data written by a newer one), it warns loudly to `apim_down(volumes=True)`
  first. Previously it silently reused the volumes across a downgrade.

### Added
- **`apim_down(instance, volumes=True)`** (`down -v`) — wipe an instance's data, e.g. for a
  clean version downgrade. Volumes are still preserved by default.

## [0.8.1] — 2026-08-03

### Added
- **Alert Engine ops tooling** (from live end-to-end testing that confirmed the feature
  works — evaluation + notification + webhook delivery — on APIM 4.12.13 + AE 3.0.2):
  - `apim_alert_engine_fix(instance)` — restarts the gateway to fix the **fresh-volume
    bug**: on a cold Mongo the gateway caches `installation=null` (the mgmt-api hasn't
    written the installation record yet), so every console alert's auto-injected
    `installation EQUALS <uuid>` filter silently drops every REQUEST event — no error, alert
    history just stays empty. `apim_up` now detects fresh volumes + alert-engine and warns;
    a `FEATURE_GOTCHAS` entry surfaces on `apim_up`/`quicksetup_list`.
  - `ae_log_level` / `ae_trigger_dump` — drive the AE node API (`/_node/logging`,
    `/_node/triggers`) so you can flip AE to DEBUG and diff a trigger's `filters` vs an
    event's `properties` (how the fresh-volume bug was found). The overlay now publishes the
    AE node API (18072, offset-aware) and binds it to `0.0.0.0` (AE defaults to 127.0.0.1).

### Fixed
- **False readiness signal corrected.** `Events successfully sent.` in the gateway log is
  only 5s node-heartbeat/monitor traffic — it does NOT prove request events reach AE (the
  earlier v0.8.0 note claimed it did). Real signals documented: gateway `processor-alert in
  processor chain post-platform`; AE `Received alert event ... type=REQUEST` →
  `DampeningState` → `Fire a new notification` → `Webhook sent!`.

## [0.8.0] — 2026-08-03

### Added
- **`alert-engine` feature** — Gravitee Alert Engine on ANY curated APIM stack (not just
  the quick-setup). Adds an `apim-alert-engine` service on the shared `storage` network and
  wires the gateway + management-api AE connector to it **container-to-container**
  (`ws_discovery=false`, endpoint `http://apim-alert-engine:8072/`). This is exactly what
  the upstream `ee-with-alert-engine` quick-setup can't do — there AE has no `networks:`
  key (isolated on the default net) and `ws_discovery=true` makes the gateway chase AE's
  announced, unroutable container IP, so events never arrive. **Requires an EE license**
  (gated). AE image version auto-tracks the gateway's bundled `alert-engine-connectors-ws`
  (APIM 4.12→AE 3, 4.11→2.3, ≤4.10→2; override with `AE_VERSION`). The AE image's false-401
  healthcheck is disabled so status isn't stuck `partial`. **Verified live:** the gateway's
  AE connector logs `Events successfully sent.` continuously with a stable channel — the
  event stream the quick-setup never established.
- **External feature-overlay dir** — custom/experimental features now live OUTSIDE the
  package: an `apim-feature-<name>.yml` in `~/.gravitee/stacker-features/` (or
  `APIM_FEATURES_DIR`) is usable via `apim_up(features=["<name>"])`, and takes precedence
  over a bundled overlay of the same name. So you never author experiments in the installed
  package (which is what let scratch files accumulate there).

### Changed
- **Package hygiene** — removed accumulated experimental scratch (ticket-numbered configs,
  custom overlays, otel-collector configs) from the `gravitee_stacker/` package dir; the
  wheel now ships only real tool assets. (Moved to `~/gravitee/stacker-scratch/`, not
  deleted.)
- **`ee-with-alert-engine` gotcha note rewritten** — it wrongly claimed the gateway
  "streams events" to AE; in fact AE never receives events in that config (root-caused to
  the missing network + `ws_discovery=true`). Now marked `broken` for AE testing, pointing
  at `apim_up(features=["alert-engine"])` instead.

## [0.7.3] — 2026-07-28

### Changed
- Docs/workflow only, for the repo going **public**. An audit found no leaked secrets
  (the bundled kafka `.jks` are public demo certs; nothing sensitive in the tree or git
  history). Marked the **Gamma stack (`stack_*`) clearly as Gravitee-internal** — it wraps
  the private `gravitee-gamma-modules-sdk` repo + private registry and can't be repointed
  at the public `gravitee-api-management/gravitee-gamma` source, so it won't work outside
  Gravitee; everything else (APIM/AM/quick-setups/plugins/features) runs on public
  resources. Dropped the now-false "this repo is private" wording from the README and the
  release workflow.

## [0.7.2] — 2026-07-28

### Fixed
- **Fresh installs broke on `mcp` 2.0.** The dependency was unpinned (`mcp>=1.28.0`); mcp
  2.0.0 removed `mcp.server.fastmcp` (which this server imports), so a clean
  `pip install` / `pipx install` (and every CI `test` job) resolved 2.0 and failed at
  import with `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. Capped at
  `mcp>=1.28.0,<2`. (Existing editable dev installs already on mcp 1.x were unaffected —
  only fresh resolutions hit it.)

## [0.7.1] — 2026-07-23

### Fixed
- **Data-loss-class bug: `stack_preflight` could report "clear" for ports held by an
  already-running stack**, and `apim_up`/`am_up` could then recreate its gateway +
  management-api out from under the user. Two root causes, both "is it up?" answered by
  the wrong signal:
  - `detect_conflicts`/`conflict_on` deliberately skip ports held by the *target's own*
    project (to allow idempotent re-up), so a running `default` stack read as no-conflict
    → "clear".
  - the up-guards used `is_up_running`, which tracks the detached `up -d` launcher process
    — dead the moment launch completes — so a genuinely-running stack read as absent.
  Fix: a container-based `runner.project_running_containers()` (docker label + running
  status) is now the authoritative check. `stack_preflight` returns a new **`running`**
  status (with `inspect` / `down_first` / `coexist` options) when the target stack is up,
  and the `apim_up`/`am_up` guards refuse with `already_running` (never recreate).

## [0.7.0] — 2026-07-22

### Added
- **`debug-logging` feature** — mounts a bundled `logback-debug.xml` over the gateway's and
  management-api's `config/logback.xml`, putting `io.gravitee` at `DEBUG` (third-party
  loggers stay at WARN so the output is readable). The images hardcode their log levels
  with no env var to flip them, so replacing the file is the supported route (per the
  Gravitee "Debug Logging" docs). Deliberately a minimal STDOUT-only config rather than a
  version-pinned copy of each component's file — this tool reads logs via
  `docker compose logs`, so the upstream rolling *file* appender adds nothing.
- **Default features** — `apim.DEFAULT_FEATURES` is layered onto **every** deploy, with
  `debug-logging` as the first member. Opt out per-deploy with a `-` prefix
  (`features=["-debug-logging"]`) or machine-wide with `APIM_DEFAULT_FEATURES=""`.
  `apim_up`/`apim_status` report the resolved feature list.

### Changed
- **Behaviour change:** new APIM deploys now log at `DEBUG` by default (see opt-out above).

## [0.6.0] — 2026-07-21

### Added
- **APIM plugin management** (`apim_plugin_*`) — add any Gravitee plugin to the curated
  APIM stack, per Gravitee's documented approach (a per-instance `plugins-ext` dir
  bind-mounted into the gateway + management-api, `gravitee_plugins_path_1`, recreate to
  load). New `plugins.py` + six tools:
  - `apim_plugin_search` — the **catalog** from download.gravitee.io (the S3 bucket is
    listable with `Accept: text/xml`, as the site's own browser does); covers OSS **and**
    APIM EE plugins, with latest versions.
  - `apim_plugin_info` — downloads a plugin and reads the APIM version it was **built
    for** from the embedded `pom.xml` (`gravitee-apim.version`, else the older
    `gravitee-gateway-api.version`) — a real compatibility signal, since a plugin's
    version is its own line.
  - `apim_plugin_bundled` — lists what's **bundled** in an image (`ls plugins/`).
  - `apim_plugin_add` (name+version or a download.gravitee.io URL → `plugins-ext` +
    gateway reload), `apim_plugin_list`, `apim_plugin_remove`.
  Verified end-to-end: `apim_plugin_add` of the keycloak OAuth2 resource → the gateway
  logs `oauth2-keycloak-resource [4.0.0] has been loaded`. Not covered: plugins that live
  only in private GitHub repos (AM EE IdP/MFA) — no release binary → build-from-source.

### Fixed
- `recreate_gateway` (used by plugin add/remove) now reconstructs a coexist instance's
  shifted host-port band, so reloading a named instance no longer rebinds the canonical
  ports and collides with the default stack.

## [0.5.2] — 2026-07-21

### Changed
- Docs only. Added a **Claude Desktop** wiring section (the desktop app uses a separate
  MCP config from Claude Code) documenting the two macOS GUI-app gotchas — a minimal
  `PATH` (so `docker` isn't found) and TCC blocking `~/Documents`/`~/Desktop`/`~/Downloads`
  (`PermissionError` on the venv) — with fixes: pin `PATH`, and keep the install out of
  protected folders (or grant Full Disk Access).

## [0.5.1] — 2026-07-21

### Changed
- Docs/clarity only (no functional change). Clarified the quick-setup "no coexist"
  boundary in the tool docstrings (`quicksetup_up`, `quicksetup_list`) + module doc: it's
  the *raw runner* that's one-at-a-time; to coexist or **combine** capabilities use
  `apim_up(features=[…])`. README accuracy pass — corrected a stale install pin and the
  Kafka version guidance (verified on 4.12.x), aligned the Cursor snippet on the console
  script, and trimmed duplicated coexist / "what it exposes" prose.

## [0.5.0] — 2026-07-21

### Added
- **Composable APIM features** — `apim_up(features=[…])` layers curated capability
  overlays onto either base (`default` or `kafka`), merged via `docker compose -f`:
  - `prometheus` — a Prometheus that scrapes the gateway's metrics endpoint (UI on :9090).
  - `redis-rate-limit` — points the gateway's rate-limit store at a bundled Redis (internal).
  They combine freely and on either base, so `apim_up(variant="kafka",
  features=["prometheus","redis-rate-limit"])` is a native-Kafka gateway with Prometheus
  scraping and Redis rate-limiting in one stack (verified live end-to-end). This is the
  curated, coexist-safe counterpart to the one-shot `quicksetup_*` configs — reach for
  `features` to *combine* capabilities, `quicksetup_*` for fidelity to a single upstream config.
- **Composed stacks coexist** — feature host ports shift with the instance offset
  (prometheus → 29090 at +20000), so two composed stacks run side by side. `apim_status`
  / `apim_list` now report the active `features`; `apim_logs` tails feature services
  (`apim-prometheus`, `apim-redis`).

### Changed
- The OSS base (`apim-compose.yml`) now declares explicit `storage`/`frontend` networks
  (mirroring the kafka base) so feature overlays attach uniformly on any base. No change
  to its published ports or behaviour.

## [0.4.1] — 2026-07-20

### Added
- **mssql `init-db.sh` auto-fix.** Verifying the download-gated configs surfaced a second
  mssql defect: the bundled `init-db.sh` (which creates the `gravitee` database) calls the
  old `/opt/mssql-tools/bin/sqlcmd` path — gone in the `2019-latest` image (now
  `mssql-tools18`) — and omits `-C`, so with tools18/ODBC18's mandatory encryption the DB
  is never created and management-api fails with `Cannot open database "gravitee"`. This is
  a deterministic, download-free fix, so it's now **auto-applied at fetch** (path + `-C`);
  the JDBC driver stays warn-only (a download). The auto-fix engine now patches any bundled
  file (init scripts, …), not just `docker-compose.yml`.

### Verified
- All download-gated configs work once their requirement is satisfied: **postgresql** and
  **mssql** (JDBC driver in `.driver` → an API persists via JDBC and serves through the
  gateway; mssql's DB auto-creates via the fixed `init-db.sh`), and **keycloak** (the
  `download-plugins-ext.sh` OAuth2 resource plugin → secured API returns `401` with no/bad
  token and validates real Keycloak tokens).

## [0.4.0] — 2026-07-20

### Added
- **Quick-setup gotchas layer + auto-fixes.** A deep-functional sweep of the common
  configs (prometheus, mongodb, opensearch, postgresql, redis-rate-limit, keycloak,
  ee-with-alert-engine) at 4.12.9 found 3 of 7 broken as shipped. The runner now carries
  a curated `GOTCHAS` map: `quicksetup_list` returns `known_gotchas`, and
  `quicksetup_up` / `quicksetup_status` return the relevant `gotcha` (root cause + fix).
  For the two broken configs whose fix is a deterministic, download-free compose edit,
  `quicksetup_up` **auto-applies** it at fetch time and reports it under `autofixes`:
  - `redis-rate-limit`: `gravitee_ratelimit_redis_host` `redis-rate-limit` → `redis_rate_limit`
    (else the gateway throws `UnknownHostException` and rate-limit fails open).
  - `keycloak`: realm mount `/tmp/realm-gio.json` → `/opt/keycloak/data/import/realm-gio.json`
    (KC26 `--import-realm` dir; the legacy `KEYCLOAK_IMPORT` env is ignored, so the realm
    never imported).
  Warn-only for fixes that need a download (postgresql/mssql JDBC driver, keycloak oauth2
  plugin) or are cosmetic (ee-with-alert-engine's false-`unhealthy` healthcheck). Theme:
  for these configs docker `healthy`/`running` ≠ functional.

## [0.3.0] — 2026-07-17

### Added
- **Generic quick-setup runner** (`quicksetup_*`) — fetch and run any of the ~two dozen
  official `docker/quick-setup/*` configs from the APIM repo on demand, instead of
  vendoring them. `quicksetup_list` enumerates the configs at a version; `quicksetup_up`
  does a sparse + blobless depth-1 clone of just the one subdir at the pinned tag
  (~1–2 s), copies it into a local workdir, drops `~/.gravitee/license.key` in when the
  config mounts one, and runs it in the background under project `gravitee-qs-<name>`;
  `quicksetup_status` / `quicksetup_logs` / `quicksetup_down` (with optional `-v`) round
  it out. The fetched README is returned by `quicksetup_up` so any manual steps are at
  hand. Reuses the existing background-process + two-signal-status + port-conflict
  machinery. Runs upstream configs **as-is** (inherits their gotchas); one at a time,
  since they hardcode ports and container names.

## [0.2.0] — 2026-07-17

The tool grew from a single Gamma-stack wrapper into a multi-stack launcher and was
renamed **gamma-stack-mcp → gravitee-stacker** (package `gravitee_stacker`, MCP server
name `gravitee-stacker`, console script `gravitee-stacker`).

### Added
- **Standalone APIM stack** (`apim_*`) — self-contained compose shipped in the tool;
  version pinning (`"latest"` resolves the newest release via `git ls-remote`),
  non-blocking background bring-up, two-signal status, per-service health.
- **APIM `kafka` variant** (`apim_up(variant="kafka")`) — the native-Kafka gateway
  stack, vendored from Gravitee's official `native-kafka` quickstart (demo
  `*.kafka.local` certs + KRaft config), with the documented gotchas designed out
  (no `gio_apim_*` name collisions, a real kafka healthcheck, restart policies,
  trimmed kibana/mailhog/kafka-ui, no fragile host mounts). Requires an EE license.
  `apim_up`'s result includes ready-to-run produce/consume/verify commands.
- **Standalone AM stack** (`am_*`) — self-contained, derived from the official
  `gravitee-access-management` compose with the automation gotchas fixed.
- **Generalized coexist** — named `instance`s let multiple APIM/AM stacks run at once,
  each with its own compose project, data volumes, and auto-allocated port band.
  New `apim_list` / `am_list` enumerate tracked instances.
- **`stack_preflight`** — guided-launch preview: resolves the version, checks ports,
  and returns `start` / `down_conflicting` / `coexist` options without side effects.
- **`doctor`** — one-call readiness check (Docker, license, Gamma SDK).
- **License auto-detection** at `~/.gravitee/license.key` (arg → `APIM_LICENSE` env →
  conventional path → OSS).
- **`APIM_COMPOSE_FILE` / `AM_COMPOSE_FILE`** overrides to bring your own compose.
- Distribution: MIT → **Apache-2.0** (Gravitee copyright); wheel bundles all data
  files; installs + runs from a fresh venv (pipx-ready).

### Changed
- Gamma coexist (host-port remap overlay) was removed — Gamma is canonical-ports-only
  (its consoles hardcode host-routing/`:80`). Coexist is now the APIM/AM instance model.
- Ports are read live from `docker compose config`, so editing a compose's ports is
  reflected in conflict detection and reported URLs (no desync).

### Fixed
- **APIM console "Management API unreachable"** — the console's `MGMT_API_URL` was
  org/env-scoped; corrected to the base `/management/` path (matches Gravitee's own
  reference compose). The related bootstrap-500 was confirmed to be stock APIM behavior,
  not a generator bug.
- **Kafka consume-through-gateway returned 0 messages** — root-caused to the single
  broker: `offsets.topic.replication.factor` defaulted to 3, so `__consumer_offsets`
  could never be created and all consumer-group reads timed out. Pinned it (and the
  transaction-state topics) to 1; group reads now work.
- **Instance port-allocation race** — two instances started in quick succession could
  grab the same port; allocation now also avoids ports/offsets already claimed by
  another tracked instance.
- **Kafka broker crash-loop on the OAuth JWKS placeholder** — the vendored broker
  config now defaults to `sasl.enabled.mechanisms=PLAIN` only (keyless + API-key demo
  flows), with OAUTHBEARER commented out. Kafka eagerly initializes the OAuth validator
  at startup and fatals if `sasl.oauthbearer.jwks.endpoint.url` is a placeholder /
  unreachable host; re-enable it once you have a real JWKS.

## [0.1.0] — initial

- **Gamma demo stack** wrapper (`stack_*`) over the stack repo's `docker/run.sh`:
  non-blocking background bring-up (`Popen`, never `run`), two-signal status
  (up-process liveness + `docker compose ps` health), `stack_setup` / `stack_down` /
  `stack_logs` / `stack_ports`, and `stack_install_daemon` / `stack_uninstall_daemon`
  (which return the sudo command rather than executing it).
