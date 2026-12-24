# gravitee-stacker

An [MCP](https://modelcontextprotocol.io) server that stands up and manages local
Gravitee stacks (Docker Compose and Kubernetes) from your AI assistant (Claude Code, Cursor, Claude Desktop) —
launch any release on command, run several at once, no hand-rolled compose files.

It covers every way L2 meets Gravitee in the field — **Docker Compose** stacks (APIM incl.
native Kafka, AM, the public Gamma platform, any official quick-setup), **Kubernetes via Helm** on
a local kind cluster (APIM and AM, with the customer's own `values.yaml`), **classic hybrid**
(gateway ↔ bridge, no Cloud) and **Next-Gen Cloud hybrid** (a local gateway joined to *your*
Gravitee Cloud) — plus composable features, plugins, Terraform seeding, config tweaking and
side-by-side instances. `debug-logging` is on for every APIM deploy by default (opt out with
`features=["-debug-logging"]`).

<!-- catalog:start (generated from gravitee_stacker/catalog.py — run `python -m gravitee_stacker.catalog --write-readme`) -->
## At a glance

**Deployment types** — what stacker can stand up:

| Type | What | Use it for | Start with |
|---|---|---|---|
| `apim-compose` | Self-hosted APIM on Docker Compose (gateway, management API, console, portal, Mongo, ES). | Most APIM repros: config, policies, plugins, versions. Fastest path; needs only Docker. | `apim_up(version=…, features=[…])  →  apim_wait` |
| `am-compose` | Self-hosted Access Management on Docker Compose (gateway, management API, console, Mongo, nginx). | AM repros: domains, IdPs, flows, MFA, OAuth/OIDC. | `am_up(version=…, features=[…])  →  am_wait` |
| `gamma-compose` | The public Gravitee Gamma platform (Agent / Authorization / Event / Edge Management on APIM). | Gamma features: AI agents, MCP servers, AuthZ, event management. | `gamma_up(version=…, features=[…])  →  gamma_wait` |
| `quick-setup` | Any official APIM docker/quick-setup/* config (keycloak, postgresql, opensearch, …) as shipped upstream. | Reproducing a customer who followed a specific upstream quick-setup. Prefer apim_up features to MIX capabilities. | `quicksetup_list(version) → quicksetup_up(name)` |
| `apim-helm-kind` | Self-hosted APIM on a local kind cluster with the official graviteeio/apim Helm chart. | Kubernetes/Helm customers and testing THEIR values.yaml (values_file is layered on top). | `helm_up(version=…, values_file=…)  →  helm_wait` |
| `am-helm-kind` | Access Management on kind with the official graviteeio/am Helm chart (AM 4.0+). | AM customers on Kubernetes/Helm; testing their AM values. | `helm_up(product="am", version=…, values_file=…)  →  helm_wait(product="am")` |
| `classic-hybrid` | Classic hybrid: a data-plane gateway pulling config over HTTP from a bridge server. No Cloud needed. | Classic Cloud / bridge customers (gateway ↔ bridge sync, management.type=http). | `apim_up(features=["bridge"])  (EE license)` |
| `nextgen-cloud-hybrid` | A Next-Gen Cloud HYBRID gateway on kind, connected to the USER'S OWN Gravitee Cloud. | The user's standing Cloud data plane + Cloud-connection issues (token, sync, reporting). Long-lived: not part of 'down all stacks'. Needs the user's Cloud gateway token + license; default port 7082. | `hybrid_up(cloud_gateway="<name>")  →  hybrid_wait` |

**Built-in features** — pass them in the up tool's `features` list (e.g. `apim_up(features=["mailpit", "prometheus"])`); they combine freely:

| Product | Feature | What it adds | Host port | Notes |
|---|---|---|---|---|
| apim | `prometheus` | Prometheus scraping the gateway's /_node/metrics (Prometheus UI on host :9090). | 9090 | — |
| apim | `redis-rate-limit` | Gateway rate-limit store moved to a bundled Redis (internal, no host port). | — | — |
| apim | `debug-logging` | DEBUG logs from gateway + management API. ON BY DEFAULT; opt out with '-debug-logging'. | — | on by default |
| apim | `alert-engine` | Gravitee Alert Engine wired to the gateway (EE license). Restart gateway once after a fresh volume. | 18072 | EE license |
| apim | `mailpit` | Local SMTP capture (Mailpit): APIM email notifications + portal sign-up/reset mails land in a web UI on :8025. | 8025 | — |
| apim | `bridge` | Classic-hybrid topology: gateway pulls config over HTTP from a bridge server (:18092) — no Cloud (EE license). | 18092 | EE license |
| am | `mailpit` | Local SMTP capture (Mailpit) so registration / forgot-password / MFA-by-email flows work; web UI on :8029. | 8029 | — |
| gamma | `mailpit` | Local SMTP capture (Mailpit) for platform emails; web UI on :8027. | 8027 | — |

**Workflows** on a running stack:

- **lifecycle** — apim_down / am_down / gamma_down / quicksetup_down / helm_down stop a stack (data kept; volumes=True wipes it) — hybrid_down needs confirm=True. helm_upgrade re-applies values or changes version on kind. apim_latest_version / am_latest_version resolve the newest release.
- **coexist** — Run several stacks at once: pass instance='<name>' (ports shift +20000/+40000). Ask the user before choosing coexist over stopping a conflicting stack — stack_preflight returns that choice. Compose and kind stacks share host ports; a port_conflict reply names the holder and how to free it (stop_with) — down_conflicting only stops compose stacks.
- **plugins** — apim_plugin_search / _info (built-for version) / _bundled / _add / _remove / _list — add catalog plugins to a running APIM.
- **config** — apim_config / am_config / gamma_config — see and edit the rendered gravitee_* overrides on a running stack (compose snapshot written on every up; config_status inventories the files).
- **terraform** — apim_tf_plan / _apply / _destroy / _seed — declarative config via the Automation API (compose or backend='helm'); seed packs give ready-made content.
- **licenses** — apim_license / gamma_license — show entitlements on a running stack. License file: ~/.gravitee/license.key.
- **alert-engine** — apim_alert_engine_fix, ae_log_level, ae_trigger_dump — for stacks with the alert-engine feature.
- **health** — doctor (tooling), stack_preflight (ports/version before launch), `*_status` / `*_list` / `*_logs`.

**Custom features:** anything not built in goes in `~/.gravitee/stacker-features/<product>-feature-<name>.yml` and is passed by `<name>` like a built-in (it survives upgrades and never ships with the tool).

**How an assistant finds all this:** the server sends this map as its MCP *instructions* at connect time, and the `stacker_capabilities` tool returns the full catalog — including your own custom overlays — so a client uses a feature instead of hand-rolling, say, a mail server.
<!-- catalog:end -->

## Quickstart

**Requirements:** Docker Desktop (running), Python 3.10+, macOS or Linux.

**1. Install**
```bash
git clone https://github.com/zach-sirotkin/gravitee-stacker.git
cd gravitee-stacker
python3 -m venv .venv && ./.venv/bin/python -m pip install -e .
```

**2. Register it** with your client — Claude Code:
```bash
claude mcp add gravitee-stacker -s user -- /ABSOLUTE/PATH/TO/gravitee-stacker/.venv/bin/gravitee-stacker
```
…or add the JSON block under [Wire it into a client](#wire-it-into-a-client) (Cursor / Claude Desktop use the same block). Use an **absolute** path — clients don't expand `~`.

**3. Check readiness** — ask your assistant to run the `doctor` tool. It reports
what's ready and what's missing for each stack.

**4. Run APIM** — that's all it takes for the APIM stack:
> "Stand up the latest APIM." → `apim_up()` → `apim_wait()` (returns when healthy) → console at http://localhost:8084 (admin/admin).

### Where to put things

| Thing | Where | Needed for |
| ----- | ----- | ---------- |
| **Gravitee license** (optional) | `~/.gravitee/license.key` — `mkdir -p ~/.gravitee && cp <your-license>.key ~/.gravitee/license.key` | Enterprise features on any stack. Without it stacks run in **OSS mode**. Auto-detected + auto-mounted; no config needed. |

> A license is optional; images are pulled from Docker Hub. So step 4 is the whole setup.

## What it exposes

The stack families listed above, tool by tool. Two meta tools first:

| Tool              | What it does                                                                                          |
| ----------------- | ---------------------------------------------------------------------------------------------------- |
| `doctor`          | One-call readiness check (Docker, license) — what's set up and what's missing. Run it first. |
| `stack_preflight` | Guided-launch preview (no side effects): resolves the version, computes the ports, checks conflicts, and returns the options — `start`, or on conflict `down_conflicting` vs `coexist`. Use it to ask the user which path before launching. |
| `config_status`   | Inventory every project's config folder and say which stacks are actually **deployed** (running containers, not run-records), flagging **stale** overrides, snapshots and TF state on stopped projects. `prune=True` deletes them + empty folders (reference dumps kept). |

**Recommended launch flow:** when asked to bring up a stack, (1) confirm the **version**
(latest or a tag) and — for APIM — the **variant** (default/kafka); (2) `stack_preflight`;
(3) on a conflict, offer **down the other stack** vs **coexist** (a named instance); then
`apim_up`/`am_up`.

### Gamma platform (`gamma_*`)

The full Gamma platform (`gamma-compose.yml`: gateway + management-api + APIM console +
portal + Gamma console + mongo + es), from the [Gravitee docs](https://documentation.gravitee.io/gravitee-gamma/platform-management/install/self-hosted-installation-guides/docker/docker-compose).
Canonical ports **8082–8086** (Gamma console `:8086`, APIM console `:8084`, portal
`:8085`); named instances coexist on shifted bands (see below). A license is optional —
only Agent Management needs one.

| Tool           | What it does |
| -------------- | ------------ |
| `gamma_up`     | Pull public images + `docker compose up -d` in the background. Options: `version` (`latest`→4.12, or a pin), `instance` (run several at once), `features` (e.g. `["mailpit"]` — local SMTP capture), `pull`, `recreate`, `down_conflicting`, `license` (optional — Agent Management only). |
| `gamma_wait`   | Block until healthy, then return at once (fails fast). Use after `gamma_up` instead of a sleep loop. Takes `instance`. |
| `gamma_status` | Overall verdict + per-service health, version, project, URLs. Takes `instance`. |
| `gamma_config` | View + tweak the rendered `gravitee_*` config values (`show`/`apply`/`reset`; `full=True` dumps the hidden gravitee.yml defaults). Takes `instance`. See [Config](#config-see--tweak-the-rendered-values). |
| `gamma_list`   | List tracked Gamma instances with status/version/ports/URLs (for coexist). |
| `gamma_license` | Show the license entitlements (tier/packs/features/expiry) loaded on the running stack — read from the mgmt-api node endpoint. A greyed-out Gamma module means its pack isn't in `packs`. Takes `instance`. |
| `gamma_down`   | `docker compose down` (volumes preserved; `volumes=true` wipes data). Takes `instance`. |
| `gamma_logs`   | Tail one service (`gateway`, `management_api`, `gamma_console`, …). Takes `instance`. |

**Coexist:** a named instance gets its own project + volumes + auto-allocated port band
(+20000, +40000) — all five ports and the console URLs shift together, so a named Gamma
runs alongside a standalone `apim_*`/`am_*` or a second Gamma **version**. (Gamma bundles
APIM, so same-band stacks collide.) Coexisting consoles share the `localhost` cookie jar
— open the second in **Incognito** (`gamma_up` warns).

### Standalone APIM stack (`apim_*`)

A self-contained OSS APIM stack (`apim-compose.yml`, project `gravitee-apim`:
mongodb + elasticsearch + gateway + management-api + console + portal) on ports
**8082/8083/8084/8085**. Independent of the Gamma stack.

| Tool                 | What it does                                                                                       |
| -------------------- | ------------------------------------------------------------------------------------------------- |
| `apim_up`            | Resolves + pins a release, checks ports, starts APIM in the background. On a port conflict it does not start — returns `port_conflict`. Options: `version` (`"latest"` or e.g. `"4.12.7"`), `variant` (`default`/`kafka`), `features` (see below), `instance` (run several at once), `down_conflicting=true` (down the other stack first), `recreate=true`, `license="/path/…"`. |
| `apim_status`        | Overall verdict + per-service health, pinned version, variant, features, project, and URLs. Takes `instance`. |
| `apim_config`        | View + tweak the rendered `gravitee_*` config overrides on a running instance — `show` writes an editable `~/.gravitee/stacker-config/<project>/override.yml`, `apply` recreates to make edits live, `reset` reverts; `full=True` also dumps the hidden gravitee.yml defaults. See [Config](#config-see--tweak-the-rendered-values). |
| `apim_license`       | Show the enterprise license entitlements (tier/packs/features/expiry) loaded on a running instance — read from the mgmt-api node endpoint. A disabled EE feature usually means its pack isn't in `packs` (entitlement gap, not a mount problem). |
| `apim_tf_plan` / `apim_tf_apply` / `apim_tf_destroy` / `apim_tf_seed` | **Declarative config via Terraform + the Management API Automation endpoint** — point at a folder of `.tf` resource files (the `gravitee-io/apim` provider is generated for you) to stand up APIs/apps/subscriptions; `apim_tf_seed` applies a bundled ready-made pack. Seed/declare, not continuous reconcile: `plan` first (shows drift), then `apply`. Auto-selects the provider version for the running APIM and gates versions. See [Terraform](#terraform-declarative-config-seed--declare). |
| `apim_wait`          | **Block until the stack is actually healthy, then return at once** — the readiness-aware alternative to sleeping in a loop after `apim_up`. Returns the moment `overall` flips to healthy; fails fast on a crashed launcher (`failed`) or nothing running (`down`). `timeout_seconds` is a safety ceiling (raise it for a first-ever pull), not a fixed wait. |
| `apim_list`          | Tracked APIM instances + status/version/features/URLs — **plus** `other_stacks_on_apim_ports` (quick-setups or untracked stacks actually holding 8082–8085; run-records alone are unreliable, so prefer `stack_preflight` for real occupancy). |
| `apim_down`          | `docker compose down` (volumes preserved). `volumes=true` → `down -v` (wipe data, e.g. for a clean version downgrade). Takes `instance`.                                        |
| `apim_logs`          | Tail one APIM service (incl. feature services `apim-prometheus` / `apim-redis`). Takes `instance`. |
| `apim_latest_version`| Resolves the newest stable APIM release tag from the repo (via `git ls-remote`).                   |
| `apim_plugin_search` | Search the plugin **catalog** (download.gravitee.io) by name/type → latest version.                |
| `apim_plugin_info`   | Inspect a catalog plugin's manifest + the **APIM version it was built for** (from its embedded pom). |
| `apim_plugin_bundled`| List plugins **bundled** in an image (`ls plugins/` in `apim-<component>:<version>`).               |
| `apim_plugin_add`    | Download a plugin (name+version or a download.gravitee.io URL) into `plugins-ext` + reload the gateway. Takes `instance`. |
| `apim_plugin_list` / `apim_plugin_remove` | list added (+ bundled) / remove an added plugin. Takes `instance`.            |

**Composable features.** Pass `features` to layer curated capability overlays onto either
base (`default` or `kafka`) — each is a small compose fragment merged with `-f`, so they
combine cleanly and mix freely:

| Feature | Adds | Access |
| ------- | ---- | ------ |
| `prometheus` | a Prometheus that scrapes the gateway's metrics endpoint | Prometheus UI on **:9090** |
| `redis-rate-limit` | points the gateway's rate-limit store at a bundled Redis | internal (no host port) |
| `debug-logging` **(on by default)** | verbose `DEBUG` logs from the gateway + management-api (`io.gravitee` at DEBUG, via a bundled `logback-debug.xml`) | via `apim_logs` |
| `alert-engine` **(EE license)** | Gravitee Alert Engine wired to the gateway **container-to-container** on the shared network (`ws_discovery=false`), so it receives gateway events. | node API on **:18072** (`/_node/*`); create alerts in the console |
| `mailpit` | Local SMTP capture (Mailpit) + `email.enabled=true` on the management-api — so registration / password-reset / subscription emails are exercisable locally instead of silently no-oping. | Mailpit web UI on **:8025**; SMTP `:1025` internal |
| `bridge` **(EE license)** | **Classic-hybrid topology.** Adds a dedicated bridge-server gateway (sync off) and turns `apim-gateway` into a data plane that pulls APIs/plans/subscriptions over HTTP from it (`management.type=http`) — the same path a Classic Cloud customer's remote gateway uses, with no Cloud account needed. The gateway keeps its own rate-limit store and reporter; add `redis-rate-limit` for the usual hybrid setup. | bridge on **:18092** (`/_bridge/*`, basic `admin/adminadmin`) |

**Alert Engine — one gotcha to know.** After a **fresh-volume** start, restart the gateway
once the stack is healthy — **`apim_alert_engine_fix(instance)`** — or alerts *silently*
never fire. On a cold Mongo the gateway caches `installation=null` (the mgmt-api hasn't
written the installation record yet), and every console alert's auto-injected `installation
EQUALS <uuid>` filter then drops every event, with no error anywhere. `apim_up` warns about
this when `alert-engine` is layered on fresh volumes. For debugging: **`ae_log_level`**
(flip an AE logger to DEBUG via `/_node/logging`) and **`ae_trigger_dump`** (`/_node/triggers`
— diff a trigger's `filters` against the event `properties` to catch a silent rejection).
Note: `Events successfully sent.` in the gateway log is just node-heartbeat traffic — it
does **not** prove request events are flowing.

**Custom / experimental features** live **outside** the package: drop an
`apim-feature-<name>.yml` in `~/.gravitee/stacker-features/` (override with
`APIM_FEATURES_DIR`) and use it via `apim_up(features=["<name>"])`. A user overlay wins
over a bundled one of the same name — so you never have to edit the installed package to
try a feature.

**Defaults.** `debug-logging` is layered onto **every** deploy (`apim.DEFAULT_FEATURES`) —
local stacks are for debugging, so verbose logs are the useful default. Opt out per-deploy
by prefixing with `-`, or machine-wide via the env var:

```
apim_up(features=["-debug-logging"])          # this deploy: normal INFO/WARN logging
APIM_DEFAULT_FEATURES=""                       # machine-wide: no default features
```
`apim_up`/`apim_status` report the **resolved** `features`, so you can always see what
actually got layered on. (This is verbose *logging* — distinct from APIM **Debug mode**,
the console's policy tracer, which is a bundled plugin, enabled by default, and needs an
EE license.)

```
apim_up(variant="kafka", features=["prometheus", "redis-rate-limit"])
```
…gives a native-Kafka gateway **with** Prometheus scraping **and** Redis rate-limiting in
one stack. Features are **coexist-safe**: a named `instance` shifts the feature ports too
(prometheus → 29090 at +20000), so composed stacks run side by side. Reach for `features`
to *combine* capabilities and coexist; reach for `quicksetup_*` to run one specific
upstream config verbatim.

**Plugins.** Add any Gravitee plugin to a running APIM instance, following Gravitee's
documented approach (drop the zip into a `plugins-ext` dir + restart the node — the
curated stack bind-mounts one per instance into the gateway + management-api). Three views:

- **Catalog** — `apim_plugin_search("keycloak")` lists what's downloadable from
  download.gravitee.io (all APIM plugins, OSS **and** EE — EE ones need a license at
  runtime), with latest versions.
- **Compatibility** — `apim_plugin_info(name)` downloads the plugin and reads the APIM
  version it was **built for** from its embedded `pom.xml` (`gravitee-apim.version`). A
  plugin's version is its *own* line, not the APIM version — check before adding.
- **Bundled** — `apim_plugin_bundled(version)` lists what already ships in an image, so
  you don't re-add something that's built in.

`apim_plugin_add("gravitee-resource-oauth2-provider-keycloak")` resolves the latest
version, downloads it into the instance's `plugins-ext`, and recreates the gateway to
load it (`apim_plugin_list` / `apim_plugin_remove` manage what's added). You can also pass
an explicit `version`, `type`, or a full download.gravitee.io URL.

> Not covered: plugins that live **only** in private GitHub repos (e.g. the AM EE
> IdP/MFA packs) — those ship no release binary and would need a build-from-source step.

### Standalone AM stack (`am_*`)

A self-contained AM stack (`am-compose.yml`, project `gravitee-am`: nginx + mongo +
gateway + management-api + console), derived from the official
`gravitee-access-management` compose with the automation gotchas fixed (no host
log-file bind-mounts — logs via `am_logs`; nginx routing shipped as a stable file;
env-driven mongo URIs; no obsolete `version:` key). **Only nginx is published to the
host** (one port); everything else is internal.

| Tool               | What it does                                                                                     |
| ------------------ | ----------------------------------------------------------------------------------------------- |
| `am_up`            | Resolves + pins a release (`GIO_AM_VERSION`), checks the nginx port, starts AM in the background. On a port conflict returns `port_conflict`. Options: `version` (`"latest"` or e.g. `"4.11.10"`), `instance` (run several at once), `port` (default `AM_NGINX_PORT` or 8086), `features` (e.g. `["mailpit"]` — local SMTP for AM's registration/forgot-password/MFA-by-email flows), `recreate=true`, `down_conflicting=true`. |
| `am_status`        | Overall verdict + per-service health, version, port, project, URLs. Takes `instance`. The management API is slow — status stays `partial` until its healthcheck passes, so wait for `healthy`. |
| `am_config`        | View + tweak the rendered `gravitee_*` config values (`show`/`apply`/`reset`; `full=True` dumps the hidden gravitee.yml defaults). Takes `instance`. See [Config](#config-see--tweak-the-rendered-values). |
| `am_wait`          | Block until the AM stack is healthy, then return at once (fails fast on error). Use it instead of a sleep loop after `am_up` — the slow mgmt-API healthcheck is exactly what it handles. |
| `am_list`          | List all tracked AM instances with their status/version/port/URLs.                                |
| `am_down`          | `docker compose down` (volumes preserved). Takes `instance`.                                        |
| `am_logs`          | Tail one AM service (e.g. `gateway`, `management`). Takes `instance`.                               |
| `am_latest_version`| Resolves the newest stable AM release tag from the repo (via `git ls-remote`).                    |

**Ports & access.** AM needs a single host port (`port`, default 8086). Since it
overlaps nothing else (Gamma/APIM use 80–8085), it usually just runs; if the port is
taken it reports the conflict. UIs are path-routed through nginx: console
`http://localhost:{port}/am/ui/` (admin/adminadmin), management API `…/am/management/`,
gateway `…/am/`.

### Config: see + tweak the rendered values

Hard to know what's *actually* configured on a running stack? `apim_config` / `am_config` /
`gamma_config` surface the **rendered `gravitee_*` overrides** — the values stacker + your
overlays actually set, fully interpolated — as an editable file you can change on the fly:

```
apim_config(instance="default")                   # writes ~/.gravitee/stacker-config/gravitee-apim/override.yml
# …edit any value in that file…
apim_config(instance="default", action="apply")   # recreate gateway + mgmt-api → edits live (~20s), then apim_wait
apim_config(instance="default", action="reset")   # delete override + recreate → back to base+features
```

Each stack's config files live in **their own subfolder** of `~/.gravitee/stacker-config/`:
`<project>/override.yml`, `<project>/compose-snapshot.yml`, `<project>/<service>.gravitee.yml`
— so one stack's files group together. (Upgrading from an older layout? Flat files migrate into
subfolders automatically on startup.)

- **`show`** (default) writes/refreshes the editable override; **`apply`** recreates the config
  services so edits take effect (volumes kept); **`reset`** reverts.
- The override is **ephemeral** — it applies to the **currently-running** stack (edit → `apply`)
  and is **deleted on `down`**, so a fresh up starts from base+features and never inherits a
  stale override. **For config you want on every stack, use a [feature overlay](#composable-features)
  in `~/.gravitee/stacker-features` instead** — that's the persistent layer.
- These are the top **overrides** layer only. The image's `gravitee.yml` ships hundreds of
  **hidden defaults** you never set (e.g. `email.enabled: false` — the reason the [`mailpit`
  feature](#composable-features) has to flip it). Pass **`full=True`** to also dump each
  service's in-image `gravitee.yml` as a read-only reference so those defaults are visible.
- A **read-only full-compose snapshot** (`<project>.compose-snapshot.yml`) — every service /
  image / port / volume / network + all env, fully interpolated (like `docker compose config`)
  — is **written automatically on every `*_up`**, refreshed on config `apply`/`reset`, and
  **deleted on `*_down`**. So if the file is there it matches the live stack (never stale); it's
  the whole stack the thin override diff doesn't repeat. It is **not** editable — it's a frozen
  picture (regenerating it would clobber edits); change config via the `.override.yml` next to
  it. Pass **`compose=True`** to force-refresh it on demand, or `STACKER_COMPOSE_DUMP=0` to turn
  the auto-snapshot off. So each running stack's folder holds `override.yml` (edit this) and
  `compose-snapshot.yml` (look only).
- **Stale files can't re-apply.** `override.yml`, `compose-snapshot.yml` and `tf/` belong to a
  running stack. A stop that bypasses stacker (raw `docker compose down`, a crash, a Docker
  restart) can leave them behind, so every **fresh** `*_up` first drops a leftover override and
  snapshot before assembling the stack — a stale override never silently re-applies. (Terraform
  state is kept: a restart with preserved volumes has the same data.)
- **`config_status()`** inventories every project's config folder and says which stacks are
  actually **deployed** (ground truth = running containers), flagging **stale** overrides,
  snapshots and `tf/` state on stopped projects. **`config_status(prune=True)`** deletes them plus
  any folder left empty; the `.gravitee.yml` reference dumps are always kept. Use it to see what's
  live and tidy up — the file list alone isn't a deployment ledger.
- Gravitee resolves config at **startup**, so "on the fly" means edit → recreate (fast), not a
  live hot-reload.

### Terraform: declarative config (seed / declare)

Stand up **platform content** — APIs, applications, subscriptions, docs — on a running stack
declaratively, via the official [`gravitee-io/apim`](https://registry.terraform.io/providers/gravitee-io/apim)
Terraform provider talking to the Management API's Automation endpoint:

```
apim_tf_seed(pack="demo")                # fastest start: apply a bundled ready-made scenario
apim_tf_plan(config_dir="./my-apis")     # preview your own config (shows drift) — run this first
apim_tf_apply(config_dir="./my-apis")    # create/update the resources on the live stack
apim_tf_destroy()                        # remove what it created
```

**`apim_tf_seed`** populates a fresh stack with realistic data in one call — the thing a raw stack
lacks. The default `demo` pack stands up the full governance chain (an API with an API-KEY plan, a
consumer application, and a subscription with a working key), so the API is immediately callable:
`curl -H "X-Gravitee-Api-Key: tfdemoapikey1234567890abcdefghij" http://localhost:8082/tf-demo-echo/`.
Packs ship in the wheel and use core resources only, so they re-seed any fresh stack in one command.

- **`config_dir` holds your resource `.tf` files only** — the provider block (server URL + auth)
  is generated for you and wired to the instance's actual mgmt port (coexist-safe).
- **Seed / declare, not continuous reconcile.** Apply once to set up a scenario, then interact
  with the stack normally. Re-applying reconciles to the HCL, so it *reverts* changes you made by
  hand in the console — that's why `plan` (drift) comes first and nothing auto-applies on up.
- This is platform **content**; `apim_config` is platform **settings**. Different layers.
- **Version-aware** (same idea as plugin-compat): stacker auto-selects the provider version for
  the running APIM (4.12+ → 1.2.x, 4.11 → 1.0.x, 4.9/4.10 → 0.5.x), **floor-gates APIM < 4.9**
  (Automation API isn't available), and warns about resources that need a newer APIM (portals
  ≥ 4.13, authorization ≥ 4.14, MCP ≥ 4.13). Needs Terraform/OpenTofu ≥ 1.9 (`doctor` checks it).
- **State is data-bound.** The tfstate lives in `~/.gravitee/stacker-config/<project>/tf/` and is
  **reset when the instance's volumes are wiped** (`apim_down -v`) — the Mongo data it maps to is
  gone. Your `.tf` config is the durable, version-independent definition: re-apply it onto each
  fresh stack. `config_status` inventories TF state and flags it stale.

### Kubernetes: self-hosted APIM on kind (`helm_*`)

Reproduce customers who run Gravitee on **Kubernetes with Helm** — and test **their Helm values** —
on a local [kind](https://kind.sigs.k8s.io) cluster with the official `graviteeio/apim` chart. No
Gravitee Cloud needed.

```
helm_up(version="4.12.47", values_file="./customer-values.yaml")   # background provision
helm_wait()                                     # returns the moment every deployment is ready
apim_tf_seed(backend="helm")                    # optional: seed demo APIs via the Automation API
helm_upgrade(values_file="./customer-values.yaml")  # edit values → re-apply → helm_wait
helm_down()                                     # stop (data kept); helm_up resumes it
helm_down(volumes=True)                         # delete the cluster and its data
```

| Tool | What it does |
|---|---|
| `helm_up` | Provisions in the background: kind cluster → preload cached images → Mongo/Elasticsearch → `helm install`. `values_file` is layered on top of stacker's base values, so yours win. Resumes a stopped cluster. |
| `helm_wait` | Blocks until every deployment is ready **and** the host ports answer; fails fast with the provisioning log tail. |
| `helm_status` / `helm_list` | Health, per-deployment readiness, version, URLs / all stacker kind instances. |
| `helm_logs` | `gateway`, `api`, `ui`, `portal`, `mongo` or `elasticsearch` logs. |
| `helm_upgrade` | Re-apply a (changed) values file, or move to another chart/APIM version, on a running cluster. |
| `helm_down` | Stop the cluster (data kept, ports freed) or `volumes=True` to delete it. |

- **One kind cluster per instance** (`stacker-apim`, `stacker-apim-<instance>`; namespace `apim`,
  release `gravitee-apim`). kind binds host ports when a cluster is created, so per-instance clusters
  use the same coexist bands as `apim_up` (8082-8085, +20000, +40000) and free them when stopped —
  they never block your compose stacks. Use `kubectl --context kind-stacker-apim -n apim …` directly.
- **Chart version = APIM version**, APIM **4.1+** (older charts can't pin NodePorts).
- **No Bitnami.** The chart's Bitnami MongoDB/Elasticsearch subcharts stay off (their images are no
  longer pullable); official `mongo:6.0` and `elasticsearch:8.8.1` run as plain manifests on
  persistent volumes, so data survives a stop/resume.
- **Fast re-runs:** images already in your local Docker are preloaded into the node (`kind load` fails
  on Docker Desktop's containerd store, so stacker exports just your platform). Others are pulled.
- Needs `docker`, `kind`, `helm`, `kubectl` (`doctor` checks). License: optional, same lookup as
  `apim_up`; written base64 into a mode-600 values file, never printed.
- The Terraform tools take `backend="helm"` to target a kind instance.
- **localhost URLs:** the docs' Helm guide fronts everything with an ingress and real hostnames;
  stacker uses NodePorts on localhost instead, so its base values set `installation.api.url`,
  the standalone console/portal URLs and `api.portalURL` to the localhost ports. Without
  `installation.api.url` the console bootstraps to the chart default `https://apim.example.com`
  and shows "Management API unreachable". (Older 4.x consoles may still *display* the chart's
  default gateway entrypoint; set it in Settings if it matters for a repro.)

### Kubernetes: Access Management on kind (`helm_*`, `product="am"`)

The same `helm_*` tools stand up **AM** with the official `graviteeio/am` chart — pass `product="am"`
to every call. Gateway / management API / console on **8092 / 8093 / 8094** (coexist bands +20000,
+40000), Mongo only. Chart version = AM version, **AM 4.0+**. Console login `admin/adminadmin`.

```
helm_up(product="am", version="4.14.2", values_file="./customer-am-values.yaml")
helm_wait(product="am")
helm_logs("api", product="am")               # gateway | api | ui | mongo
helm_upgrade(product="am", values_file=…)    # edit values → re-apply → helm_wait
helm_down(product="am")                      # stop (data kept) · volumes=True deletes
```

- Cluster `stacker-am[-<instance>]`, namespace `am`, release `gravitee-am`. APIM and AM instances
  are separate (`helm_up()` and `helm_up(product="am")` run side by side; their ports don't clash).
- **Fixed ports without the chart's help:** the AM chart's Services can't pin a `nodePort`, so
  stacker leaves them ClusterIP and adds its own NodePort Services (`stacker-am-gateway|api|ui`)
  selecting the chart's pods. Your values can change anything else.
- Base values follow the AM Helm docs: `mongo.uri` points every repository **and the default data
  plane** at the in-cluster Mongo (a customer values file that sets `mongo.uri` moves all of them
  together). The rendered config still shows the chart's default `host: mongo-mongodb-replicaset-headless`
  next to it — harmless, `uri` wins. The UI's `baseURL`, `api.gateway.url` and (4.14+) `console.*.url`
  point at the localhost ports, so console login works across the separate origins (the
  management API's CORS / login-redirect allow-lists are open by default; the docs' production
  hardening — `GRAVITEE_HTTP_CORS_ALLOWORIGIN`, `gravitee_http_login_allowredirecturls` — would
  need the localhost console URL if a customer's values set them).
- **Resume quirk (handled):** after a node restart every pod starts at once; if AM's management API
  can't reach Mongo it stops its services but the JVM keeps running, so it would sit ~5 min until the
  startup probe kills it. Resume pings Mongo first, then restarts the AM deployments (~80 s).

### Kubernetes: Next-Gen Cloud hybrid gateway on kind (`hybrid_*`)

Reproduce **Next-Gen Cloud hybrid** customers: a gateway on your machine connected to **your own**
Gravitee Cloud. Only the gateway runs locally (plus Redis for rate limiting); APIs, plans and
subscriptions sync from Cloud and analytics report to Cloud.

**Requirements — nothing is bundled with stacker; use your own Cloud account.** Recommended:
create a **dedicated hybrid gateway for stacker** (one-time, ~1 minute) so it never shares a
gateway with anything else:

1. Gravitee Cloud → Dashboard → **Deploy Gateway** → **Hybrid Gateway** → pick an environment.
2. **HTTP Domains:** add `localhost:7082` — *no protocol* (the console rejects `http://`). 7082 is
   stacker's default hybrid port (internal API on 17082): outside every APIM/AM port band and the
   Kafka ports (9091–9096), so the gateway never blocks a repro stack. (Any other port works if you
   register it and pass `gateway_port=`.)
3. **Generate Installation Details** → copy the **Cloud Token** and **License Key** (shown once) to:
   ```
   ~/.gravitee/cloud/<name>.token          # e.g. stacker-local.token     chmod 600
   ~/.gravitee/cloud/<name>.license.key    # the license, base64-decoded  chmod 600
   ```
4. Optionally rename the gateway (its page → General Details → Name), e.g. `stacker-local`.

Other options: an extra token on an existing gateway (a gateway allows up to 10 active tokens;
Gateways → your gateway → Cloud Tokens → Generate), or any token/license paths via
`cloud_token_file=` / `license=`.

```
hybrid_up(version="4.14.16")                    # finds the single saved gateway in ~/.gravitee/cloud/
hybrid_up(cloud_gateway="stacker-local", gateway_port=28082)   # pick one by name / another domain
hybrid_wait()          # ready + "cloud": "connected" once it syncs from Cloud
hybrid_logs()          # gateway (or redis) logs: sync, deploys, Cloud reporter
hybrid_down(confirm=True)   # stop (resumable) · add volumes=True to delete the cluster
```

- **Long-lived, protected:** the hybrid gateway is your standing Cloud data plane, not a repro
  stack. "Down all stacks" never includes it — `helm_list` reports it separately under
  `cloud_hybrid_gateways`, the server instructions say so, and `hybrid_down` refuses without
  `confirm=True`. Stop it only when you ask for it explicitly, or to free its port for a new one.

- Cluster `stacker-hybrid[-<instance>]`; gateway on `localhost:<gateway_port>`, its internal API on
  `<gateway_port> + 10000` (`/_node`, basic `admin/adminadmin`). `values_file` is layered on top.
- **Gamma control planes:** pass `gamma=True` when your Cloud control plane is Gravitee **Gamma**
  (APIM 4.12+). It sets `gamma.enabled` on the gateway, which AuthZ policies / PDP sync need.
  `hybrid_status` shows `control_plane: gamma|apim`. Harmless if set against a classic control
  plane (sync and routing unaffected). The AuthZ/PDP plugins also need a Gamma-entitled license —
  with a classic license they log "detected but not activated".
- Use the **same version as your Cloud control plane** (shown on the Cloud dashboard per
  environment).
- `hybrid_wait` / `hybrid_status` read the gateway's `/_node/health`: `cloud: connected` means the
  management repository (Cloud sync) is healthy.
- **Secrets:** the token goes from your file straight into a Kubernetes Secret — never into a values
  file, never printed. Use the same `version` as your Cloud control plane.
- For **classic hybrid** (gateway ↔ bridge, no Cloud) use the compose `bridge` feature instead; for
  pure config repros `apim_up` / `helm_up` are faster.

### Quick-setup configs (`quicksetup_*`)

The APIM repo ships ~two dozen ready-made compose configs under `docker/quick-setup/`
(mongodb, postgresql, redis-rate-limit, keycloak, native-kafka, opensearch, prometheus,
opentelemetry-jaeger, https-\*, distributed-sync\*, ee-with-alert-engine, …). Rather than
vendor and maintain 26 copies, this runner **fetches one on demand** at the pinned APIM
version (a sparse + blobless depth-1 clone of just that subdir, ~1–2 s) and runs it
**as-is** under project `gravitee-qs-<name>`.

| Tool                | What it does                                                                                       |
| ------------------- | ------------------------------------------------------------------------------------------------- |
| `quicksetup_list`   | List every `docker/quick-setup/*` config at a version (`"latest"` or a tag), plus which are running locally. |
| `quicksetup_up`     | Fetch `<name>` + `docker compose up -d` in the background. Drops `~/.gravitee/license.key` in if the config mounts one. On a port conflict returns `port_conflict`. Returns the fetched **README** so its manual steps are at hand. Options: `version`, `pull`, `recreate`, `down_conflicting`, `fetch`. **`fetch=False` reuses your EDITED workdir instead of re-cloning** — the default `fetch=True` overwrites local edits (and now warns when it does). Loop: fetch once → edit `docker-compose.yml` in the workdir → re-run `fetch=False, recreate=True`. |
| `quicksetup_status` | Overall verdict + per-service health, version, project, ports, up-log tail.                        |
| `quicksetup_down`   | `docker compose down` (add `volumes=true` for `down -v`).                                          |
| `quicksetup_logs`   | Tail one service of a running config.                                                              |

**Boundaries (by design).** These are the "everything else" escape hatch; the curated
`apim_*` / `am_*` stacks stay the polished, fully-automated happy-path.
1. Runs the upstream config **verbatim** → it inherits that config's gotchas and any
   **manual steps** (keycloak realm import, native-kafka console setup, mssql/postgres
   backends). Read the returned README.
2. **One at a time (raw runner only)** — the upstream composes hardcode host ports
   (mostly 8082–8085) and container names (`gio_apim_*`), so only **one quick-setup runs
   at a time**, and there's no port-shift. Conflict detection and down-the-other work.
   This limit is specific to running a config *verbatim* — **to coexist or to combine
   capabilities** (e.g. Kafka + Prometheus + Redis in one stack, or two stacks at once),
   use `apim_up` with [composable features](#standalone-apim-stack-apim_) instead, which
   are port-parameterized and coexist-safe.
3. **EE configs** (`ee-with-alert-engine`, `native-kafka`, …) need a license — dropped in
   automatically from `~/.gravitee/license.key`/`APIM_LICENSE` when present.

**Known gotchas + auto-fixes.** Several upstream configs are broken or misleading as
shipped (found in a deep-functional sweep at 4.12.9). The runner carries a curated
`GOTCHAS` map — `quicksetup_list` flags them, and `quicksetup_up` returns the relevant
one plus **auto-applies the safe, download-free fixes** at fetch time:

| Config | Gotcha | Handling |
| ------ | ------ | -------- |
| `redis-rate-limit` | `gravitee_ratelimit_redis_host=redis-rate-limit` ≠ service `redis_rate_limit` → gateway `UnknownHostException`, rate-limit silently fails **open** | **auto-fixed** (host → `redis_rate_limit`) |
| `keycloak` | KC26 image but legacy `KEYCLOAK_IMPORT` + realm mounted to `/tmp` → the `gio` realm never imports, no tokens | **auto-fixed** (realm → `/opt/keycloak/data/import/`). Gateway token validation still needs `download-plugins-ext.sh` (a download) |
| `postgresql` | needs a JDBC driver in `./.driver`; without it management-api crash-loops `Unable to load repository repository-jdbc` — while reporting **healthy** | **warn-only** (driver is a download) |
| `mssql` | (1) same JDBC driver requirement as postgres; **(2)** bundled `init-db.sh` calls the old `/opt/mssql-tools/bin/sqlcmd` path (image now ships `mssql-tools18`) and omits `-C`, so the `gravitee` DB is never created | **(2) auto-fixed** (path + `-C`); **(1) warn-only** (driver is a download) |
| `ee-with-alert-engine` | works, but a false healthcheck marks `alert_engine` **unhealthy** so status stays `partial` | **warn-only** (cosmetic) |

The through-line: for these configs docker **`healthy`/`running` ≠ functional** — the
`gotcha` field on `quicksetup_up`/`quicksetup_status` says when to distrust the verdict.

Once the download-gated requirements are satisfied, all of these were verified working
end-to-end: **postgresql** / **mssql** (drop the JDBC driver into `.driver` → an API
persists via JDBC and serves through the gateway), and **keycloak** (run
`download-plugins-ext.sh` → the OAuth2-secured API rejects requests with no/invalid token
`401` and validates real Keycloak tokens).

### Running multiple stacks at once (generalized coexist)

`apim_*`, `am_*`, and `gamma_*` take an **`instance`** name so you can run several stacks
of the same kind concurrently. Each instance gets its own compose **project**, its own
data volumes, and an **auto-allocated host-port band** — no manual port math:

- `instance="default"` → canonical ports / project `gravitee-apim` (or `gravitee-am`).
- a named instance → project `gravitee-apim-<name>` / `gravitee-am-<name>`, ports
  auto-shifted (APIM: +20000, +40000; AM: next free port). Allocation avoids ports
  already bound *and* already claimed by another tracked instance (no start-up race).

```
apim_up(instance="a")            # canonical 8082–8085  (a == first/default band)
apim_up(instance="b")            # auto → 28082–28085
am_up(instance="a")              # → 8086 (or next free)
am_up(instance="b")              # → 8087
apim_list  /  am_list            # every tracked instance + its status/urls
apim_status(instance="b")        # target a specific instance
apim_down(instance="b")          # down just that instance (volumes preserved)
```

The **kafka** variant is single-instance (its `*.kafka.local` cert + advertised
listeners assume fixed ports). Up to ~3 concurrent APIM instances fit before the
port bands run out (offset cap 40000).

> **⚠️ Two consoles in one browser share a login.** Browser cookies are scoped by
> **host**, not by host **and port**, so every stack on `localhost` (`localhost:8084`,
> `localhost:28084`, …) writes to the **same cookie jar**. The console's auth cookie
> (`Auth-Graviteeio-APIM`) is overwritten each time you sign into a different stack, so
> bouncing between two consoles keeps logging you out of the one you left. This is a
> browser rule, not a stacker bug. **Open the second stack's console in an Incognito /
> private window** (its own cookie jar) — or use a separate browser profile per stack —
> to keep both sessions alive at once. `apim_up` also emits this reminder in its
> `warnings` whenever it starts a coexist instance.

**Versions.** `version="latest"` resolves the newest stable tag from
`gravitee-io/gravitee-api-management` → sets `APIM_VERSION` → pulls
`graviteeio/apim-*:<version>`. Pin a tag with `version="4.12.7"`; reload/recreate with
`recreate=true`. UIs are direct (no host-routing): console `http://localhost:8084`
(admin/admin), portal `:8085`, management API `:8083/management`, gateway `:8082`
(a named instance shifts these by `APIM_PORT_OFFSET`, default 20000 — see coexist below).

**License.** To run with enterprise features, drop a Gravitee license at the
conventional path **`~/.gravitee/license.key`** and `apim_up` mounts it into the
gateway + management-api automatically. Resolution order: `license="/path/..."` arg →
`APIM_LICENSE` env → `~/.gravitee/license.key` → OSS mode. The mount is applied via an
overlay (`apim-license.yml`) only when a real, non-empty license file is found (a
phantom bind-mount directory is skipped). `apim_up`'s result reports which source was used.

**Conflict flow.** `apim_up` checks its target ports first. On a conflict it identifies
the exact compose project/containers and returns `port_conflict` + a `suggest` payload —
it **never auto-downs**. `suggest` offers `down_the_other` (`down_conflicting=true`,
which downs the conflicting project without `-v` so data is preserved) and, for the
default instance, `run_another_instance` (a named `instance` on a shifted port band).
Prefer `stack_preflight` up front so you can present these choices before launching.

**Kafka variant** — `apim_up(variant="kafka")` brings up the **native-Kafka gateway**
stack (project `gravitee-apim-kafka`: adds a KRaft broker + kafka-client; the gateway
also binds a Kafka listener on **:9092** TLS/SNI). Vendored from Gravitee's official
`native-kafka` quickstart (demo `*.kafka.local` certs + KRaft config) with the known
gotchas designed out (no `gio_apim_*` name collisions, a real kafka healthcheck, restart
policies, trimmed kibana/mailhog/kafka-ui, no fragile host mounts). **Requires an EE
license with the Kafka feature** (blocks otherwise — the gateway won't bind :9092
without it). Any recent release works (verified on 4.12.x). Runs on default ports;
coexist isn't supported for this variant (single-instance). After healthy, verify with
`apim_logs("apim-gateway")` for `Kafka server ready to accept connections on port 9092`.

One-time console config (per fresh build — it lives in Mongo, not the files): at the
console (admin/admin), Organization → Entrypoints & Sharding Tags → **Default Kafka
Bootstrap Domain Pattern = `{apiHost}.kafka.local`** (the field defaults to just
`{apiHost}` — the `.kafka.local` suffix must be appended so SNI/DNS match the
`*.kafka.local` cert and `foo.kafka.local` alias), then create a Kafka API (Protocol
Kafka, host prefix `foo`, endpoint `kafka:9091`, Keyless). Clients bootstrap at
`foo.kafka.local:9092`. `apim_up`'s return payload includes ready-to-run single-line
produce/consume commands with this project's exact container names.

Consumer-group reads work out of the box: the vendored broker config pins
`offsets.topic.replication.factor=1` (+ the transaction-state topics), so
`__consumer_offsets` is creatable on the single broker — without it, group reads
(incl. consume-through-gateway) time out at 0 messages while partition-direct reads
work. For a coordination-free sanity check, read the broker directly with
`--partition 0 --offset earliest`. Wants Docker >= 16 GiB.

### The background-process design (the important part)

Every `*_up` uses `subprocess.Popen` (never `subprocess.run`), redirects stdout+stderr
to `.run/<stack>/up.log`, records the PID + log path, and returns `{status: "starting",
pid, log_path}` **without waiting**. That's what keeps cold image pulls from timing out
your MCP client. You then call `*_wait` (or poll `*_status`) to learn when the stack is
actually ready.

`*_status` reports liveness two ways and shows both: (1) PID-liveness of the tracked
up-process, and (2) real health parsed from `docker compose ps` (the authoritative
signal — the launcher exits the moment `up -d` returns). The service list is read live
via `docker compose config --services`, so it never drifts from the actual compose files.

## Configuration

| Env var          | Default                                                     | Meaning                                    |
| ---------------- | ---------------------------------------------------------- | ------------------------------------------ |
| `GAMMA_VERSION`  | `4.12`                                                     | Image minor tag for the public Gamma stack (overridden by `gamma_up`'s `version` arg). |
| `GAMMA_COMPOSE_FILE` | shipped `gamma-compose.yml`                            | Point at your own Gamma compose instead of the bundled one. |
| `APIM_PORT_OFFSET` | `20000`                                                 | Host-port band size for named APIM instances (coexist). |
| `APIM_LICENSE`   | unset                                                      | Default license path for the APIM stack (overridden by `apim_up`'s `license` arg). |
| `APIM_COMPOSE_FILE` | shipped `apim-compose.yml`                            | Point at your own APIM compose to use instead of the bundled one (see below). |
| `AM_NGINX_PORT`  | `8086`                                                     | Default host port for the AM stack's nginx (overridden by `am_up`'s `port` arg). |
| `AM_COMPOSE_FILE` | shipped `am-compose.yml`                                  | Point at your own AM compose instead of the bundled one. |
| `APIM_FEATURES_DIR` | `~/.gravitee/stacker-features`                          | Where custom feature overlays (`<stack>-feature-<name>.yml`) live — your overlays win over bundled ones. |
| `STACKER_CONFIG_DIR` | `~/.gravitee/stacker-config`                           | Root for per-project config subfolders (`<project>/override.yml` + `compose-snapshot.yml` + dumps). |
| `STACKER_COMPOSE_DUMP` | `1` (on)                                              | Set to `0`/`false` to stop auto-writing the `<project>/compose-snapshot.yml` on every up. |
| `GAMMA_MCP_STATE_DIR` | `<this project>/.run`                                 | Where the tracked up-process metadata + `up.log` live (per stack). The daily-use install points this at `~/.gravitee/stacker-run`. |

**Customizing the APIM stack.** The shipped `apim-compose.yml` is a plain compose
file. Two ways to change it safely:

- **Edit it in place** — the tool reads the published ports back from `docker compose
  config`, so changing ports there is reflected in conflict detection and the reported
  URLs (no desync). Caveat: on a non-editable (wheel/pipx) install the file lives in
  `site-packages` and a reinstall overwrites it — prefer `APIM_COMPOSE_FILE` for durable
  edits.
- **Bring your own** — set `APIM_COMPOSE_FILE=/path/to/your-compose.yml`. The tool uses
  it for up/down/logs/status and reads the project name + ports from it. For coexist mode
  to remap ports, your compose should parameterize them as `${APIM_GATEWAY_PORT:-8082}`
  etc. (as the shipped one does); otherwise it still runs fine on canonical ports.

### Ports

Canonical host ports; named instances shift by **+20000 / +40000** (feature ports shift with them).

| Stack | Ports |
|---|---|
| APIM compose (`apim_up`) | gateway 8082 · management API 8083 · console 8084 · portal 8085 |
| APIM features | prometheus 9090 · mailpit 8025 · alert-engine 18072 · bridge 18092 |
| APIM `kafka` variant | Kafka listener 9092, brokers 9091 / 9093–9096 (single instance, no shift) |
| AM compose (`am_up`) | everything behind nginx on 8086 · mailpit 8029 |
| Gamma (`gamma_up`) | 8082–8086 (bundles APIM — same band as APIM) · mailpit 8027 |
| APIM on kind (`helm_up`) | same as APIM compose: 8082–8085 |
| AM on kind (`helm_up(product="am")`) | gateway 8092 · management API 8093 · console 8094 |
| Cloud hybrid (`hybrid_up`) | gateway **7082** · internal API 17082 — outside every band above, so it never blocks a repro stack |

- Stacks on the *same* band collide (APIM, Gamma and APIM-on-kind all use 8082–8085) — run them
  side by side as named `instance`s, see [Running multiple stacks](#running-multiple-stacks-at-once-generalized-coexist).
- A stopped kind cluster frees its ports; `*_up` resumes it.
- Compose and kind stacks share these host ports. On a conflict every `*_up` names the holder (compose
  project, kind cluster, container or process) with a `stop_with` hint and never starts into a taken
  port. `down_conflicting=true` only stops compose stacks — a kind cluster is stopped with `helm_down`,
  and the hybrid gateway is never stopped to make room.

Runtime state (up-process metadata + `up.log`, per stack) lives in this project's `.run/`
(gitignored).

### Prerequisites

- **Docker Desktop running** (`docker info` must succeed) — that's all the Compose stacks need.
  All images are public; a Gravitee license at `~/.gravitee/license.key` is optional (enterprise
  features — required for the `kafka` variant, `alert-engine` and `bridge`).
- **Kubernetes paths** (`helm_*`, `hybrid_*`): `kind`, `helm` and `kubectl` (e.g. `brew install kind
  helm kubectl`).
- **Terraform tools** (`apim_tf_*`): `terraform` or OpenTofu.
- **Cloud hybrid** (`hybrid_*`): your own Gravitee Cloud hybrid gateway's token + license (see
  [the hybrid section](#kubernetes-next-gen-cloud-hybrid-gateway-on-kind-hybrid_)).

`doctor` checks all of these. Tools installed with Homebrew are found even when the MCP client is
a GUI app that starts servers with a minimal PATH (e.g. the Claude desktop app).

Each `*_up` checks Docker first and returns a clear message instead of a cryptic
mid-startup failure.

## Install / run

> **Public, but not on PyPI.** Install a pinned version straight from git (no clone
> needed), or grab the wheel from a [GitHub Release](https://github.com/zach-sirotkin/gravitee-stacker/releases):
> ```bash
> pipx install "git+https://github.com/zach-sirotkin/gravitee-stacker@v0.7.2"
> ```
> Use **≥ v0.7.2** — earlier wheels don't cap the `mcp` dependency and break on a fresh
> install now that `mcp` 2.0 is out. Everything runs on public images; no Gravitee access needed.

For local development, clone and install editable:

```bash
git clone https://github.com/zach-sirotkin/gravitee-stacker.git
cd gravitee-stacker
python3 -m venv .venv          # Python 3.10+
./.venv/bin/python -m pip install -e .
```

Run the server directly (stdio transport):

```bash
./.venv/bin/python -m gravitee_stacker.server
# or, via the installed console script:
./.venv/bin/gravitee-stacker
```

## Wire it into a client

Both use stdio transport and point at the venv's Python so no activation is needed.

### Claude Code

The one-liner (user scope → available in every project). Point at the venv's console
script — no env vars needed:

```bash
claude mcp add gravitee-stacker -s user \
  -- /ABSOLUTE/PATH/TO/gravitee-stacker/.venv/bin/gravitee-stacker
```

Verify, and later remove, with:

```bash
claude mcp get gravitee-stacker      # → Status: ✓ Connected
claude mcp remove gravitee-stacker -s user
```

Equivalently, add to `~/.claude.json` (user scope) or a project `.mcp.json` by hand:

```json
{
  "mcpServers": {
    "gravitee-stacker": {
      "command": "/ABSOLUTE/PATH/TO/gravitee-stacker/.venv/bin/gravitee-stacker"
    }
  }
}
```

Notes:

- **Restart to pick up the tools.** MCP tools load at session start, so the
  `mcp__gravitee-stacker__*` tools appear in a **new** Claude Code session, not the one
  you ran `claude mcp add` in. Sanity-check with `doctor` or `quicksetup_list`.
- **Editable install ⇒ no reinstall on edits.** If you installed with `pip install -e .`,
  the console script runs the source tree in place — after changing the code, just
  restart the session (or toggle the server) to load it.
- **Paths must be absolute** — MCP clients don't expand `~`/`$HOME`. No env vars are
  required; the Compose stacks need only Docker (see [Prerequisites](#prerequisites) for the
  optional Kubernetes / Terraform / Cloud extras).
- Prefer a PATH-stable install decoupled from the dev venv? `pipx install
  /path/to/gravitee-stacker`, then set `command` to just `gravitee-stacker` (rebuild on
  changes with `pipx reinstall`).

### Cursor

Add to `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project) — same block as above:

```json
{
  "mcpServers": {
    "gravitee-stacker": {
      "command": "/ABSOLUTE/PATH/TO/gravitee-stacker/.venv/bin/gravitee-stacker"
    }
  }
}
```

### Claude Desktop

The desktop app has **its own MCP config**, separate from Claude Code — so registering
in Claude Code does **not** make it appear in Desktop. Edit
`~/Library/Application Support/Claude/claude_desktop_config.json` (Settings → Developer →
Edit Config), add the block below, then **fully quit and reopen** the app (⌘Q — it reads
the config at launch):

```json
{
  "mcpServers": {
    "gravitee-stacker": {
      "command": "/ABSOLUTE/PATH/TO/gravitee-stacker/.venv/bin/gravitee-stacker",
      "env": {
        "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
      }
    }
  }
}
```

Two macOS gotchas hit **GUI apps only** (Claude Code, launched from a terminal, avoids
both — so if it works there but not in Desktop, it's one of these):

- **Pin `PATH`.** A GUI-launched process gets a minimal `PATH`, so `docker` (usually in
  `/usr/local/bin` or `/opt/homebrew/bin`) isn't found and `doctor` reports *"docker not
  on PATH"*. The `PATH` above covers `docker`/`git`/`lsof`.
- **Keep the install out of a protected folder.** macOS TCC blocks GUI apps from reading
  `~/Documents`, `~/Desktop`, and `~/Downloads`, so a clone there crashes the server with
  `PermissionError: Operation not permitted` on its own `.venv`. Put the clone somewhere
  like `~/gravitee/` — or grant Claude **Full Disk Access** (System Settings → Privacy &
  Security). Claude Code isn't affected.

## Typical flow

Public Gamma platform:
```
gamma_up                       → { status: "starting", pid, log_path }   (canonical 8082–8086)
gamma_wait                     → returns the moment it's healthy
gamma_license                  → tier / packs / features loaded on the stack
gamma_logs("gamma_console")    → tail a service
gamma_down                     → tears the stack down
```

Standalone APIM stack (guided launch):
```
stack_preflight(kind="apim", version="latest")   → resolves version, checks ports:
   status "clear"    → apim_up(version="latest")
   status "conflict" → ask the user, then either:
      ├─ apim_up(down_conflicting=true)           → down the other stack first
      └─ apim_up(instance="b")                    → run alongside on 28082-28085
apim_status  (repeat)                    → overall: healthy  (console http://localhost:8084)
apim_up(version="4.12.7", recreate=true) → pin a different release + recreate
apim_list                                → see every running instance
apim_down(instance="b")                  → tear down one instance (volumes preserved)
```

Kubernetes (kind + Helm), APIM or AM, with the customer's values:
```
helm_up(version="4.12.47", values_file="./customer-values.yaml")  → { status: "starting" }
helm_wait                                  → healthy (console http://localhost:8084)
helm_upgrade(values_file="./customer-values.yaml")  → edit values, re-apply, helm_wait
helm_up(product="am")  /  helm_wait(product="am")   → AM on 8092–8094
helm_down  (or volumes=True)               → stop (resumable) / delete the cluster
```

Cloud hybrid gateway (long-lived — not part of "down all stacks"):
```
hybrid_up()            → uses the single saved gateway in ~/.gravitee/cloud/, port 7082
hybrid_wait            → ready + "cloud": "connected"
hybrid_status          → health + Cloud connection any time
```

Kafka variant + features + multiple instances:
```
apim_up(variant="kafka", features=["prometheus","redis-rate-limit"])  → Kafka gateway + Prometheus + Redis (EE license), :9092
am_up(instance="a")   /   am_up(instance="b")  → two AM stacks at once (8086 / 8087)
```

See + tweak a running stack's config:
```
apim_config                                → editable ~/.gravitee/stacker-config/gravitee-apim/override.yml
apim_config(action="apply")   → apim_wait  → your edits are live (recreate, volumes kept)
apim_config(full=True)                     → also dump the hidden gravitee.yml defaults for reference
config_status()             /  (prune=True) → what's deployed vs. junk; prune deletes stale overrides/snapshots/tf
```
