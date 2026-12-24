"""FastMCP server exposing the Gravitee stacker tools.

Self-contained, public-image Docker stacks: APIM (apim_*, incl. native-Kafka + composable
features), Access Management (am_*), the full Gamma platform (gamma_*), and any official
quick-setup config (quicksetup_*), plus plugin management (apim_plugin_*), license inspection
(apim_license / gamma_license), and the guided-launch helper (stack_preflight) + doctor.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP

from . import am, apim, catalog, gamma, helm, plugins, quicksetup, runner, terraform

# The instructions go to every client at connect time: the deployment types + built-in features,
# generated from the code, so a client never hand-rolls something stacker already does.
mcp = FastMCP("gravitee-stacker", instructions=catalog.instructions_text())

# One-shot: migrate any legacy flat config files into per-project subfolders on startup, so an
# upgraded install keeps finding each stack's override (which auto-layers onto compose). Idempotent
# and best-effort — never let a housekeeping hiccup stop the server from importing.
try:
    runner.migrate_config_layout()
except Exception:
    pass


def _unresolvable_conflicts(conflicts: list, what: str) -> Optional[dict]:
    """down_conflicting can only stop COMPOSE stacks. If a kind cluster, another container or a
    non-Docker process holds a port, stop here (nothing stopped, nothing started) and say how to free it."""
    bad = runner.non_compose_holders([c for c in conflicts if c])
    if not bad:
        return None
    return {"status": "port_conflict",
            "message": (f"{what} was NOT started (nothing was stopped): port(s) {sorted({c['port'] for c in bad})} "
                        f"are held by {sorted({c['project'] for c in bad})}, which down_conflicting can't stop — "
                        "it only stops compose stacks. Ask the user: free them as described in stop_with, or "
                        "run a named instance to coexist."),
            "conflicts": bad, "stop_with": sorted({c["stop_with"] for c in bad})}

def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ── health classification ─────────────────────────────────────────────────────
_OK = {"running", "completed"}
_PENDING = {"starting", "created"}
_BAD = {"unhealthy", "exited", "other"}


def _classify(state_str: str, health: str, exit_code) -> str:
    s = (state_str or "").lower()
    h = (health or "").lower()
    if s == "running":
        if h == "unhealthy":
            return "unhealthy"
        if h == "starting":
            return "starting"
        return "running"  # healthy, or no healthcheck defined
    if s == "exited":
        # init containers (spire-perms-init / spire-bootstrap) exit 0 by design,
        # so a clean exit is "completed", not a failure.
        return "completed" if _looks_zero(exit_code) else "exited"
    if s == "created":
        return "created"
    if s in ("restarting", "paused", "dead"):
        return "other"
    return s or "other"


def _looks_zero(exit_code) -> bool:
    try:
        return int(exit_code) == 0
    except (TypeError, ValueError):
        return exit_code in (None, "")


# ── standalone APIM stack tools ───────────────────────────────────────────────
def _apim_urls(role_ports: dict) -> dict:
    """Build access URLs from a {role -> host port} map (resolved from the compose)."""
    role_ports = role_ports or {}
    out = {}
    if role_ports.get("console"):
        out["console"] = f"http://localhost:{role_ports['console']} (admin/admin)"
    if role_ports.get("portal"):
        out["portal"] = f"http://localhost:{role_ports['portal']}"
    if role_ports.get("management API"):
        out["management API"] = f"http://localhost:{role_ports['management API']}/management"
    if role_ports.get("gateway"):
        out["gateway"] = f"http://localhost:{role_ports['gateway']}"
    if role_ports.get("prometheus"):
        out["prometheus"] = f"http://localhost:{role_ports['prometheus']}"
    if role_ports.get("mailpit"):
        out["mailpit"] = f"http://localhost:{role_ports['mailpit']}"
    if role_ports.get("alert-engine node API"):
        out["alert-engine node API"] = f"http://localhost:{role_ports['alert-engine node API']}/_node"
    if role_ports.get("bridge server"):
        out["bridge server"] = (f"http://localhost:{role_ports['bridge server']}/_bridge "
                                "(basic admin/adminadmin)")
    return out


def _apim_summarize(instance: str = "default") -> dict:
    up = apim.up_process_status(instance)
    variant = up.get("variant") or apim.current_variant(instance)
    features = up.get("features") or apim.current_features(instance)
    rows = apim.compose_ps(variant, instance, features)
    expected = apim.service_names(variant, instance, features)
    by = {}
    for r in rows:
        svc = r.get("Service") or r.get("Name", "?")
        by[svc] = {
            "service": svc,
            "state": r.get("State", r.get("Status", "")),
            "health": r.get("Health") or None,
            "exit_code": r.get("ExitCode"),
            "label": _classify(r.get("State", r.get("Status", "")), r.get("Health", ""), r.get("ExitCode")),
        }
    labels = {s: (by[s]["label"] if s in by else "missing") for s in expected}

    all_ok = bool(labels) and all(l in _OK for l in labels.values())
    nothing = bool(labels) and all(l == "missing" for l in labels.values())

    if up.get("tracked") and up.get("running"):
        overall = "starting"
    elif up.get("tracked") and up.get("exit_code") not in (None, 0):
        overall = "failed"
    elif not expected or nothing:
        overall = "down"
    elif all_ok:
        overall = "healthy"
    else:
        overall = "partial"

    offset = up.get("offset") if up.get("offset") is not None else apim.current_offset(instance)
    role_ports = up.get("urls")
    if not role_ports:
        try:
            role_ports = apim.plan_ports(offset, variant, features)["urls"]
        except (RuntimeError, ValueError):
            role_ports = {}
    return {
        "overall": overall,
        "instance": instance,
        "version": up.get("version") or apim.current_version(instance),
        "variant": variant,
        "features": features,
        "project": apim.project_for(variant, instance),
        "mode": "coexist" if offset else "canonical",
        "up_process": up,
        "services": [{"service": s, **{k: by.get(s, {}).get(k) for k in ("state", "health", "exit_code")},
                      "label": labels[s]} for s in expected],
        "problems": [{"service": s, "label": labels[s]} for s in expected
                     if labels[s] in _BAD or labels[s] == "missing"],
        "urls": _apim_urls(role_ports),
        "up_log_tail": runner.tail_file(apim.up_log_path(instance), 40),
        "checked_at": _now_iso(),
    }


def _wait_ready(summarize, instance: str, timeout_seconds: int, poll_seconds: int, kind: str) -> dict:
    """Block until `summarize(instance)['overall']` is healthy, then return at once.

    The server-side, readiness-aware replacement for an agent's `sleep`-loop. Polls actual
    container health at a SHORT interval and returns the instant the stack is healthy;
    fails FAST on a non-zero launcher exit ("failed") or nothing running ("down") instead
    of burning the whole cap. `timeout_seconds` is a safety ceiling, not a fixed sleep.
    """
    poll = max(1, min(int(poll_seconds or 4), 30))
    start = time.monotonic()
    deadline = start + max(1, int(timeout_seconds or 1))
    saw_ok = False
    while True:
        waited = round(time.monotonic() - start, 1)
        try:
            s = summarize(instance)
        except Exception as e:
            # First-ever probe failing = a setup/config problem the wait can't outlast (e.g.
            # the stack was never started, or a repo dir is missing). Return at once. A failure
            # AFTER a prior good read is treated as a transient hiccup and retried to the cap.
            if not saw_ok:
                return {"status": "error", "ready": False, "instance": instance, "waited_seconds": waited,
                        "error": str(e),
                        "hint": f"couldn't read {kind} status — is the stack started? call {kind}_up first."}
            if time.monotonic() >= deadline:
                return {"status": "timeout", "ready": False, "instance": instance, "waited_seconds": waited,
                        "error": str(e), "hint": "status probe kept failing near the deadline."}
            time.sleep(poll)
            continue
        saw_ok = True
        overall = s.get("overall")
        if overall == "healthy":
            return {"status": "ready", "ready": True, "overall": overall, "instance": instance,
                    "waited_seconds": waited, "services": s.get("services"), "urls": s.get("urls")}
        if overall == "failed":
            return {"status": "failed", "ready": False, "overall": overall, "instance": instance,
                    "waited_seconds": waited, "problems": s.get("problems"),
                    "up_log_tail": s.get("up_log_tail"),
                    "hint": f"the launcher exited non-zero — inspect {kind}_logs / the up_log_tail; "
                            "waiting longer won't help."}
        if overall == "down":
            return {"status": "down", "ready": False, "overall": overall, "instance": instance,
                    "waited_seconds": waited,
                    "hint": f"nothing is running for instance '{instance}' — call {kind}_up first."}
        # overall is "starting" (launcher/pull in progress) or "partial" (some services not yet
        # healthy) — both are normal boot states; keep polling until healthy or the cap.
        if time.monotonic() >= deadline:
            return {"status": "timeout", "ready": False, "overall": overall, "instance": instance,
                    "waited_seconds": waited, "problems": s.get("problems"), "services": s.get("services"),
                    "hint": ("not healthy within the cap — it may still be pulling images on a first-ever "
                             f"run (raise timeout_seconds), or a service is stuck (check {kind}_logs). "
                             "This is a ceiling, not a fixed wait.")}
        time.sleep(poll)


@mcp.tool()
def apim_wait(instance: str = "default", timeout_seconds: int = 420, poll_seconds: int = 4) -> dict:
    """Block until an APIM instance is actually healthy, then return immediately.

    The readiness-aware alternative to sleeping in a loop after apim_up. Polls real
    container health every `poll_seconds` and returns the MOMENT `overall` flips to
    "healthy" — so the common case is fast, not a fixed wait. Fails FAST if the launcher
    exited non-zero ("failed") or nothing is running ("down") rather than burning the
    whole cap. `timeout_seconds` is a SAFETY CEILING, not a sleep: raise it for a
    first-ever image pull (a cold native-Kafka stack can exceed the default); the call
    still returns early the instant it's healthy. Do NOT wrap this in your own sleep loop
    — that's the exact pattern it replaces.
    """
    return _wait_ready(_apim_summarize, instance, timeout_seconds, poll_seconds, "apim")


@mcp.tool()
def apim_up(version: str = "latest", variant: str = "default", instance: str = "default",
            features: list = None, pull: bool = True, down_conflicting: bool = False,
            recreate: bool = False, license: str = "") -> dict:
    """Stand up a standalone Gravitee APIM stack (background, non-blocking).

    Built-in features: prometheus, redis-rate-limit, debug-logging (default), alert-engine,
    mailpit, bridge — plus the user's custom overlays. stacker_capabilities lists them all; use a
    feature rather than adding containers yourself. (Kubernetes/Helm: helm_up. Cloud hybrid: hybrid_up.)

    Variants (the gateway BASE):
      * "default" (OSS): mongo + es + gateway + management-api + console + portal.
      * "kafka": the native-Kafka gateway stack (adds a KRaft broker + kafka-client;
        gateway binds a Kafka listener on :9092 TLS). REQUIRES an EE license. Single
        instance — fixed *.kafka.local certs and broker ports (9091, 9093–9096 are
        literals; a port offset can't resolve the cert/hostname collision, so coexist
        is unavailable for kafka — unlike the default variant).

    Features (composable add-ons): pass `features` to layer capabilities onto EITHER
    base — each is a curated compose overlay merged with `-f`. Available:
      * "prometheus"       — adds a Prometheus that scrapes the gateway's metrics
                             (Prometheus UI on host port 9090).
      * "redis-rate-limit" — points the gateway's rate-limit store at a bundled Redis
                             (Redis stays internal — no host port).
      * "debug-logging"    — verbose DEBUG logs from the gateway + management-api
                             (io.gravitee at DEBUG). **ON BY DEFAULT** — see below.
      * "alert-engine"     — Gravitee Alert Engine wired to the gateway container-to-
                             container (fixes what the ee-with-alert-engine quick-setup
                             can't). **Requires an EE license.** Alerts are still created
                             manually in the console.
      * "mailpit"          — local SMTP capture: APIM email notifications and portal sign-up /
                             password-reset mails are delivered to Mailpit (web UI on host
                             port 8025). Use this instead of adding a mail server yourself.
      * "bridge"           — CLASSIC-HYBRID topology: the gateway becomes a data plane that
                             pulls its config over HTTP from a dedicated bridge-server
                             gateway (management.type=http), like a Classic Cloud customer's
                             remote gateway — no Cloud account needed. **Requires an EE
                             license.** Bridge on host port 18092. Add "redis-rate-limit"
                             for the usual hybrid rate-limit store.
    They combine freely, e.g. features=["prometheus","redis-rate-limit"], and on the
    kafka base too — so `variant="kafka", features=[...]` is a Kafka stack with those
    add-ons. (These are the curated, coexist-safe equivalent of the one-shot
    `quicksetup_*` configs — prefer these when you want to MIX capabilities.)

    Custom overlays (the list above is NOT closed): drop an `apim-feature-<name>.yml`
    into `~/.gravitee/stacker-features/` (override the dir with `APIM_FEATURES_DIR`) and
    pass `<name>` in `features` exactly like a built-in — it's merged with `-f` the same
    way. A user overlay of the same name as a bundled one TAKES PRECEDENCE, so you can
    shadow a built-in. Because this dir lives OUTSIDE the installed package, your overlays
    survive tool upgrades (they're never wiped) and never ship with the tool. This is also
    the answer to "how do I mount an extra file / env into the gateway" — author a small
    overlay here rather than editing site-packages. Your overlay can reference the same
    env vars the built-in overlays use — they're exported even for read-only validation:
    `${APIM_LICENSE}` (resolved license path, mirrors apim-license.yml), `${HOME}`,
    `${APIM_PLUGINS_DIR}`, `${APIM_VERSION}` — so overlays stay portable (no hardcoded
    absolute host paths needed).

    Instances (generalized coexist): pass a unique `instance` name to run MULTIPLE
    APIM stacks at once. instance="default" uses the canonical ports/project
    (gravitee-apim). A named instance gets its own project (gravitee-apim-<name>),
    its own data volumes, and an auto-allocated host-port band (+20000, +40000, …) —
    feature ports (e.g. prometheus :9090) shift by the same offset, so composed stacks
    coexist cleanly.

    Pulls the pinned version and `docker compose -p <project> up -d`, returning
    immediately. Then call `apim_wait(instance)` — it blocks only until the stack is
    actually healthy and returns at once (fails fast on error), so you never sleep-loop;
    `apim_status(instance)` remains for a one-shot check. On a port conflict it does NOT
    start — returns "port_conflict".

    IMPORTANT — do NOT decide coexist-vs-down on the user's behalf. When the user asks
    to bring up a stack, leave `instance="default"` unless they explicitly asked for a
    second/named one. If the canonical ports are taken, DON'T silently start a named
    coexist instance to dodge the conflict — instead surface the choice and let the user
    pick: down the conflicting stack (`down_conflicting=true` / `apim_down`) OR run
    alongside as a named `instance`. Run `stack_preflight` first to get that choice as a
    structured payload, and confirm version + variant with the user before launching.

    Args:
        version: Image tag to pin ("latest" resolves the newest stable APIM release).
        variant: gateway base — "default" or "kafka".
        instance: unique name to run several stacks at once (default "default").
        features: overlays to layer on, e.g. ["prometheus","redis-rate-limit"]. DEFAULTS
            ("debug-logging") are applied to EVERY deploy on top of whatever you pass —
            opt out per-deploy by prefixing with "-" (features=["-debug-logging"]), or
            machine-wide via APIM_DEFAULT_FEATURES="". The result is reported back as
            `features`, so you can always see what actually got layered on.
        pull: Pull images before up (default).
        down_conflicting: down conflicting projects first (no -v; data kept).
        recreate: `up -d --force-recreate`. ALSO: on an already-running instance whose
            requested version/variant/features DIFFER, recreate=True reconfigures it in
            place (down+up, volumes kept) in one call — the fast path for config iteration.
        license: Path to a license.key. Empty = APIM_LICENSE env, else ~/.gravitee/license.key.
    """
    if variant not in apim.VARIANTS:
        return {"status": "blocked", "message": f"unknown variant '{variant}'; use one of {list(apim.VARIANTS)}."}
    # Defaults-on: DEFAULT_FEATURES are layered into every deploy; "-name" opts out.
    features = apim.resolve_features(features)
    bad = apim.unknown_features(features)
    if bad:
        return {"status": "blocked",
                "message": f"unknown feature(s) {bad}; built-in: {list(apim.FEATURES)} "
                           f"(prefix with '-' to opt out of a default: {list(apim.default_features())}). "
                           f"For a CUSTOM feature, drop apim-feature-<name>.yml into "
                           f"{apim.features_dir()} (or set APIM_FEATURES_DIR) and pass <name> here.",
                "features_dir": str(apim.features_dir())}
    if not apim.supports_instances(variant) and instance != "default":
        return {"status": "blocked",
                "message": (f"the {variant} variant is single-instance — fixed *.kafka.local certs and "
                            "broker ports (9091, 9093–9096 are literals; a port offset can't resolve the "
                            "cert/hostname collision). Use instance='default'.")}
    docker_err = runner.docker_running_error()
    if docker_err:
        return {"status": "blocked", "message": docker_err}

    resolved, err = apim.resolve_version(version)
    if err:
        return {"status": "blocked", "message": err}

    # "Already up" = the tracked launcher is alive (mid-start) OR the project has running
    # containers (authoritative: the launcher exits once `up -d` returns). When the requested
    # version/variant/features DIFFER from what's running, recreate=True reconfigures IN PLACE
    # (down+up, volumes kept) so a config-iteration is ONE call, not down-then-up.
    fresh_start = not (apim.is_up_running(instance) or apim.stack_running(variant, instance))
    if not fresh_start:
        cur_variant = apim.current_variant(instance) or variant
        cur_version = apim.current_version(instance)
        cur_features = list(apim.current_features(instance) or [])
        same_config = (cur_variant == variant and cur_version in (None, resolved)
                       and set(cur_features) == set(features))
        project = apim.project_for(variant, instance)
        if same_config or not recreate:
            running_config = {"variant": cur_variant, "version": cur_version, "features": sorted(cur_features)}
            requested_config = {"variant": variant, "version": resolved, "features": sorted(features)}
            if same_config:
                msg = (f"APIM instance '{instance}' is already running with the SAME config "
                       f"(project {project}); nothing to do — inspect apim_status(instance='{instance}').")
            else:
                msg = (f"APIM instance '{instance}' is already running with a DIFFERENT config "
                       "(see running_config vs requested_config). To APPLY the change in ONE call, "
                       f"re-run apim_up(instance='{instance}', recreate=True, …) — it reconfigures in "
                       f"place (down+up, volumes kept). Or apim_down(instance='{instance}') first.")
            return {"status": "already_running", "instance": instance, "project": project,
                    "same_config": same_config, "running_config": running_config,
                    "requested_config": requested_config, "message": msg}
        # Different config + recreate=True → reconfigure IN PLACE: down the running project
        # (keep volumes) using its CURRENT variant/features, then fall through to the normal
        # up path below with the new config.
        apim.run_down(180, variant=cur_variant, instance=instance, features=cur_features)
    else:
        # Fresh start: drop any override/snapshot a down-that-bypassed-stacker left behind,
        # BEFORE compose files are assembled — otherwise a stale override would silently
        # re-apply. (tf state is data-bound and kept: preserved volumes = same data.)
        _clear_ephemeral_config(apim.project_for(variant, instance))

    license_path, license_src = apim.resolve_license(license)
    if apim.requires_license(variant) and not license_path:
        return {"status": "blocked",
                "message": ("the kafka variant needs an EE license with the Kafka Gateway "
                            "feature — none found. Drop it at ~/.gravitee/license.key, set "
                            "APIM_LICENSE, or pass license=/path/to/license.key.")}
    if apim.features_require_license(features) and not license_path:
        return {"status": "blocked",
                "message": (f"feature(s) {[f for f in features if f in apim.FEATURES_REQUIRING_LICENSE]} "
                            "need an EE license — none found. Drop it at ~/.gravitee/license.key, set "
                            "APIM_LICENSE, or pass license=/path/to/license.key.")}

    warnings = []
    mem = runner.docker_total_memory_gib()
    if variant == "kafka" and mem is not None and mem < 15.5:
        warnings.append(f"Docker has ~{mem:.1f} GiB; the Kafka stack wants >= 16 GiB.")

    # Feature gotchas (surfaced so an assistant sees them). For alert-engine on a FRESH
    # volume set specifically, the gateway must be restarted after healthy or alerts never
    # fire — check volume freshness BEFORE `up` creates them.
    feature_gotchas = [g for f in features if (g := apim.feature_gotcha(f))]
    fresh_volumes = apim.volumes_fresh(variant, instance)
    if "alert-engine" in features and fresh_volumes:
        warnings.append(
            "ALERT-ENGINE + FRESH VOLUMES: once the stack is healthy you MUST restart the "
            "gateway — apim_alert_engine_fix(instance) — or alerts SILENTLY never fire "
            "(the gateway caches installation=null on a cold Mongo, and every alert's "
            "auto-injected 'installation EQUALS' filter then drops every event).")

    # Taking over an EXISTING (non-fresh) instance with a DIFFERENT version reuses its
    # volumes — warn (esp. downgrades: an older mgmt-api against newer Mongo data).
    prev_version = apim.current_version(instance)
    version_change = None
    if prev_version and not fresh_volumes and prev_version != resolved:
        version_change = {"was": prev_version, "now": resolved,
                          "downgrade": apim.is_downgrade(resolved, prev_version)}
        if version_change["downgrade"]:
            warnings.append(
                f"DOWNGRADE ON EXISTING VOLUMES: instance '{instance}' last ran {prev_version}; "
                f"starting {resolved} runs an OLDER management-api against Mongo data written by "
                f"{prev_version} — it may mishandle newer documents (upgraders only run forward). "
                "For a clean downgrade, apim_down(instance, volumes=True) first (WIPES data).")
        else:
            warnings.append(f"instance '{instance}' last ran {prev_version}; now starting "
                            f"{resolved} on the SAME project + volumes (data reused).")

    offset = apim.allocate_offset(variant, instance, features)
    if offset is None:
        return {"status": "blocked",
                "message": f"no free host-port band for a new APIM instance (tried offsets up to {apim.MAX_OFFSET}). "
                           "Down an existing instance first (apim_list to see them)."}
    try:
        plan = apim.plan_ports(offset, variant, features)
    except (RuntimeError, ValueError) as e:
        return {"status": "blocked", "message": f"could not read compose config: {e}"}
    ports, port_env, role_ports = plan["ports"], plan["port_env"], plan["urls"]

    # A coexist instance (offset > 0) means a SECOND console on localhost. Browser cookies
    # are host-scoped, not port-scoped, so localhost:<a> and localhost:<b> share one jar —
    # logging into one console silently logs you out of the other. Advise Incognito.
    if offset:
        warnings.append(
            "MULTIPLE CONSOLES SHARE BROWSER COOKIES: this is a second APIM console on "
            "localhost, and browser cookies are scoped by host (not port), so both consoles "
            "share one cookie jar — signing into this one logs you out of the other. Open "
            "THIS console in an Incognito/private window (or a separate browser profile) to "
            "keep the two sessions independent.")

    conflicts = apim.detect_conflicts(ports, variant, instance)
    downed = []
    if conflicts:
        blocked = _unresolvable_conflicts(conflicts, f"APIM instance '{instance}'")
        if blocked:
            return blocked
        if not down_conflicting:
            suggest = {"down_the_other": {"tool": "apim_up",
                                          "args": {"version": version, "instance": instance, "down_conflicting": True}}}
            if instance == "default":
                suggest["run_another_instance"] = {"tool": "apim_up", "args": {"version": version, "instance": "b"}}
            return {
                "status": "port_conflict",
                "version": resolved, "instance": instance, "offset": offset,
                "message": (
                    f"port(s) needed by APIM instance '{instance}' are held by other stack(s): "
                    f"{[(c['port'], c['project']) for c in conflicts]}. APIM was NOT started. "
                    "down_conflicting=true to free them"
                    + (", or run a named instance to coexist (e.g. instance='b')." if instance == "default" else ".")
                ),
                "conflicts": conflicts,
                "conflicting_projects": sorted({c["project"] for c in conflicts}),
                "suggest": suggest,
            }
        for proj in sorted({c["project"] for c in conflicts}):
            res = apim.down_project(proj)
            downed.append({"project": proj, "returncode": res["returncode"]})

    log_path = apim.up_log_path(instance)
    log_path.write_bytes(b"")
    proc = apim.launch_up_background(resolved, pull, recreate, port_env, license_path,
                                    log_path, variant, instance, features)
    started = _now_iso()
    apim.record_up(proc, resolved, variant, instance, offset, license_path, role_ports, ports,
                   log_path, started, features)
    _write_compose_snapshot(apim.project_for(variant, instance),
                            lambda: apim.rendered_compose(instance))

    result = {
        "status": "starting",
        "version": resolved,
        "variant": variant,
        "features": features,
        "feature_gotchas": feature_gotchas or None,
        "fresh_volumes": fresh_volumes,
        "version_change": version_change,
        "instance": instance,
        "project": apim.project_for(variant, instance),
        "mode": "coexist" if offset else "canonical",
        "port_offset": offset,
        "pid": proc.pid,
        "log_path": str(log_path),
        "compose_file": str(apim.compose_file(variant)),
        "pull": pull,
        "recreate": recreate,
        "license": {"mounted": bool(license_path), "path": license_path, "source": license_src},
        "downed_conflicts": downed,
        "ports": ports,
        "urls": _apim_urls(role_ports),
        "warnings": warnings,
        "started": started,
        "next": f"Call apim_wait(instance='{instance}') — it returns the moment the stack is "
                "healthy (or fails fast). Do NOT write your own sleep loop.",
    }
    if variant == "kafka":
        result["kafka"] = _kafka_demo(apim.project_for("kafka", instance), role_ports)
    return result


def _kafka_demo(project: str, role_ports: dict) -> dict:
    """Ready-to-run guidance for the Kafka variant (accurate container names)."""
    client = f"{project}-kafka-client-1"
    broker = f"{project}-kafka-1"
    console = role_ports.get("console", 8084)
    return {
        "bootstrap": "foo.kafka.local:9092 (or bar.; TLS/SNI)",
        "verify_listener": "apim_logs('apim-gateway') → 'Kafka server ready to accept connections on port 9092'",
        "one_time_console_setup": [
            f"Open http://localhost:{console} (admin/admin). This config lives in Mongo, so do it once per fresh build.",
            "Organization → Entrypoints & Sharding Tags → Entrypoint Configuration → "
            "Default Kafka Bootstrap Domain Pattern = {apiHost}.kafka.local  "
            "(the field defaults to just {apiHost} — the .kafka.local suffix MUST be appended so "
            "SNI/DNS line up with the *.kafka.local cert + foo.kafka.local alias). Default Kafka port = 9092.",
            "Create a Kafka API: Protocol Kafka, host prefix 'foo', endpoint PLAINTEXT to kafka:9091, "
            "Keyless plan, Save & Deploy.",
        ],
        "commands": {
            # single-line (zsh breaks on multi-line pastes with # comments or \ continuations)
            "produce": (f"docker exec -it {client} bash -c \"/opt/kafka/bin/kafka-console-producer.sh "
                        "--bootstrap-server foo.kafka.local:9092 "
                        "--producer.config /app/config/kafka-keyless-plan-ssl.properties --topic client-topic-1\""),
            "consume_via_gateway": (f"docker exec -it {client} bash -c \"/opt/kafka/bin/kafka-console-consumer.sh "
                        "--bootstrap-server foo.kafka.local:9092 "
                        "--consumer.config /app/config/kafka-keyless-plan-ssl.properties --topic client-topic-1 "
                        "--from-beginning --group demo-grp --timeout-ms 20000\""),
            "verify_broker_direct": (f"docker exec {broker} /opt/kafka/bin/kafka-console-consumer.sh "
                        "--bootstrap-server localhost:9091 --topic client-topic-1 "
                        "--partition 0 --offset earliest --timeout-ms 15000"),
        },
        "notes": [
            "First produce to a new topic logs a one-time UNKNOWN_TOPIC_OR_PARTITION warning — benign "
            "(auto.create.topics.enable=true).",
            "Consumer-group reads now work: the broker sets offsets.topic.replication.factor=1 (single-broker), "
            "so __consumer_offsets is created and group coordination succeeds. For a coordination-free sanity "
            "check use verify_broker_direct (--partition 0 --offset earliest).",
            "kafka + kafka-client have restart: unless-stopped, so they survive a Docker/VM restart; after an "
            "explicit apim_down they're removed — apim_up(variant='kafka') to bring them back.",
        ],
    }


@mcp.tool()
def apim_status(instance: str = "default") -> dict:
    """Status of an APIM instance: overall verdict + per-service health, version,
    variant, project, and access URLs. Pass `instance` to target a named stack."""
    return _apim_summarize(instance)


def _render_override_yaml(overrides: dict, project: str) -> str:
    def q(v):
        return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'
    lines = [
        f"# Rendered gravitee_* OVERRIDES for {project} — the values stacker + your overlays",
        "# actually set (fully interpolated). Edit any value below, then apply with:",
        "#   apim_config(instance=..., action='apply')",
        "# This is the OVERRIDES layer only — the image's gravitee.yml has many more HIDDEN",
        "# defaults (e.g. email.enabled) not shown here. EPHEMERAL: this override applies to the",
        "# CURRENTLY-RUNNING stack (edit → apply) and is DELETED on down — a fresh up starts from",
        "# base+features, never this file. For config you want on EVERY stack, make a feature",
        "# overlay in ~/.gravitee/stacker-features instead.",
        "services:",
    ]
    for svc in sorted(overrides):
        lines.append(f"  {svc}:")
        lines.append("    environment:")
        for k, val in sorted(overrides[svc].items()):
            lines.append(f"      {k}: {q(val)}")
    return "\n".join(lines) + "\n"


def _config_yaml_refs(project: str, services) -> dict:
    """Dump each config service's in-image gravitee.yml (the hidden defaults) to a read-only
    reference file. Best-effort — returns {service: path or reason}. Finds the file generically
    at /opt/<product>/config/gravitee.yml, so it works across apim/am/gamma."""
    out = {}
    for svc in services:
        cid = subprocess.run(["docker", "compose", "-p", project, "ps", "-q", svc],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        if not cid:
            out[svc] = "service not running"
            continue
        cat = subprocess.run(
            ["docker", "exec", cid, "sh", "-c", "cat $(ls /opt/*/config/gravitee.yml 2>/dev/null | head -1)"],
            capture_output=True, text=True, timeout=20)
        if cat.returncode != 0 or not cat.stdout.strip():
            out[svc] = "could not read gravitee.yml"
            continue
        ref = runner.gravitee_yaml_path(project, svc)
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(cat.stdout)
        out[svc] = str(ref)
    return out


def compose_snapshot_path(project: str):
    """Where the auto-generated full-compose SNAPSHOT lives for a project (per-project subfolder).
    Named `compose-snapshot` (not `override`) so it reads as read-only next to the editable one."""
    return runner.compose_snapshot_path(project)


def _write_compose_snapshot(project: str, compose_fn) -> "str | None":
    """Write the full rendered compose for a project as a read-only SNAPSHOT artifact.

    Auto-produced on every *_up and refreshed on config apply/reset so the snapshot always
    matches the live stack (never stale); DELETED on down. It is NOT the config source —
    edits go in <project>.override.yml, which survives version/feature/coexist changes;
    this snapshot is regenerated and would clobber any edits. Best-effort: any failure is
    swallowed so it never blocks an up/down. Set STACKER_COMPOSE_DUMP=0 to disable."""
    if os.environ.get("STACKER_COMPOSE_DUMP", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        rendered = compose_fn()
    except Exception:
        return None
    if not rendered:
        return None
    path = compose_snapshot_path(project)
    header = (
        f"# ⚠ READ-ONLY SNAPSHOT — auto-generated by gravitee-stacker for project '{project}'.\n"
        f"# This is a frozen picture of the fully-rendered compose, NOT the config source.\n"
        f"# DO NOT EDIT: it is rewritten on every up and on config apply/reset (your edits\n"
        f"#   would be clobbered) and DELETED on down. If it exists it matches the live stack.\n"
        f"# To CHANGE config, edit the editable diff sitting next to this file: override.yml\n"
        f"#   (that survives version/feature/coexist changes), then <stack>_config(action='apply').\n"
        f"# Regenerate this snapshot on demand: <stack>_config(action='show', compose=True).\n"
        f"# Disable auto-generation: export STACKER_COMPOSE_DUMP=0\n\n"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(header + rendered)
    except OSError:
        return None
    return str(path)


def _remove_compose_snapshot(project: str) -> None:
    """Drop the auto-generated compose snapshot (on down) so it can't go stale. Best-effort."""
    try:
        compose_snapshot_path(project).unlink(missing_ok=True)
    except OSError:
        pass


def _clear_ephemeral_config(project: str) -> None:
    """On DOWN, clear this project's per-run config: the read-only snapshot AND the editable
    override. The override is scoped to the running stack (edit → apply while it's up); it is NOT
    persistent, so a fresh up of this project starts from base+features, never a stale override.
    For config you want on EVERY stack, use a feature overlay (~/.gravitee/stacker-features)."""
    _remove_compose_snapshot(project)
    try:
        runner.override_path(project).unlink(missing_ok=True)
    except OSError:
        pass
    # tidy the now-possibly-empty project folder (keep it if reference dumps remain)
    try:
        d = runner.project_config_dir(project)
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    except OSError:
        pass


def _stack_config(instance, action, full, *, tool, project, services, override_path,
                  running, rendered_fn, recreate_fn, compose=False, compose_fn=None) -> dict:
    """Shared view/tweak-config logic for apim_config / am_config / gamma_config."""
    wait = tool.replace("_config", "_wait")
    if action not in ("show", "apply", "reset"):
        return {"status": "error", "message": "action must be 'show', 'apply', or 'reset'."}

    if action == "reset":
        if not override_path.is_file():
            return {"status": "noop", "instance": instance, "message": "no config override to reset."}
        override_path.unlink(missing_ok=True)
        res = recreate_fn()
        if compose_fn:
            _write_compose_snapshot(project, compose_fn)  # refresh the dump post-reset
        return {"status": "reset" if res.get("ok") else "error", "instance": instance,
                "removed": str(override_path), "recreate_ok": res.get("ok"),
                "next": f"Call {wait}(instance='{instance}') — config reverted to base+features."}

    if action == "apply":
        if not override_path.is_file():
            return {"status": "error",
                    "message": f"no override file yet — run {tool}(instance='{instance}') first, edit "
                               f"{override_path}, then apply."}
        res = recreate_fn()
        if compose_fn:
            _write_compose_snapshot(project, compose_fn)  # refresh the dump post-apply
        return {"status": "applied" if res.get("ok") else "error", "instance": instance,
                "applied_file": str(override_path), "recreate_ok": res.get("ok"),
                "output_tail": (res.get("output") or "")[-800:],
                "next": f"Call {wait}(instance='{instance}') — then the edited values are live."}

    # action == "show"
    if not running:
        return {"status": "not_running", "instance": instance,
                "message": f"instance '{instance}' isn't running — start it first."}
    try:
        overrides = rendered_fn()
    except (RuntimeError, ValueError) as e:
        return {"status": "error", "message": f"could not read config: {e}"}
    override_path.parent.mkdir(parents=True, exist_ok=True)
    override_path.write_text(_render_override_yaml(overrides, project))
    out = {"status": "ok", "instance": instance, "override_file": str(override_path),
           "overrides": {svc: sorted(kv.keys()) for svc, kv in overrides.items()},
           "count": sum(len(kv) for kv in overrides.values()),
           "note": ("These are the OVERRIDES only — the image's gravitee.yml holds many more HIDDEN "
                    "defaults (e.g. email.enabled=false) not shown here. Pass full=True to dump them for "
                    f"reference. Edit values in the override file, then {tool}(instance, action='apply')."),
           "next": f"Edit {override_path}, then {tool}(instance='{instance}', action='apply')."}
    if full:
        out["hidden_defaults_note"] = ("Read-only reference: the in-image gravitee.yml (ALL defaults). "
                                       "To change one, add a gravitee_* line to the override file.")
        out["full_config_refs"] = _config_yaml_refs(project, services)
    if compose and compose_fn:
        ref = _write_compose_snapshot(project, compose_fn)
        out["compose_snapshot_file"] = ref or "could not render compose (is the instance tracked?)"
        if ref:
            out["compose_snapshot_note"] = ("READ-ONLY SNAPSHOT of the FULL rendered compose (every "
                                            "service, image, port, volume, network + all env, fully "
                                            "interpolated). Auto-written on every up, removed on down; "
                                            "compose=True just force-refreshes it. Do NOT edit it — "
                                            "change config via the .override.yml, not here.")
    return out


@mcp.tool()
def apim_config(instance: str = "default", action: str = "show", full: bool = False,
                compose: bool = False) -> dict:
    """View + tweak the RENDERED gravitee_* config overrides on a running APIM instance.

    Surfaces the config values stacker + your overlays actually set (fully interpolated) — the
    top OVERRIDES layer, NOT the image's hidden gravitee.yml defaults (email.enabled, ratelimit,
    cors, …). action="show" (default) (re)writes an editable
    ~/.gravitee/stacker-config/<project>/override.yml; "apply" recreates gateway+management-api
    so edits take effect (volumes kept, ~20s → apim_wait); "reset" reverts. Config is startup-time,
    so "on the fly" = edit → recreate. The override is EPHEMERAL — scoped to the running stack and
    DELETED on down, so a fresh up starts from base+features (never a stale override). For config
    you want on EVERY stack, make a feature overlay in ~/.gravitee/stacker-features instead.

    Read-only reference dumps on `show`: full=True writes each service's in-image gravitee.yml
    (all HIDDEN defaults); compose=True force-refreshes the full-compose SNAPSHOT
    (<project>.compose-snapshot.yml) — which is ALSO auto-written on every up and deleted on
    down. The snapshot is read-only (edits go in the .override.yml); it's the whole stack the
    override diff doesn't repeat, every service/image/port/volume/network + all env, resolved.
    """
    variant = apim.current_variant(instance) or "default"
    return _stack_config(
        instance, action, full, tool="apim_config",
        project=apim.project_for(variant, instance), services=apim.CONFIG_SERVICES,
        override_path=apim.config_override_path(variant, instance),
        running=(apim.is_up_running(instance) or apim.stack_running(variant, instance)),
        rendered_fn=lambda: apim.rendered_overrides(variant, instance, apim.current_features(instance)),
        recreate_fn=lambda: apim.recreate_gateway(instance),
        compose=compose, compose_fn=lambda: apim.rendered_compose(instance))


@mcp.tool()
def apim_tf_plan(instance: str = "default", config_dir: str = "", backend: str = "compose") -> dict:
    """Preview (terraform plan) a declarative config against a running APIM via the Automation API.

    Terraform here is SEED / DECLARE, not continuous reconcile: use it to stand up a scenario
    (APIs, applications, subscriptions…), then interact with the stack normally. `config_dir` is a
    folder of your resource `.tf` files (the `gravitee-io/apim` PROVIDER block is generated for you —
    don't include one). Always run this before apim_tf_apply: it shows the drift, so a revert of any
    change you made in the console is never silent.

    Stacker auto-selects the provider version for the running APIM (4.12+→1.2.x, 4.11→1.0.x,
    4.9/4.10→0.5.x; <4.9 is unsupported) and warns about resources that need a newer APIM (portals
    ≥4.13, authorization ≥4.14, MCP ≥4.13). State lives in <project>/tf/ and is reset when the
    instance's volumes are wiped. (This is platform CONTENT; apim_config is platform SETTINGS.)
    `backend="helm"` targets a kind instance from helm_up instead of a compose one (all apim_tf_*
    tools take it).
    """
    return terraform.run(instance, "plan", config_dir or None, backend)


@mcp.tool()
def apim_tf_apply(instance: str = "default", config_dir: str = "", backend: str = "compose") -> dict:
    """Apply a declarative config to a running APIM via the Automation API (terraform apply).

    Creates/updates the resources in `config_dir`'s `.tf` files on the live stack (runs an implicit
    plan first; output included). SEED/DECLARE — apply once to set up the scenario, then interact.
    NOTE: re-applying reconciles to the HCL, so it will REVERT changes you made by hand in the
    console; run apim_tf_plan first to see what it will change. Never auto-runs on up. See
    apim_tf_plan for provider auto-selection, version gating, and state lifecycle.
    """
    return terraform.run(instance, "apply", config_dir or None, backend)


@mcp.tool()
def apim_tf_destroy(instance: str = "default", config_dir: str = "", backend: str = "compose") -> dict:
    """Destroy the Terraform-managed resources on a running APIM (terraform destroy).

    Removes what a prior apim_tf_apply created, from the tracked state. `config_dir` is optional
    (the last-applied config is already staged in <project>/tf/); pass it to re-sync first.
    """
    return terraform.run(instance, "destroy", config_dir or None, backend)


@mcp.tool()
def apim_tf_seed(instance: str = "default", pack: str = "demo", action: str = "apply",
                 backend: str = "compose") -> dict:
    """Apply a BUNDLED Terraform seed pack to a running APIM — ready-made platform content.

    This is the fast way to populate a fresh stack with realistic data (the thing a raw stack
    lacks). The default `demo` pack stands up the full governance chain: an API with an API-KEY
    plan, a consumer application, and a subscription (with a known key) — so the API is immediately
    callable: `curl -H "X-Gravitee-Api-Key: tfdemoapikey1234567890abcdefghij" http://localhost:<gw>/tf-demo-echo/`.

    `action="apply"` (default) creates it; `action="plan"` previews. Packs are version-safe (core
    resources only) and run through the same provider auto-selection + gating as apim_tf_apply; the
    state is reset when the instance's volumes are wiped, so re-seed any fresh stack in one call.
    Unknown `pack` returns the list of available packs. Remove a seeded pack with apim_tf_destroy.
    """
    pd = terraform.pack_dir(pack)
    if pd is None:
        return {"status": "error", "message": f"unknown pack '{pack}'.",
                "available_packs": terraform.list_packs()}
    return terraform.run(instance, "plan" if action == "plan" else "apply", str(pd), backend)


@mcp.tool()
def apim_list() -> dict:
    """List tracked APIM instances (for coexist) with their status — PLUS what's actually
    running on Docker.

    IMPORTANT: the `instances` list reflects stacker's own run-records, NOT reality — it's
    blind to quick-setups and can report a stale record as authoritative (e.g. show a
    tracked instance "down" while its ports are actually held by something else). So this
    also returns `other_stacks_on_apim_ports`: any Docker project (quick-setups
    `gravitee-qs-*`, gamma, or an untracked stack) holding the canonical APIM ports
    8082–8085 that ISN'T a tracked instance. Before assuming ports are free, prefer
    `stack_preflight` (it probes actual port occupancy)."""
    instances = []
    for name in apim.known_instances():
        s = _apim_summarize(name)
        instances.append({"instance": name, "overall": s["overall"], "variant": s["variant"],
                          "features": s.get("features"), "version": s["version"],
                          "project": s["project"], "mode": s["mode"], "urls": s["urls"]})
    foreign = apim.foreign_apim_port_holders()
    out = {"status": "ok", "count": len(instances), "instances": instances,
           "other_stacks_on_apim_ports": foreign or None}
    if foreign:
        out["note"] = ("canonical APIM ports 8082–8085 are held by non-tracked project(s) "
                       f"{sorted({h['project'] for h in foreign})} (e.g. a quick-setup). "
                       "apim_up on the default instance would port-conflict; use stack_preflight.")
    return out


@mcp.tool()
def apim_down(instance: str = "default", timeout_seconds: int = 180, volumes: bool = False) -> dict:
    """Stop an APIM instance (`docker compose down`). Volumes are PRESERVED by default;
    pass volumes=True (`down -v`) to also wipe its data — needed for a clean version
    downgrade (an older management-api mishandles Mongo data written by a newer one)."""
    variant = apim.current_variant(instance)
    result = apim.run_down(timeout_seconds, variant, instance, apim.current_features(instance), volumes)
    apim.forget_up(instance)
    project = apim.project_for(variant, instance)
    _clear_ephemeral_config(project)
    if volumes:
        terraform.reset_state(project)  # data-bound: wiping Mongo invalidates the tfstate
    if result["timed_out"]:
        return {"status": "timeout", "instance": instance, "message": f"down exceeded {timeout_seconds}s.",
                "stdout_tail": (result["stdout"] or "")[-2000:],
                "stderr_tail": (result["stderr"] or "")[-2000:]}
    return {"status": "ok" if result["returncode"] == 0 else "error", "instance": instance,
            "volumes_removed": volumes, "returncode": result["returncode"],
            "stdout": result["stdout"], "stderr": result["stderr"]}


@mcp.tool()
def apim_logs(service: str, lines: int = 100, instance: str = "default") -> dict:
    """Tail logs for one service of an APIM instance (incl. feature services like
    apim-prometheus / apim-redis)."""
    variant = apim.current_variant(instance)
    features = apim.current_features(instance)
    valid = apim.service_names(variant, instance, features)
    if service not in valid:
        return {"status": "invalid_service", "message": f"unknown service '{service}'.",
                "valid_services": valid}
    p = apim.compose_logs(service, lines, variant, instance, features)
    return {"status": "ok" if p.returncode == 0 else "error", "service": service,
            "instance": instance, "lines": lines, "returncode": p.returncode,
            "logs": p.stdout or p.stderr}


@mcp.tool()
def apim_latest_version() -> dict:
    """Resolve the newest stable Gravitee APIM release tag (from the APIM repo)."""
    resolved, err = apim.resolve_version("latest")
    if err:
        return {"status": "error", "message": err}
    return {"status": "ok", "latest_version": resolved,
            "repo": "https://github.com/gravitee-io/gravitee-api-management"}


# ── Alert Engine helpers (for the alert-engine feature) ───────────────────────
def _ae_node(instance: str, path: str, method: str = "GET", body: dict = None) -> dict:
    """Call the AE node/management API (all endpoints under /_node, basic auth
    admin/adminadmin). Returns {status, http_status, body}."""
    base = apim.ae_mgmt_url(instance)
    if not base:
        return {"status": "error",
                "message": f"instance '{instance}' has no running alert-engine feature "
                           "(bring it up with apim_up(features=['alert-engine']))."}
    url = f"{base}/_node/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Basic " + base64.b64encode(b"admin:adminadmin").decode())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode(errors="replace")
            code = r.status
    except urllib.error.HTTPError as e:
        text, code = e.read().decode(errors="replace"), e.code
    except (urllib.error.URLError, OSError) as e:
        return {"status": "error",
                "message": f"could not reach AE node API at {url}: {e}. If the stack was "
                           "just started, give it a moment; if it persists, recreate the "
                           "alert-engine service so it picks up gravitee_services_core_http_host=0.0.0.0."}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = text
    return {"status": "ok" if code < 400 else "error", "http_status": code, "url": url, "body": parsed}


@mcp.tool()
def apim_alert_engine_fix(instance: str = "default") -> dict:
    """Restart the gateway of an alert-engine instance — the fix for the fresh-volume bug
    where alerts silently never fire.

    On a cold boot against an empty Mongo the gateway caches installation=null (the mgmt-api
    hadn't written the installation record yet); every console alert's auto-injected
    `installation EQUALS <uuid>` filter then drops every REQUEST event. Restarting the
    gateway re-resolves the (now-written) installation id. Run this ONCE after the stack is
    healthy on a fresh-volume alert-engine deploy."""
    res = apim.restart_gateway(instance)
    if not res.get("ok") and res.get("error"):
        return {"status": "error", "instance": instance, "message": res["error"]}
    return {"status": "ok" if res.get("ok") else "error", "instance": instance,
            "restarted": "apim-gateway", "returncode": res.get("returncode"),
            "next": "Give the gateway ~30s, then confirm: apim_logs('apim-gateway', instance) "
                    "should show NODE_HEARTBEAT with a non-null installation, and a matching "
                    "alert now fires (AE log 'Received alert event ... type=REQUEST' → 'Webhook sent!')."}


@mcp.tool()
def ae_log_level(instance: str = "default", level: str = "DEBUG",
                 logger: str = "com.graviteesource.ae") -> dict:
    """Set an Alert Engine logger's level at runtime (no restart) via /_node/logging.

    Handy for diagnosing why an alert doesn't fire. Default flips the whole AE package to
    DEBUG. WARNING (per the AE node API): an UNPARSEABLE level string resolves to null and
    silently RESETS that logger rather than erroring — pass a valid level (DEBUG/INFO/WARN…).
    Returns the full current logger→level map."""
    return _ae_node(instance, "logging", method="POST", body={logger: level})


@mcp.tool()
def ae_trigger_dump(instance: str = "default", trigger_id: str = "") -> dict:
    """Dump the alert triggers AS THE ENGINE HOLDS THEM (/_node/triggers[/<id>]).

    Diffing a trigger's `filters` against a REQUEST event's `properties` is the ONLY way to
    catch a silent filter rejection (e.g. the `installation EQUALS <uuid>` filter dropping
    every event when the gateway cached installation=null — see apim_alert_engine_fix).
    Pass `trigger_id` for one trigger, or omit for all."""
    path = f"triggers/{trigger_id}" if trigger_id else "triggers"
    return _ae_node(instance, path)


# ── APIM plugin management (catalog + bundled + install) ──────────────────────
@mcp.tool()
def apim_plugin_search(query: str = "", type: str = "") -> dict:
    """Search the Gravitee plugin CATALOG (download.gravitee.io) — everything you can add.

    Lists plugin artifacts by name + type + latest version. `query` filters by substring
    (e.g. "keycloak", "cache", "jwt"); `type` narrows to one of connectors, endpoints,
    entrypoints, fetchers, notifiers, policies, reporters, repositories, resources,
    service-discovery, services, tracers. With no query it lists everything under `type`.

    Covers OSS *and* EE plugins (EE ones need an APIM license at runtime). To see what's
    already BUNDLED in a version (no need to add), use apim_plugin_bundled. To check
    compatibility of a specific plugin, use apim_plugin_info.
    """
    if type and type not in plugins.PLUGIN_TYPES:
        return {"status": "error", "message": f"unknown type '{type}'; use one of {list(plugins.PLUGIN_TYPES)}."}
    if not query and not type:
        return {"status": "error",
                "message": "provide a `query` (e.g. 'keycloak') or a `type` — listing ALL plugins across all "
                           f"types is slow. Types: {list(plugins.PLUGIN_TYPES)}."}
    try:
        results = plugins.search(query, type)
    except Exception as e:  # network/XML
        return {"status": "error", "message": f"catalog query failed: {e}"}
    out = {"status": "ok", "query": query, "type": type or "all", "count": len(results),
           "plugins": results,
           "note": "Add one with apim_plugin_add(name). Check compatibility first with "
                   "apim_plugin_info(name). Version numbers are the plugin's own line — NOT the APIM version."}
    if not results:
        # A zero-result read must NOT be mistaken for "this plugin doesn't exist". The catalog
        # only covers the artifact families below; NODE-level plugins are shipped INSIDE the
        # images, not published to it — so `apim_plugin_bundled` is where to look for those.
        out["no_results_note"] = (
            f"No catalog match for query={query!r} type={type or 'any'}. This does NOT mean the "
            "plugin doesn't exist — the download.gravitee.io catalog only covers these families: "
            f"{list(plugins.PLUGIN_TYPES)}. NODE-level plugins (gravitee-node-*: cluster/cache "
            "standalone e.g. hazelcast, the DSP distributed-sync bits) are bundled inside the APIM "
            "images and are NOT in this catalog — list them with apim_plugin_bundled(component=…) "
            "instead. Also try a broader query or drop the type filter.")
    return out


@mcp.tool()
def apim_plugin_info(name: str, version: str = "latest", type: str = "") -> dict:
    """Inspect a catalog plugin: its manifest + which APIM version it was BUILT FOR.

    Downloads the plugin and reads the build metadata embedded in its jar (pom.xml) →
    the APIM baseline it targets (`gravitee-apim.version`, or the older
    `gravitee-gateway-api.version`). Use this to sanity-check compatibility before adding,
    since a plugin's version is its own line, not the APIM version.

    Args:
        name: plugin artifact (e.g. "gravitee-resource-oauth2-provider-keycloak").
        version: "latest" (default) or an explicit version.
        type: optional plugin type; auto-detected if omitted.
    """
    ptype = type or plugins.find_type(name)
    if not ptype:
        return {"status": "error", "message": f"could not find plugin '{name}' in the catalog; check the name via apim_plugin_search."}
    resolved = plugins.latest_version(ptype, name) if version in ("", "latest") else version
    if not resolved:
        return {"status": "error", "message": f"no versions found for '{name}' ({ptype})."}
    info = plugins.plugin_info(ptype, name, resolved)
    info["status"] = "error" if info.get("error") else "ok"
    return info


@mcp.tool()
def apim_plugin_bundled(version: str = "latest", component: str = "gateway") -> dict:
    """List the plugins BUNDLED in an APIM image (already loaded — no need to add).

    Runs `ls plugins/` inside graviteeio/apim-<component>:<version> (pulls the image if
    not cached — that can take a while the first time). component: "gateway" or
    "management-api". Compare against apim_plugin_search to see what's extra vs. bundled.
    """
    if component not in ("gateway", "management-api"):
        return {"status": "error", "message": "component must be 'gateway' or 'management-api'."}
    resolved, err = apim.resolve_version(version)
    if err:
        return {"status": "error", "message": err}
    docker_err = runner.docker_running_error()
    if docker_err:
        return {"status": "blocked", "message": docker_err}
    rows, err = plugins.bundled_plugins(resolved, component)
    if err:
        return {"status": "error", "version": resolved, "message": err}
    return {"status": "ok", "version": resolved, "component": component,
            "count": len(rows), "bundled": rows}


@mcp.tool()
def apim_plugin_add(source: str, version: str = "latest", type: str = "", instance: str = "default") -> dict:
    """Add a plugin to a running APIM instance (download → plugins-ext → reload).

    Follows Gravitee's documented approach: drop the plugin zip into the gateway's
    `plugins-ext` dir and restart the node. This tool downloads the plugin, then recreates
    the instance's gateway + management-api to load it.

    `source` is EITHER a plugin artifact name (e.g. "gravitee-resource-oauth2-provider-
    keycloak") — with the type auto-detected and `version` resolved (latest by default) —
    OR a full download.gravitee.io URL to a plugin .zip (only that host is allowed).

    Note: a plugin's version is its OWN line, not the APIM version — check compatibility
    with apim_plugin_info first. EE plugins additionally need an APIM license on the stack.
    If the instance isn't running, the plugin is staged and loads on the next apim_up.

    This tool is for CATALOG plugins. To mount an arbitrary EXTRA file or env into the
    gateway/management-api (a config file, a hand-built jar, a custom logback), that's a
    feature OVERLAY, not a plugin: drop an `apim-feature-<name>.yml` into
    `~/.gravitee/stacker-features/` (or set APIM_FEATURES_DIR) and pass `<name>` to
    apim_up(features=[...]). See apim_up's docstring.
    """
    if source.startswith("http://") or source.startswith("https://"):
        url = source
    else:
        ptype = type or plugins.find_type(source)
        if not ptype:
            return {"status": "error", "message": f"could not find plugin '{source}' in the catalog (apim_plugin_search to find the name)."}
        resolved = plugins.latest_version(ptype, source) if version in ("", "latest") else version
        if not resolved:
            return {"status": "error", "message": f"no versions found for '{source}' ({ptype})."}
        url = plugins.plugin_url(ptype, source, resolved)

    fname, err = plugins.install(instance, url)
    if err:
        return {"status": "error", "message": err}

    if not apim.is_tracked(instance):
        return {"status": "staged", "instance": instance, "plugin": fname,
                "plugins_dir": str(apim.plugins_dir(instance)),
                "message": f"'{fname}' staged in plugins-ext but instance '{instance}' isn't running; "
                           "it will load on the next apim_up."}
    res = apim.recreate_gateway(instance)
    return {"status": "ok" if res.get("ok") else "error", "instance": instance, "plugin": fname,
            "url": url, "reloaded": res.get("ok"),
            "next": f"Poll apim_status(instance='{instance}'); check apim_logs('apim-gateway', instance='{instance}') "
                    f"for the plugin loading (and any license error if it's an EE plugin).",
            "recreate_output": res.get("output")}


@mcp.tool()
def apim_plugin_list(instance: str = "default") -> dict:
    """List an instance's plugins: user-ADDED (via apim_plugin_add) and, if running, the
    BUNDLED set loaded from the image."""
    added = plugins.installed(instance)
    out = {"status": "ok", "instance": instance, "added": added,
           "plugins_dir": str(apim.plugins_dir(instance))}
    if apim.is_tracked(instance):
        version = apim.current_version(instance) or "latest"
        rows, err = plugins.bundled_plugins(version, "gateway")
        out["bundled_gateway"] = rows if not err else f"(unavailable: {err})"
    return out


@mcp.tool()
def apim_plugin_remove(name: str, instance: str = "default") -> dict:
    """Remove a user-added plugin from an instance (deletes the zip + reloads if running).
    `name` is the zip filename or the artifact-name prefix."""
    if not plugins.remove(instance, name):
        return {"status": "not_found", "instance": instance,
                "message": f"no added plugin matching '{name}'; see apim_plugin_list.",
                "added": plugins.installed(instance)}
    reloaded = apim.recreate_gateway(instance).get("ok") if apim.is_tracked(instance) else None
    return {"status": "ok", "instance": instance, "removed": name, "reloaded": reloaded,
            "remaining": plugins.installed(instance)}


# ── standalone AM (Access Management) stack tools ─────────────────────────────
def _am_summarize(instance: str = "default") -> dict:
    up = am.up_process_status(instance)
    feats = up.get("features") or am.current_features(instance)
    rows = am.compose_ps(instance, feats)
    expected = am.service_names(instance, feats)
    by = {}
    for r in rows:
        svc = r.get("Service") or r.get("Name", "?")
        by[svc] = {
            "service": svc,
            "state": r.get("State", r.get("Status", "")),
            "health": r.get("Health") or None,
            "exit_code": r.get("ExitCode"),
            "label": _classify(r.get("State", r.get("Status", "")), r.get("Health", ""), r.get("ExitCode")),
        }
    labels = {s: (by[s]["label"] if s in by else "missing") for s in expected}
    all_ok = bool(labels) and all(l in _OK for l in labels.values())
    nothing = bool(labels) and all(l == "missing" for l in labels.values())

    if up.get("tracked") and up.get("running"):
        overall = "starting"
    elif up.get("tracked") and up.get("exit_code") not in (None, 0):
        overall = "failed"
    elif not expected or nothing:
        overall = "down"
    elif all_ok:
        overall = "healthy"
    else:
        overall = "partial"

    port = up.get("port") or am.current_port(instance)
    return {
        "overall": overall,
        "instance": instance,
        "version": up.get("version") or am.current_version(instance),
        "port": port,
        "project": am.project_for(instance),
        "features": list(feats or []),
        "up_process": up,
        "services": [{"service": s, **{k: by.get(s, {}).get(k) for k in ("state", "health", "exit_code")},
                      "label": labels[s]} for s in expected],
        "problems": [{"service": s, "label": labels[s]} for s in expected
                     if labels[s] in _BAD or labels[s] == "missing"],
        "urls": {**am.urls_for(port),
                 **({"mailpit": f"http://localhost:{am.feature_host_ports(feats, port)[0]}"}
                    if "mailpit" in (feats or []) and am.feature_host_ports(feats, port) else {})},
        "up_log_tail": runner.tail_file(am.up_log_path(instance), 40),
        "checked_at": _now_iso(),
    }


@mcp.tool()
def am_wait(instance: str = "default", timeout_seconds: int = 420, poll_seconds: int = 4) -> dict:
    """Block until an AM instance is actually healthy, then return immediately.

    Same readiness-aware wait as apim_wait, for the AM stack — returns the moment
    `overall` is "healthy", fails fast on "failed"/"down". The AM management API is slow
    to pass its healthcheck, so this is exactly what you want instead of a sleep loop.
    `timeout_seconds` is a safety ceiling, not a fixed wait.
    """
    return _wait_ready(_am_summarize, instance, timeout_seconds, poll_seconds, "am")


@mcp.tool()
def am_up(version: str = "latest", instance: str = "default", port: int = 0, features: list = None,
          pull: bool = True, recreate: bool = False, down_conflicting: bool = False) -> dict:
    """Stand up a standalone Gravitee Access Management (AM) stack (background).

    Built-in features: mailpit (local SMTP capture — registration, forgot-password and
    MFA-by-email flows; web UI on :8029) — plus the user's custom overlays (stacker_capabilities
    lists them). Use the feature rather than adding a mail server yourself. AM on Kubernetes/Helm:
    helm_up(product="am").

    Self-contained stack (nginx + mongo + gateway + management-api + console). Only
    nginx is published to the host. Poll `am_status(instance)` (the management API is
    slow to become ready, so wait for overall: healthy).

    Instances (generalized coexist): pass a unique `instance` to run MULTIPLE AM
    stacks at once. instance="default" uses project gravitee-am on AM_NGINX_PORT
    (8086); a named instance gets project gravitee-am-<name> on an auto-allocated
    free port (or the explicit `port`).

    IMPORTANT — do NOT decide coexist-vs-down for the user. Leave `instance="default"`
    unless they explicitly asked for a second one; if the port is taken, surface the
    choice (down the conflicting stack vs run a named `instance`) rather than silently
    coexisting. `stack_preflight` returns that choice as a structured payload.

    Args:
        version: Image tag to pin (GIO_AM_VERSION). "latest" resolves the newest stable.
        instance: unique name to run several stacks at once (default "default").
        port: Host port for nginx. 0 = auto (default instance → 8086; named → next free).
        features: composable overlays, e.g. ["mailpit"] (local SMTP capture so AM's
            registration/forgotten-password/MFA-by-email flows are exercisable). A feature's
            host port shifts with the nginx-port delta; drop an `am-feature-<name>.yml` in
            ~/.gravitee/stacker-features for a custom one.
        pull: Pull images before up (default).
        recreate: `up -d --force-recreate`.
        down_conflicting: Down the project holding the port first (no -v; data kept).
    """
    features = am.normalize_features(features)
    bad = am.unknown_features(features)
    if bad:
        return {"status": "blocked",
                "message": f"unknown feature(s) {bad}; built-in: {list(am.FEATURES)}. For a CUSTOM "
                           f"feature, drop am-feature-<name>.yml into {am.features_dir()}.",
                "features_dir": str(am.features_dir())}
    if am.is_up_running(instance) or am.stack_running(instance):
        return {"status": "already_running", "instance": instance,
                "project": am.project_for(instance),
                "message": f"AM instance '{instance}' is already running (project {am.project_for(instance)}). "
                           f"Starting it again would RECREATE its containers. Inspect with "
                           f"am_status(instance='{instance}'), stop with am_down(instance='{instance}'), "
                           "or run a SECOND stack as a named instance."}
    _clear_ephemeral_config(am.project_for(instance))  # fresh start: drop stale override/snapshot

    docker_err = runner.docker_running_error()
    if docker_err:
        return {"status": "blocked", "message": docker_err}

    resolved, err = am.resolve_version(version)
    if err:
        return {"status": "blocked", "message": err}

    nginx_port = am.allocate_port(instance, port)
    if nginx_port is None:
        return {"status": "blocked", "message": "no free host port for a new AM instance."}

    conflict = am.conflict_on(nginx_port, instance)
    downed = []
    if conflict:
        blocked = _unresolvable_conflicts([conflict], f"AM instance '{instance}'")
        if blocked:
            return blocked
        if not down_conflicting:
            suggest = {
                "different_port": {"tool": "am_up", "args": {"version": version, "instance": instance, "port": nginx_port + 1}},
                "down_the_other": {"tool": "am_up", "args": {"version": version, "instance": instance, "down_conflicting": True}},
            }
            if instance == "default":
                suggest["run_another_instance"] = {"tool": "am_up", "args": {"version": version, "instance": "b"}}
            return {
                "status": "port_conflict", "version": resolved, "instance": instance,
                "message": (
                    f"port {nginx_port} is held by project '{conflict['project']}' "
                    f"(container {conflict['container']}). AM instance '{instance}' was NOT started. "
                    "Pass a different port=..., run a named instance, or down_conflicting=true."
                ),
                "conflict": conflict, "suggest": suggest,
            }
        res = am.down_project(conflict["project"])
        downed.append({"project": conflict["project"], "returncode": res["returncode"]})

    # Feature host ports (e.g. mailpit) must be free too — check them like the nginx port.
    feat_conflicts = []
    for fp in am.feature_host_ports(features, nginx_port):
        h = am.project_holding_port(fp)
        if h and h["project"] != am.project_for(instance):
            feat_conflicts.append(h)
    if feat_conflicts:
        blocked = _unresolvable_conflicts(feat_conflicts, f"AM instance '{instance}'")
        if blocked:
            return blocked
        if not down_conflicting:
            return {"status": "port_conflict", "version": resolved, "instance": instance,
                    "message": (f"feature port(s) {sorted({c['port'] for c in feat_conflicts})} held by "
                                f"{sorted({c['project'] for c in feat_conflicts})}. AM was NOT started — pass "
                                "down_conflicting=true to free them, or free the port(s)."),
                    "conflicts": feat_conflicts}
        for proj in sorted({c["project"] for c in feat_conflicts}):
            res = am.down_project(proj)
            downed.append({"project": proj, "returncode": res["returncode"]})

    log_path = am.up_log_path(instance)
    log_path.write_bytes(b"")
    proc = am.launch_up_background(resolved, nginx_port, pull, recreate, log_path, instance, features)
    started = _now_iso()
    am.record_up(proc, resolved, nginx_port, instance, log_path, started, features)
    _write_compose_snapshot(am.project_for(instance), lambda: am.rendered_compose(instance))

    mailpit_url = ({"mailpit": f"http://localhost:{am.feature_host_ports(features, nginx_port)[0]}"}
                   if "mailpit" in features and am.feature_host_ports(features, nginx_port) else {})
    return {
        "status": "starting",
        "version": resolved,
        "instance": instance,
        "features": features,
        "project": am.project_for(instance),
        "port": nginx_port,
        "pid": proc.pid,
        "log_path": str(log_path),
        "compose_file": str(am.compose_file()),
        "pull": pull,
        "recreate": recreate,
        "downed_conflicts": downed,
        "urls": {**am.urls_for(nginx_port), **mailpit_url},
        "started": started,
        "next": f"Call am_wait(instance='{instance}') — it returns the moment the stack is healthy "
                "(the mgmt API is slow, so don't sleep-loop; the wait handles it).",
    }


@mcp.tool()
def am_status(instance: str = "default") -> dict:
    """Status of an AM instance: overall verdict + per-service health, version, port,
    project, and access URLs. Pass `instance` to target a named stack."""
    return _am_summarize(instance)


@mcp.tool()
def am_list() -> dict:
    """List all tracked AM instances (for generalized coexist) with their status."""
    instances = []
    for name in am.known_instances():
        s = _am_summarize(name)
        instances.append({"instance": name, "overall": s["overall"], "version": s["version"],
                          "port": s["port"], "project": s["project"], "urls": s["urls"]})
    return {"status": "ok", "count": len(instances), "instances": instances}


@mcp.tool()
def am_down(instance: str = "default", timeout_seconds: int = 180) -> dict:
    """Stop an AM instance (`docker compose down`, volumes preserved)."""
    result = am.run_down(timeout_seconds, instance, features=am.current_features(instance))
    am.forget_up(instance)
    _clear_ephemeral_config(am.project_for(instance))
    if result["timed_out"]:
        return {"status": "timeout", "instance": instance, "message": f"down exceeded {timeout_seconds}s.",
                "stdout_tail": (result["stdout"] or "")[-2000:],
                "stderr_tail": (result["stderr"] or "")[-2000:]}
    return {"status": "ok" if result["returncode"] == 0 else "error", "instance": instance,
            "returncode": result["returncode"],
            "stdout": result["stdout"], "stderr": result["stderr"]}


@mcp.tool()
def am_logs(service: str, lines: int = 100, instance: str = "default") -> dict:
    """Tail logs for one service of an AM instance."""
    feats = am.current_features(instance)
    valid = am.service_names(instance, feats)
    if service not in valid:
        return {"status": "invalid_service", "message": f"unknown service '{service}'.",
                "valid_services": valid}
    p = am.compose_logs(service, lines, instance, feats)
    return {"status": "ok" if p.returncode == 0 else "error", "service": service,
            "instance": instance, "lines": lines, "returncode": p.returncode,
            "logs": p.stdout or p.stderr}


@mcp.tool()
def am_config(instance: str = "default", action: str = "show", full: bool = False,
              compose: bool = False) -> dict:
    """View + tweak the RENDERED gravitee_* config overrides on a running AM instance.

    Same as apim_config, for the AM stack (config services: gateway + management). action="show"
    (default) (re)writes an editable ~/.gravitee/stacker-config/<project>.override.yml; "apply"
    recreates them so edits go live (volumes kept → am_wait); "reset" reverts. On show: full=True
    dumps the in-image gravitee.yml (hidden defaults); compose=True refreshes the read-only
    full-compose SNAPSHOT (also auto-written on every up, deleted on down).
    """
    return _stack_config(
        instance, action, full, tool="am_config",
        project=am.project_for(instance), services=am.CONFIG_SERVICES,
        override_path=am.config_override_path(instance),
        running=(am.is_up_running(instance) or am.stack_running(instance)),
        rendered_fn=lambda: am.rendered_overrides(instance, am.current_features(instance)),
        recreate_fn=lambda: am.recreate_config_services(instance),
        compose=compose, compose_fn=lambda: am.rendered_compose(instance))


# ── Public Gamma stack (gamma_*) — self-contained, public images, no ACR ───────
def _gamma_summarize(instance: str = "default") -> dict:
    up = gamma.up_process_status(instance)
    feats = up.get("features") or gamma.current_features(instance)
    rows = gamma.compose_ps(instance, feats)
    expected = gamma.service_names(instance, feats)
    by = {}
    for r in rows:
        svc = r.get("Service") or r.get("Name", "?")
        by[svc] = {
            "service": svc,
            "state": r.get("State", r.get("Status", "")),
            "health": r.get("Health") or None,
            "exit_code": r.get("ExitCode"),
            "label": _classify(r.get("State", r.get("Status", "")), r.get("Health", ""), r.get("ExitCode")),
        }
    labels = {s: (by[s]["label"] if s in by else "missing") for s in expected}
    all_ok = bool(labels) and all(l in _OK for l in labels.values())
    nothing = bool(labels) and all(l == "missing" for l in labels.values())
    if up.get("tracked") and up.get("running"):
        overall = "starting"
    elif up.get("tracked") and up.get("exit_code") not in (None, 0):
        overall = "failed"
    elif not expected or nothing:
        overall = "down"
    elif all_ok:
        overall = "healthy"
    else:
        overall = "partial"
    offset = up.get("offset") if up.get("offset") is not None else gamma.current_offset(instance)
    return {
        "overall": overall,
        "instance": instance,
        "version": up.get("version") or gamma.current_version(instance),
        "project": gamma.project_for(instance),
        "mode": "coexist" if offset else "canonical",
        "up_process": up,
        "services": [{"service": s, **{k: by.get(s, {}).get(k) for k in ("state", "health", "exit_code")},
                      "label": labels[s]} for s in expected],
        "features": list(feats or []),
        "problems": [{"service": s, "label": labels[s]} for s in expected
                     if labels[s] in _BAD or labels[s] == "missing"],
        "urls": gamma.urls_for(offset, feats),
        "up_log_tail": runner.tail_file(gamma.up_log_path(instance), 40),
        "checked_at": _now_iso(),
    }


@mcp.tool()
def gamma_up(version: str = "latest", instance: str = "default", features: list = None,
             pull: bool = True, recreate: bool = False, down_conflicting: bool = False,
             license: str = "") -> dict:
    """Stand up the PUBLIC, self-contained Gravitee Gamma platform (background, non-blocking).

    Built-in features: mailpit (local SMTP capture; web UI on :8027) — plus the user's custom
    overlays (stacker_capabilities lists them). Use the feature rather than adding a mail server.

    Runs the customer-facing docker-compose from the Gravitee docs — PUBLIC Docker Hub images
    (graviteeio/*, graviteeio/gamma-ui), NO ACR login, and NO license required (Agent Management
    is the only module that wants one; API/AuthZ/Platform Management run without it).

    Instances (generalized coexist): instance="default" uses canonical ports 8082-8086; a named
    instance gets its own project (gravitee-gamma-public-<name>), its own volumes, and an
    auto-allocated host-port band (+20000, +40000) — all five ports and the baked-in console
    URLs shift together. So a named Gamma runs alongside a canonical standalone APIM/AM, or a
    second Gamma VERSION side by side. Gamma bundles APIM, so two stacks on the SAME band collide;
    that's why the second one takes an offset. Because every console is on localhost, coexisting
    consoles SHARE a browser cookie jar — open the second one in Incognito (the result warns).

    Returns immediately — then call `gamma_wait(instance)`. On a port conflict it does NOT start
    (status "port_conflict"); `down_conflicting=true` frees the ports.

    Args:
        version: image tag — "latest"/"" → 4.12 (the published minor gamma-ui + apim share).
        instance: unique name to run several Gamma stacks at once (default "default").
        features: composable overlays to layer on, e.g. ["mailpit"] (local SMTP capture so
            registration/password-reset emails are exercisable). Ports shift with the instance
            offset; drop a `gamma-feature-<name>.yml` in ~/.gravitee/stacker-features for a custom one.
        pull: pull images before up (default).
        recreate: `up -d --force-recreate`.
        down_conflicting: down any project holding this instance's ports first (no -v; data kept).
        license: OPTIONAL path to a license.key (Agent Management only); empty =
            GAMMA_LICENSE/APIM_LICENSE env, else ~/.gravitee/license.key if present.
    """
    docker_err = runner.docker_running_error()
    if docker_err:
        return {"status": "blocked", "message": docker_err}
    features = gamma.normalize_features(features)
    bad = gamma.unknown_features(features)
    if bad:
        return {"status": "blocked",
                "message": f"unknown feature(s) {bad}; built-in: {list(gamma.FEATURES)}. For a CUSTOM "
                           f"feature, drop gamma-feature-<name>.yml into {gamma.features_dir()}.",
                "features_dir": str(gamma.features_dir())}
    resolved, err = gamma.resolve_version(version)
    if err:
        return {"status": "blocked", "message": err}
    if gamma.is_up_running(instance) or gamma.stack_running(instance):
        return {"status": "already_running", "instance": instance, "project": gamma.project_for(instance),
                "message": f"Gamma instance '{instance}' is already running. Inspect gamma_status("
                           f"instance='{instance}'), stop with gamma_down(instance='{instance}'), or run a "
                           "SECOND stack as a named instance (e.g. instance='b')."}
    _clear_ephemeral_config(gamma.project_for(instance))  # fresh start: drop stale override/snapshot
    offset = gamma.allocate_offset(instance, features)
    if offset is None:
        return {"status": "blocked",
                "message": f"no free host-port band for a new Gamma instance (tried offsets up to "
                           f"{gamma.MAX_OFFSET}). Down an existing instance first (gamma_list to see them)."}
    plan = gamma.plan_ports(offset, features)
    ports = plan["ports"]

    warnings = []
    if offset:
        warnings.append(
            "MULTIPLE CONSOLES SHARE BROWSER COOKIES: this is a second Gamma platform on localhost, "
            "and browser cookies are scoped by host (not port), so its consoles share one cookie jar "
            "with the other stack's — signing into one logs you out of the other. Open THIS instance's "
            "consoles in an Incognito/private window (or a separate browser profile).")

    conflicts = gamma.detect_conflicts(ports, instance)
    downed = []
    if conflicts:
        blocked = _unresolvable_conflicts(conflicts, f"Gamma instance '{instance}'")
        if blocked:
            return blocked
        if not down_conflicting:
            suggest = {"down_the_other": {"tool": "gamma_up",
                                          "args": {"version": version, "instance": instance, "down_conflicting": True}}}
            if instance == "default":
                suggest["run_another_instance"] = {"tool": "gamma_up", "args": {"version": version, "instance": "b"}}
            return {
                "status": "port_conflict", "version": resolved, "instance": instance, "offset": offset,
                "ports": ports, "conflicts": conflicts,
                "conflicting_projects": sorted({c["project"] for c in conflicts}),
                "message": (f"port(s) {sorted({c['port'] for c in conflicts})} held by "
                            f"{sorted({c['project'] for c in conflicts})}. Gamma bundles APIM, so its ports "
                            "collide with a stack on the same band. down_conflicting=true to free them"
                            + (", or run a named instance to coexist (e.g. instance='b')." if instance == "default" else ".")),
                "suggest": suggest,
            }
        for proj in sorted({c["project"] for c in conflicts}):
            downed.append(gamma.down_project(proj))

    license_path, license_src = gamma.resolve_license(license)
    log_path = gamma.up_log_path(instance)
    log_path.write_bytes(b"")
    proc = gamma.launch_up_background(resolved, offset, pull, recreate, license_path, log_path, instance, features)
    started = _now_iso()
    gamma.record_up(proc, resolved, offset, license_path, log_path, started, instance, features)
    _write_compose_snapshot(gamma.project_for(instance), lambda: gamma.rendered_compose(instance))
    return {
        "status": "starting", "version": resolved, "instance": instance, "features": features,
        "project": gamma.project_for(instance), "mode": "coexist" if offset else "canonical",
        "port_offset": offset, "pid": proc.pid, "log_path": str(log_path), "pull": pull, "recreate": recreate,
        "license": {"mounted": bool(license_path), "path": license_path, "source": license_src,
                    "note": "optional — only Agent Management needs it; the rest run without."},
        "downed_conflicts": downed, "ports": ports, "urls": gamma.urls_for(offset, features),
        "warnings": warnings, "started": started,
        "next": f"Call gamma_wait(instance='{instance}') — it returns the moment the stack is healthy "
                "(or fails fast). Do NOT write your own sleep loop.",
    }


@mcp.tool()
def gamma_status(instance: str = "default") -> dict:
    """Overall verdict + per-service health for a Gamma instance (version, project, URLs)."""
    return _gamma_summarize(instance)


@mcp.tool()
def gamma_list() -> dict:
    """List tracked Gamma instances with their status/version/ports/URLs (for coexist)."""
    out = []
    for inst in gamma.known_instances():
        s = _gamma_summarize(inst)
        out.append({"instance": inst, "overall": s["overall"], "version": s["version"],
                    "project": s["project"], "mode": s["mode"], "urls": s["urls"]})
    return {"status": "ok", "count": len(out), "instances": out}


@mcp.tool()
def gamma_license(instance: str = "default") -> dict:
    """Show the enterprise license entitlements loaded on a running Gamma instance.

    Reads tier / packs / features / expiry from the management-api's node license endpoint.
    A Gamma console module shown as 'Upgrade to access' means its required PACK isn't in the
    license's `packs` (an entitlement gap, not a mount problem). Returns `no_license` for an
    OSS/unlicensed stack, `not_running` if it isn't up.
    """
    return runner.read_stack_license(gamma.project_for(instance))


@mcp.tool()
def gamma_wait(instance: str = "default", timeout_seconds: int = 600, poll_seconds: int = 4) -> dict:
    """Block until a Gamma instance is healthy, then return immediately (fails fast on error).

    Same readiness-aware wait as apim_wait/am_wait. Defaults to a higher ceiling since a
    first-ever pull of the full platform (7 services) is slow. timeout_seconds is a safety
    ceiling, not a fixed wait.
    """
    return _wait_ready(_gamma_summarize, instance, timeout_seconds, poll_seconds, "gamma")


@mcp.tool()
def gamma_down(instance: str = "default", volumes: bool = False, timeout_seconds: int = 180) -> dict:
    """Stop a Gamma instance (`docker compose down`; volumes preserved). volumes=True → `down -v`."""
    feats = gamma.current_features(instance)
    res = gamma.run_down(timeout_seconds, instance=instance, volumes=volumes, features=feats)
    gamma.forget_up(instance)
    _clear_ephemeral_config(gamma.project_for(instance))
    status = "ok" if res.get("returncode") == 0 else ("timeout" if res.get("timed_out") else "error")
    return {"status": status, "instance": instance, "volumes_removed": volumes,
            "returncode": res.get("returncode"), "stdout": res.get("stdout", ""), "stderr": res.get("stderr", "")}


@mcp.tool()
def gamma_logs(service: str, lines: int = 100, instance: str = "default") -> dict:
    """Tail logs for one service of a Gamma instance (gateway, management_api, gamma_console, …)."""
    feats = gamma.current_features(instance)
    valid = gamma.service_names(instance, feats)
    if service not in valid:
        return {"status": "invalid_service", "message": f"unknown service '{service}'.",
                "valid_services": valid}
    p = gamma.compose_logs(service, lines, instance, feats)
    return {"status": "ok" if p.returncode == 0 else "error", "service": service, "instance": instance,
            "lines": lines, "returncode": p.returncode, "logs": p.stdout or p.stderr}


@mcp.tool()
def gamma_config(instance: str = "default", action: str = "show", full: bool = False,
                 compose: bool = False) -> dict:
    """View + tweak the RENDERED gravitee_* config overrides on a running Gamma instance.

    Same as apim_config, for the Gamma stack (config services: gateway + management_api).
    action="show" (default) (re)writes an editable ~/.gravitee/stacker-config/<project>.override.yml;
    "apply" recreates them so edits go live (volumes kept → gamma_wait); "reset" reverts. On show:
    full=True dumps the in-image gravitee.yml (hidden defaults); compose=True refreshes the read-only
    full-compose SNAPSHOT (also auto-written on every up, deleted on down).
    """
    return _stack_config(
        instance, action, full, tool="gamma_config",
        project=gamma.project_for(instance), services=gamma.CONFIG_SERVICES,
        override_path=gamma.config_override_path(instance),
        running=(gamma.is_up_running(instance) or gamma.stack_running(instance)),
        rendered_fn=lambda: gamma.rendered_overrides(instance, gamma.current_features(instance)),
        recreate_fn=lambda: gamma.recreate_config_services(instance),
        compose=compose, compose_fn=lambda: gamma.rendered_compose(instance))


@mcp.tool()
def apim_license(instance: str = "default") -> dict:
    """Show the enterprise license entitlements loaded on a RUNNING APIM instance.

    Reads tier / packs / features / expiry from the management-api's node license endpoint
    (auto-resolves the instance's variant). A disabled EE feature or a console module shown as
    'Upgrade to access' usually means the required PACK isn't in the license's `packs` — an
    entitlement gap, not a mount/load problem. Returns `no_license` for an OSS/unlicensed stack,
    `not_running` if the instance isn't up. Also covers the kafka variant.
    """
    variant = apim.current_variant(instance) or "default"
    return runner.read_stack_license(apim.project_for(variant, instance))


@mcp.tool()
def am_latest_version() -> dict:
    """Resolve the newest stable Gravitee AM release tag (from the AM repo)."""
    resolved, err = am.resolve_version("latest")
    if err:
        return {"status": "error", "message": err}
    return {"status": "ok", "latest_version": resolved,
            "repo": "https://github.com/gravitee-io/gravitee-access-management"}


# ── generic quick-setup runner (any docker/quick-setup/* config) ──────────────
def _quicksetup_summarize(name: str) -> dict:
    up = quicksetup.up_process_status(name)
    rows = quicksetup.compose_ps(name)
    expected = quicksetup.service_names(name)
    by = {}
    for r in rows:
        svc = r.get("Service") or r.get("Name", "?")
        by[svc] = {
            "service": svc,
            "state": r.get("State", r.get("Status", "")),
            "health": r.get("Health") or None,
            "exit_code": r.get("ExitCode"),
            "label": _classify(r.get("State", r.get("Status", "")), r.get("Health", ""), r.get("ExitCode")),
        }
    labels = {s: (by[s]["label"] if s in by else "missing") for s in expected}
    all_ok = bool(labels) and all(l in _OK for l in labels.values())
    nothing = bool(labels) and all(l == "missing" for l in labels.values())

    if up.get("tracked") and up.get("running"):
        overall = "starting"
    elif up.get("tracked") and up.get("exit_code") not in (None, 0):
        overall = "failed"
    elif not expected or nothing:
        overall = "down"
    elif all_ok:
        overall = "healthy"
    else:
        overall = "partial"

    return {
        "overall": overall,
        "name": name,
        "version": up.get("version") or quicksetup.current_version(name),
        "project": quicksetup.project_for(name),
        "up_process": up,
        "ports": up.get("ports"),
        "services": [{"service": s, **{k: by.get(s, {}).get(k) for k in ("state", "health", "exit_code")},
                      "label": labels[s]} for s in expected],
        "problems": [{"service": s, "label": labels[s]} for s in expected
                     if labels[s] in _BAD or labels[s] == "missing"],
        # A known gotcha here means overall= may lie (e.g. 'healthy' but non-functional,
        # or 'partial' from a false-unhealthy healthcheck). Surface it alongside.
        "gotcha": quicksetup.gotcha_for(name),
        "up_log_tail": runner.tail_file(quicksetup.up_log_path(name), 40),
        "checked_at": _now_iso(),
    }


@mcp.tool()
def quicksetup_list(version: str = "latest") -> dict:
    """List every official APIM `docker/quick-setup/*` config at the given version.

    These are the upstream ready-made compose configs (mongodb, postgresql,
    redis-rate-limit, keycloak, native-kafka, opensearch, prometheus, https-*,
    distributed-sync*, ee-with-alert-engine, …). `quicksetup_up(name)` fetches and
    runs one as-is. For the polished happy-path OSS/Kafka stacks prefer apim_up.

    Also flags which configs already have a tracked up-record locally.
    """
    resolved, err = quicksetup.resolve_version(version)
    if err:
        return {"status": "error", "message": err}
    names, err = quicksetup.list_configs(resolved)
    if err:
        return {"status": "error", "version": resolved, "message": err}
    gotchas = {n: {"severity": quicksetup.GOTCHAS[n]["severity"],
                   "summary": quicksetup.GOTCHAS[n]["summary"]}
               for n in names if n in quicksetup.GOTCHAS}
    out = {"status": "ok", "version": resolved, "count": len(names),
           "configs": names, "running_locally": quicksetup.known_configs(),
           "known_gotchas": gotchas}
    if "ee-with-alert-engine" in names:
        # The curated alert-engine feature is the working alternative; carry its gotcha too.
        out["alert_engine_feature"] = {
            "use_instead": "apim_up(features=['alert-engine'])  # works end-to-end vs the broken quick-setup",
            "gotcha": apim.feature_gotcha("alert-engine"),
        }
    return {**out,
            "note": "Run one with quicksetup_up(name). One at a time — the raw upstream "
                    "composes hardcode ports/container names, so they can't coexist; to "
                    "coexist or COMBINE capabilities (e.g. Kafka + Prometheus + Redis) use "
                    "apim_up(features=[…]) instead. `known_gotchas` flags configs that are "
                    "broken/misleading as shipped (from a functional sweep); quicksetup_up "
                    "auto-applies the safe fixes and warns on the rest."}


@mcp.tool()
def quicksetup_up(name: str, version: str = "latest", pull: bool = True,
                  recreate: bool = False, down_conflicting: bool = False,
                  fetch: bool = True) -> dict:
    """Fetch an official APIM quick-setup config and stand it up (background, non-blocking).

    Fetches `docker/quick-setup/<name>` from the APIM repo at the pinned version, copies
    it into a local workdir, drops ~/.gravitee/license.key in if the config mounts one,
    then `docker compose -p gravitee-qs-<name> up -d`. Returns immediately — poll
    `quicksetup_status(name)`.

    LOCAL EDITS: fetch=True (default) RE-CLONES the upstream config into the workdir, which
    OVERWRITES any manual edits you made there (e.g. instrumentation) — the result warns you
    when it overwrote an existing workdir. To iterate on an EDITED workdir (add logging,
    tweak a service) WITHOUT losing it, pass **fetch=False**: it reuses the on-disk workdir
    as-is (no clone, no autofix re-apply). Typical loop: fetch once (fetch=True) → edit the
    workdir's docker-compose.yml → re-run with fetch=False, recreate=True.

    IMPORTANT — this runs the UPSTREAM config verbatim, so it inherits that config's
    gotchas and any MANUAL steps (keycloak realm import, native-kafka console setup,
    mssql/postgres backends, …). The fetched README is returned here — read it and relay
    the manual steps to the user. For the curated, fully-automated OSS or native-Kafka
    stacks, prefer `apim_up` instead.

    NO coexist FOR THE RAW RUNNER: the upstream composes hardcode host ports (mostly
    8082–8085) and container names, so only ONE quick-setup runs at a time. On a port
    conflict it does NOT start (status "port_conflict"); ask the user to down the other
    stack (down_conflicting=true) — there is no port-shift option for a raw quick-setup.
    BUT if the user actually wants to COEXIST or COMBINE capabilities (e.g. Kafka +
    Prometheus + Redis together, or two stacks at once), that IS supported — via
    `apim_up(variant=…, features=[…], instance=…)`, which is port-parameterized and
    coexist-safe. Prefer that whenever the goal is mixing/coexisting rather than fidelity
    to one specific upstream config.

    Args:
        name: config name from quicksetup_list (e.g. "redis-rate-limit", "keycloak").
        version: APIM tag to pin ("latest" resolves the newest stable release).
        pull: pull images before up (default).
        recreate: `up -d --force-recreate`.
        down_conflicting: down any project holding the needed ports first (no -v; data kept).
        fetch: True (default) re-clones upstream into the workdir, OVERWRITING local edits;
            False reuses the on-disk workdir as-is (preserves your edits — see LOCAL EDITS).
    """
    if quicksetup.is_up_running(name):
        return {"status": "already_running",
                "message": f"quick-setup '{name}' is already running. Use quicksetup_status(name='{name}')."}

    docker_err = runner.docker_running_error()
    if docker_err:
        return {"status": "blocked", "message": docker_err}

    resolved, err = quicksetup.resolve_version(version)
    if err:
        return {"status": "blocked", "message": err}

    warnings = []
    had_workdir = quicksetup.workdir_present(name)
    if fetch:
        fetched, err = quicksetup.fetch(name, resolved)
        if err:
            return {"status": "blocked", "message": err}
        if had_workdir:
            warnings.append(
                f"RE-FETCHED upstream '{name}' into {fetched.workdir} — any LOCAL EDITS to that "
                "workdir were overwritten. To iterate on an edited workdir, re-run with fetch=False.")
    else:
        fetched, err = quicksetup.reuse(name, resolved)
        if err:
            return {"status": "blocked", "message": err}
        warnings.append(
            f"REUSING the on-disk workdir {fetched.workdir} as-is (fetch=False) — upstream was NOT "
            "re-fetched and autofixes were NOT re-applied, so your local edits are preserved.")
    if fetched.needs_license and not fetched.license_mounted:
        warnings.append(
            f"'{name}' mounts ./.license but no license was found (checked ~/.gravitee/license.key "
            "and APIM_LICENSE). Enterprise features in this config won't start; OSS parts still will.")
    if fetched.gotcha and fetched.gotcha["severity"] == "broken":
        applied = [a["fix"] for a in (fetched.autofixes or []) if a.get("applied")]
        prefix = (f"auto-applied {len(applied)} fix(es) {applied}; " if applied else "")
        warnings.append(
            f"KNOWN GOTCHA ({name}): {prefix}{fetched.gotcha['summary']} FIX: {fetched.gotcha['fix']}")

    try:
        ports = quicksetup.published_ports(name)
    except (RuntimeError, ValueError) as e:
        return {"status": "blocked", "message": f"could not read compose config: {e}"}

    conflicts = quicksetup.detect_conflicts(name, ports)
    downed = []
    if conflicts:
        blocked = _unresolvable_conflicts(conflicts, f"quick-setup '{name}'")
        if blocked:
            return blocked
        if not down_conflicting:
            return {
                "status": "port_conflict", "name": name, "version": resolved, "ports": ports,
                "message": (
                    f"port(s) needed by quick-setup '{name}' are held by other stack(s): "
                    f"{[(c['port'], c['project']) for c in conflicts]}. It was NOT started. "
                    "These configs can't run on shifted ports — down the conflicting stack "
                    "(down_conflicting=true STOPS the running stack there; data volumes are kept "
                    "but it's no longer running) or stop whatever holds the ports, then retry."),
                "conflicts": conflicts,
                "conflicting_projects": sorted({c["project"] for c in conflicts}),
                "suggest": {"down_conflicting": {"tool": "quicksetup_up",
                                                 "args": {"name": name, "version": version, "down_conflicting": True}}},
            }
        for proj in sorted({c["project"] for c in conflicts}):
            res = apim.down_project(proj)
            downed.append({"project": proj, "returncode": res["returncode"]})

    log_path = quicksetup.up_log_path(name)
    log_path.write_bytes(b"")
    proc = quicksetup.launch_up_background(name, resolved, pull, recreate, log_path)
    started = _now_iso()
    license_path = fetched.license_source and str(quicksetup.workdir(name) / ".license" / "license.key")
    quicksetup.record_up(proc, name, resolved, ports, license_path, log_path, started)

    return {
        "status": "starting",
        "name": name,
        "version": resolved,
        "project": quicksetup.project_for(name),
        "workdir": fetched.workdir,
        "pid": proc.pid,
        "log_path": str(log_path),
        "pull": pull,
        "recreate": recreate,
        "license": {"needed": fetched.needs_license, "mounted": fetched.license_mounted,
                    "source": fetched.license_source},
        "downed_conflicts": downed,
        "ports": ports,
        "warnings": warnings,
        "gotcha": fetched.gotcha,
        "autofixes": fetched.autofixes,
        "started": started,
        "readme": quicksetup.readme(name),
        "next": f"Poll quicksetup_status(name='{name}') until overall: healthy. "
                + ("NOTE: this config has a known gotcha (see `gotcha`) — "
                   "'healthy' may not mean functional. " if fetched.gotcha else "")
                + "Read `readme` above for any manual steps this config needs.",
    }


@mcp.tool()
def quicksetup_status(name: str) -> dict:
    """Status of a running quick-setup config: overall verdict + per-service health,
    version, project, ports, and the up-log tail."""
    return _quicksetup_summarize(name)


@mcp.tool()
def quicksetup_down(name: str, timeout_seconds: int = 180, volumes: bool = False) -> dict:
    """Stop a quick-setup config (`docker compose down`). Pass volumes=true to also drop
    its data volumes (`down -v`); default preserves them."""
    result = quicksetup.run_down(name, timeout_seconds, volumes)
    quicksetup.forget_up(name)
    if result["timed_out"]:
        return {"status": "timeout", "name": name, "message": f"down exceeded {timeout_seconds}s.",
                "stdout_tail": (result["stdout"] or "")[-2000:],
                "stderr_tail": (result["stderr"] or "")[-2000:]}
    return {"status": "ok" if result["returncode"] == 0 else "error", "name": name,
            "volumes_removed": volumes, "returncode": result["returncode"],
            "stdout": result["stdout"], "stderr": result["stderr"]}


@mcp.tool()
def quicksetup_logs(name: str, service: str, lines: int = 100) -> dict:
    """Tail logs for one service of a running quick-setup config."""
    valid = quicksetup.service_names(name)
    if service not in valid:
        return {"status": "invalid_service", "message": f"unknown service '{service}'.",
                "valid_services": valid}
    p = quicksetup.compose_logs(name, service, lines)
    return {"status": "ok" if p.returncode == 0 else "error", "service": service,
            "name": name, "lines": lines, "returncode": p.returncode,
            "logs": p.stdout or p.stderr}


@mcp.tool()
def stack_preflight(kind: str = "apim", version: str = "latest", variant: str = "default") -> dict:
    """Preview a stack bring-up WITHOUT starting it — the guided-launch helper.

    Resolves the version, computes the stack's canonical host ports, and checks whether
    anything already holds them. Returns a structured recommendation so you can ask the
    user which path they want BEFORE launching:
      * status "clear"    → ports free; use the returned `start` option.
      * status "running"  → the target 'default' stack is ALREADY UP (its own containers
        hold the ports). Do NOT start on canonical ports — it would recreate them. Offer
        `inspect` / `down_first` / `coexist`. (Detected by running containers, so a dead
        launcher process can't mask a live stack.)
      * status "conflict" → ports held by ANOTHER stack; present `down_conflicting` (free
        the ports by downing the other stack) OR `coexist` (run the new stack alongside
        as a named instance on shifted ports), and let them choose.

    RECOMMENDED FLOW when a user asks to bring up a stack:
      1. Ask which VERSION (latest, or a specific tag) and — for APIM — which VARIANT
         (default | kafka).
      2. Call stack_preflight with those.
      3. If status is "conflict", ask the user: down the conflicting stack, or run in
         coexist mode? Then call apim_up/am_up with the chosen option (down_conflicting
         or a named `instance`). If "clear", just call the `start` option.

    Args:
        kind: "apim" or "am".
        version: "latest" or a specific tag (e.g. "4.12.7").
        variant: APIM only — "default" or "kafka".
    """
    kind = kind.lower()
    if kind not in ("apim", "am"):
        return {"status": "error", "message": "kind must be 'apim' or 'am'."}

    if kind == "apim":
        if variant not in apim.VARIANTS:
            return {"status": "error", "message": f"unknown variant '{variant}'; use {list(apim.VARIANTS)}."}
        resolved, err = apim.resolve_version(version)
        if err:
            return {"status": "error", "message": err}
        try:
            ports = apim.plan_ports(0, variant)["ports"]
        except (RuntimeError, ValueError) as e:
            return {"status": "error", "message": f"could not read compose config: {e}"}
        conflicts = apim.detect_conflicts(ports, variant, "default")
        can_coexist = apim.supports_instances(variant)
        up_tool, up_base = "apim_up", {"version": version, "variant": variant}
        coexist_ports = apim.plan_ports(apim.DEFAULT_PORT_OFFSET, variant)["ports"] if can_coexist else None
        license_note = ("the kafka variant needs an EE license with the Kafka feature"
                        if variant == "kafka" else None)
    else:
        resolved, err = am.resolve_version(version)
        if err:
            return {"status": "error", "message": err}
        port = am.default_port()
        ports = [port]
        holder = am.conflict_on(port, "default")
        conflicts = [holder] if holder else []
        can_coexist, up_tool, up_base = True, "am_up", {"version": version}
        coexist_ports, license_note = None, None

    # Is the TARGET 'default' stack ALREADY RUNNING? detect_conflicts/conflict_on skip the
    # target project's own ports (to allow an idempotent re-up), so a genuinely-running
    # default stack would otherwise read as "clear" — and starting on canonical ports would
    # RECREATE its containers out from under the user. Container-based check, so a dead
    # launcher PID can't mask a live stack.
    target_running = apim.stack_running(variant, "default") if kind == "apim" else am.stack_running("default")
    if target_running:
        project = apim.project_for(variant, "default") if kind == "apim" else am.project_for("default")
        opts = {"inspect": {"tool": f"{kind}_status", "args": {}},
                "down_first": {"tool": f"{kind}_down", "args": {}}}
        if can_coexist:
            opts["coexist"] = {"tool": up_tool, "args": {**up_base, "instance": "b"},
                               "ports": coexist_ports or "next free port"}
        coexist_or_not = (" or run a SECOND stack as a named instance (coexist)" if can_coexist
                          else f" — the {variant} variant can't coexist (fixed *.kafka.local certs + "
                               "literal broker ports), so down it first if you need a different one")
        return {
            "status": "running", "kind": kind, "resolved_version": resolved,
            "variant": variant if kind == "apim" else None, "ports": ports, "project": project,
            "can_coexist": can_coexist,
            "message": (
                f"the {kind} 'default' stack is ALREADY RUNNING on the canonical ports (project "
                f"{project}). Do NOT start on canonical ports — it would RECREATE its containers. "
                f"Inspect it ({kind}_status), stop it first ({kind}_down){coexist_or_not}."),
            "options": opts,
        }

    if not conflicts:
        return {
            "status": "clear", "kind": kind, "resolved_version": resolved,
            "variant": variant if kind == "apim" else None, "ports": ports,
            "license_note": license_note,
            "message": f"ports {ports} are free — ready to start {kind} {resolved}.",
            "options": {"start": {"tool": up_tool, "args": up_base}},
        }

    options = {"down_conflicting": {"tool": up_tool, "args": {**up_base, "down_conflicting": True}}}
    if can_coexist:
        options["coexist"] = {"tool": up_tool, "args": {**up_base, "instance": "b"},
                              "ports": coexist_ports or "next free port"}
    # Keep the prose in lock-step with `options`: only offer coexist when it actually works.
    # For kafka it does NOT (fixed *.kafka.local certs + literal broker ports), so say why
    # rather than dangling a path an agent would then try and fail on.
    if can_coexist:
        choice = ("Ask the user: down the conflicting stack (down_conflicting), or run the new "
                  "one in coexist mode (a named instance on shifted ports)?")
    else:
        choice = ("The only option is to down the conflicting stack (down_conflicting): the "
                  f"{variant} variant can't coexist — its *.kafka.local certs and broker ports "
                  "(9091, 9093–9096 are literals) are fixed, so a port offset can't resolve the "
                  "cert/hostname collision.")
    return {
        "status": "conflict", "kind": kind, "resolved_version": resolved,
        "variant": variant if kind == "apim" else None, "ports": ports,
        "license_note": license_note,
        "can_coexist": can_coexist,
        "conflicts": conflicts,
        "conflicting_projects": sorted({c["project"] for c in conflicts}),
        "message": (
            f"{kind} {resolved} needs port(s) {sorted({c['port'] for c in conflicts})}, held by "
            f"{sorted({c['project'] for c in conflicts})}. {choice}"),
        "options": options,
    }


# ── Self-hosted APIM / AM on kind via Helm (helm_*) ───────────────────────────
_HELM_PRODUCTS = ("apim", "am")


def _helm_product(product: str) -> Optional[str]:
    p = (product or "apim").strip().lower()
    return p if p in _HELM_PRODUCTS else None


def _bad_product(product: str) -> dict:
    return {"status": "invalid_product", "message": f"product must be one of {list(_HELM_PRODUCTS)} (got {product!r})."}


def _helm_view(instance: str, product: str = "apim") -> dict:
    s = helm.status(instance, product)
    return {k: v for k, v in s.items() if v is not None}


@mcp.tool()
def helm_up(version: str = "latest", instance: str = "default", values_file: str = "",
            license: str = "", product: str = "apim") -> dict:
    """Stand up SELF-HOSTED APIM (or AM, product="am") on a local kind cluster with the official Helm
    chart (background).

    Use this to reproduce customers who run Gravitee on Kubernetes/Helm — and, with `values_file`,
    to test THEIR Helm values: your file is layered on top of stacker's base values (-f), so it
    wins. Each instance gets its own kind cluster (`stacker-apim[-<instance>]`, namespace `apim`,
    release `gravitee-apim`) on the same coexist port bands as apim_up (8082-8085, +20000, …).

    Provisioning runs in the BACKGROUND (create cluster -> preload cached images -> Mongo/ES ->
    helm install): this returns at once with status "starting" — then call helm_wait. Re-running on
    a STOPPED cluster resumes it (data kept). Chart version == APIM version; APIM >= 4.1. No Gravitee
    Cloud needed. The chart's Bitnami Mongo/Elasticsearch subcharts stay off (unpullable); official
    images run instead. License: optional, same lookup as apim_up (`~/.gravitee/license.key`).
    Needs docker, kind, helm and kubectl (doctor checks them).

    product="am": Access Management with the `graviteeio/am` chart — cluster `stacker-am[-<instance>]`,
    gateway/management API/console on 8092/8093/8094 (+20000, +40000 for coexist), Mongo only.
    Chart version == AM version; AM >= 4.0. Console login admin/adminadmin. Instances are per
    product: helm_up(product="am") and helm_up() can run side by side.
    """
    prod = _helm_product(product)
    if prod is None:
        return _bad_product(product)
    miss = helm.missing_tools()
    if miss:
        return {"status": "blocked", "message": f"missing tool(s): {miss} — install them (e.g. brew install {' '.join(miss)})."}
    err = runner.docker_running_error()
    if err:
        return {"status": "blocked", "message": err}
    node, rec = helm.node_state(instance, prod), helm.load(instance, prod)
    if node == "running":
        return {"status": "already_running", **_helm_view(instance, prod),
                "message": "already up — helm_status for health, helm_upgrade to change values, "
                           "helm_down to stop."}
    if node == "stopped" and rec:
        if version not in ("", "latest") and version != rec.version:
            return {"status": "blocked", "message": f"instance '{instance}' is a STOPPED {rec.version} cluster. "
                    f"Resume it with helm_up(instance='{instance}', product='{prod}') then helm_upgrade(version=…), "
                    f"or helm_down(instance='{instance}', product='{prod}', volumes=True) for a fresh {version}."}
        busy = runner.ports_in_use(list(helm.host_ports(rec.offset, prod).values()))
        if busy:
            return {"status": "blocked", "message": f"can't resume: host port(s) {busy} are now held by "
                    "something else (a compose stack?). Free them or helm_down(volumes=True)."}
        rec = helm.launch(instance, rec.version, None, rec.values_file, resume=True, offset=rec.offset,
                          profile=prod)
        return {"status": "resuming", "product": prod, "instance": instance, "version": rec.version,
                "urls": helm.urls_for(rec.offset, prod), "log_path": str(helm.log_path(instance, prod)),
                "next": f"Call helm_wait(instance='{instance}', product='{prod}')."}
    if rec:  # record but no cluster: it was deleted outside stacker
        helm.forget(instance, prod)

    resolved, verr = helm.resolve_version(version, prod)
    if verr:
        return {"status": "blocked", "message": verr}
    vf = None
    if values_file:
        p = Path(values_file).expanduser()
        if not p.is_file():
            return {"status": "blocked", "message": f"values_file not found: {p}"}
        vf = str(p.resolve())
    if instance == "default":
        # Like apim_up: don't pick coexist on the user's behalf. A named instance auto-allocates a band.
        holders = [h for p in helm.host_ports(0, prod).values() if (h := runner.port_holder(p))]
        am_arg = ', product="am"' if prod == "am" else ""
        if holders:
            return {"status": "port_conflict", "product": prod, "instance": instance,
                    "message": (f"the canonical {prod.upper()} ports are held by "
                                f"{sorted({h['project'] for h in holders})} — {prod.upper()} on kind was NOT started. "
                                "Ask the user: stop that stack (see stop_with), or run alongside as a named "
                                f"instance, e.g. helm_up(instance='b'{am_arg})."),
                    "conflicts": holders, "stop_with": sorted({h["stop_with"] for h in holders}),
                    "suggest": {"run_another_instance": {"tool": "helm_up",
                                                         "args": {"instance": "b", "product": prod, "version": version}}}}
    offset = helm.allocate_offset(instance, prod)
    if offset is None:
        band = "8092-8094" if prod == "am" else "8082-8085"
        return {"status": "blocked", "message": f"no free host-port band ({band} / +20000 / +40000) — "
                "stop a stack first (helm_list / apim_list / am_list)."}
    license_path, license_src = helm.license_path_for(license)
    project = helm.project_for(instance, prod)
    _clear_ephemeral_config(project)     # fresh cluster: no leftovers
    terraform.reset_state(project)       # fresh cluster = fresh data, so any old tf state is stale
    rec = helm.launch(instance, resolved, license_path, vf, resume=False, offset=offset, profile=prod)
    return {"status": "starting", "product": prod, "instance": instance, "version": resolved,
            "cluster": rec.cluster, "kube_context": helm.kube_context(instance, prod), "namespace": helm.namespace(prod),
            "mode": "coexist" if offset else "canonical", "port_offset": offset,
            "urls": helm.urls_for(offset, prod), "values_file": vf,
            "license": {"mounted": bool(license_path), "source": license_src},
            "log_path": str(helm.log_path(instance, prod)),
            "next": f"Call helm_wait(instance='{instance}', product='{prod}') — first run of a version takes a "
                    "few minutes (cluster create + images); cached images are preloaded."}


@mcp.tool()
def helm_wait(instance: str = "default", timeout_seconds: int = 900, poll_seconds: int = 5,
              product: str = "apim") -> dict:
    """Block until a kind/Helm APIM (or AM, product="am") instance is healthy (every deployment ready
    and its host ports answering), then return.

    Returns early on failure (the provisioning job failed — log_tail says where), or if the cluster
    is stopped/absent. `timeout_seconds` is a ceiling, not a sleep. Don't wrap this in a sleep loop.
    """
    prod = _helm_product(product)
    if prod is None:
        return _bad_product(product)
    t0 = time.time()
    while True:
        s = helm.status(instance, prod)
        if s["overall"] in ("healthy", "failed", "stopped", "down"):
            break
        if time.time() - t0 > timeout_seconds:
            break
        time.sleep(max(1, poll_seconds))
    out = {k: v for k, v in s.items() if v is not None}
    out["waited_seconds"] = int(time.time() - t0)
    out["status"] = {"healthy": "ready"}.get(s["overall"], s["overall"])
    return out


@mcp.tool()
def helm_status(instance: str = "default", product: str = "apim") -> dict:
    """Status of a kind/Helm APIM (or AM, product="am") instance: overall verdict, node state,
    per-deployment readiness, version, port offset and URLs (plus the log tail while starting/failed)."""
    prod = _helm_product(product)
    return _helm_view(instance, prod) if prod else _bad_product(product)


@mcp.tool()
def helm_list() -> dict:
    """List stacker kind instances: self-hosted APIM / AM from helm_up under `instances`, and Cloud
    hybrid gateways from hybrid_up under `cloud_hybrid_gateways` — those are LONG-LIVED and not
    part of "down all stacks". Plus any running stacker-* clusters it has no record for."""
    rows = [{"instance": i, **{k: helm.status(i, prof)[k] for k in ("profile", "overall", "version", "cluster", "urls")}}
            for prof in helm.PROFILES for i in helm.known_instances(prof)]
    tracked = {r["cluster"] for r in rows}
    untracked = sorted(helm.running_clusters() - tracked)
    stacks = [r for r in rows if r["profile"] != "hybrid"]
    hybrids = [r for r in rows if r["profile"] == "hybrid"]
    return {"status": "ok", "count": len(stacks), "instances": stacks,
            "cloud_hybrid_gateways": hybrids or None,
            "note": ("cloud_hybrid_gateways are LONG-LIVED — not part of 'down all stacks'; stop one only when the "
                     "user explicitly asks or a new hybrid gateway needs its port (hybrid_down(confirm=True)).")
            if hybrids else None,
            "untracked_running_clusters": untracked or None}


@mcp.tool()
def helm_logs(component: str, instance: str = "default", lines: int = 100, product: str = "apim") -> dict:
    """Tail logs for one component of a kind/Helm instance. APIM: gateway, api (management API),
    ui (console), portal, mongo, elasticsearch. AM (product="am"): gateway, api, ui, mongo."""
    prod = _helm_product(product)
    if prod is None:
        return _bad_product(product)
    if component not in helm.PROFILES[prod]["logs"]:
        return {"status": "invalid_component", "valid": sorted(helm.PROFILES[prod]["logs"])}
    p = helm.logs(instance, component, lines, prod)
    return {"status": "ok" if p.returncode == 0 else "error", "instance": instance,
            "component": component, "logs": p.stdout or p.stderr}


@mcp.tool()
def helm_upgrade(instance: str = "default", values_file: str = "", version: str = "",
                 product: str = "apim") -> dict:
    """Re-apply Helm values (and optionally a different chart/APIM version) to a RUNNING kind instance.

    The Helm equivalent of apim_config apply: edit your values file, call this, then helm_wait.
    `values_file` replaces the one recorded at helm_up (omit to re-apply it). Changing `version` on
    existing data can hit migrations (downgrades especially) — helm_down(volumes=True) + helm_up for
    a clean one.
    """
    prod = _helm_product(product)
    if prod is None:
        return _bad_product(product)
    rec = helm.load(instance, prod)
    if rec is None or helm.node_state(instance, prod) != "running":
        return {"status": "not_running", "message": f"{prod} kind instance '{instance}' isn't running — helm_up first."}
    vf = None
    if values_file:
        p = Path(values_file).expanduser()
        if not p.is_file():
            return {"status": "blocked", "message": f"values_file not found: {p}"}
        vf = str(p.resolve())
    preloaded = None
    if version and version != rec.version:
        resolved, verr = helm.resolve_version(version, prod)
        if verr:
            return {"status": "blocked", "message": verr}
        version = resolved
        preloaded = helm.preload_images(instance, version, prod)
    p = helm.upgrade(instance, vf, version or None, prod)
    if p.returncode == 0:
        if vf:
            rec.values_file = vf
        if version:
            rec.version = version
        helm.record(rec)
    return {"status": "upgrading" if p.returncode == 0 else "error", "instance": instance,
            "version": rec.version, "values_file": rec.values_file, "preloaded": preloaded,
            "output_tail": (p.stdout + p.stderr)[-1500:],
            "next": f"Call helm_wait(instance='{instance}', product='{prod}')."}


@mcp.tool()
def helm_down(instance: str = "default", volumes: bool = False, product: str = "apim") -> dict:
    """Stop a kind/Helm APIM (or AM, product="am") instance. Default: STOP the cluster (data kept,
    host ports freed; helm_up resumes it). volumes=True: DELETE the cluster and its data (and its
    Terraform state)."""
    prod = _helm_product(product)
    if prod is None:
        return _bad_product(product)
    node, rec = helm.node_state(instance, prod), helm.load(instance, prod)
    project = helm.project_for(instance, prod)
    if node == "absent":
        if rec:
            helm.forget(instance, prod)
        return {"status": "ok", "instance": instance, "message": "no cluster (already gone)."}
    if volumes:
        p = helm.delete(instance, prod)
        helm.forget(instance, prod)
        _clear_ephemeral_config(project)
        terraform.reset_state(project)
        action = "deleted"
    else:
        p = helm.stop(instance, prod)
        action = "stopped (data kept — helm_up resumes it)"
    return {"status": "ok" if p.returncode == 0 else "error", "instance": instance,
            "product": prod, "cluster": helm.cluster_name(instance, prod), "action": action,
            "output": (p.stdout + p.stderr)[-800:]}


# ── Next-Gen Cloud HYBRID gateway on kind (hybrid_*) ──────────────────────────
@mcp.tool()
def hybrid_up(cloud_gateway: str = "", version: str = "latest", instance: str = "default",
              gateway_port: int = 7082, license: str = "", values_file: str = "",
              gamma: bool = False, cloud_token_file: str = "") -> dict:
    """Run a NEXT-GEN CLOUD HYBRID GATEWAY on a local kind cluster, connected to YOUR Gravitee Cloud.

    Requirements (nothing is bundled with stacker — use your own Cloud account):
      - a Gravitee Next-Gen Cloud account with a hybrid gateway created in it;
      - that gateway's Cloud token and license key (shown once when you create the gateway, or
        Gateways → your gateway → Cloud Tokens → Generate).
    Where stacker finds them (first match wins):
      1. `cloud_token_file=<path>` (+ `license=<path>`, else the usual ~/.gravitee/license.key lookup);
      2. `cloud_gateway="<name>"` → ~/.gravitee/cloud/<name>.token + <name>.license.key — the
         recommended layout: one pair per Cloud gateway, files chmod 600;
      3. nothing given and exactly one ~/.gravitee/cloud/*.token → that one.
    Only the gateway runs here (control plane disabled) plus a Redis for rate limiting; APIs, plans and
    subscriptions sync from Cloud and analytics report to Cloud. The token goes from your file straight
    into a Kubernetes Secret and is never written elsewhere or printed.

    LONG-LIVED: the hybrid gateway is the user's standing connection to Cloud, not a disposable repro
    stack — it is NOT part of "down all stacks" (hybrid_down refuses without confirm=True). Default
    port 7082 sits outside every stacker band, so APIM/AM stacks never collide with it.

    `gateway_port` MUST match an HTTP domain registered on that gateway in Cloud (e.g. localhost:7082):
    the gateway rejects any other Host with "No context-path matches the request URI". Use the same
    `version` as your Cloud control plane. The gateway's internal API is on gateway_port + 10000.

    `gamma=True` when the Cloud control plane is Gravitee GAMMA (Cloud dashboard shows Gamma): sets
    `gamma.enabled` on the gateway, required for AuthZ policy / PDP sync. APIM 4.12+.
    Use for Cloud-connection issues (token, sync, Cloud reporting); for pure config repros apim_up /
    helm_up are faster. Background: returns "starting" → hybrid_wait.
    """
    miss = helm.missing_tools()
    if miss:
        return {"status": "blocked", "message": f"missing tool(s): {miss} — install them (e.g. brew install {' '.join(miss)})."}
    err = runner.docker_running_error()
    if err:
        return {"status": "blocked", "message": err}
    node, rec = helm.node_state(instance, "hybrid"), helm.load(instance, "hybrid")
    if node == "running":
        return {"status": "already_running", **_hybrid_view(instance)}
    if node == "stopped" and rec:
        busy = runner.ports_in_use(list(helm.ports_of(rec).values()))
        if busy:
            return {"status": "blocked", "message": f"can't resume: host port(s) {busy} are in use. Free them "
                    "or hybrid_down(volumes=True)."}
        rec = helm.launch(instance, rec.version, None, rec.values_file, resume=True, profile="hybrid",
                          gateway_port=rec.gateway_port)
        return {"status": "resuming", "instance": instance, "version": rec.version, "urls": helm.urls_of(rec),
                "next": f"Call hybrid_wait(instance='{instance}')."}
    if rec:
        helm.forget(instance, "hybrid")

    tok, saved_license, cerr = _cloud_credentials(cloud_gateway, cloud_token_file)
    if cerr:
        return {"status": "blocked", "message": cerr}
    license_path, license_src = helm.license_path_for(license or saved_license or "")
    if not license_path:
        return {"status": "blocked", "message": "a license is required for a Cloud hybrid gateway — copy it from "
                "your hybrid gateway's page in Gravitee Cloud to ~/.gravitee/license.key, or pass license=<path>."}
    resolved, verr = helm.resolve_version(version)
    if verr:
        return {"status": "blocked", "message": verr}
    if gamma and helm._mm(resolved) < helm.GAMMA_MIN_VERSION:
        return {"status": "blocked", "message": f"gamma=True needs APIM/chart 4.12+ (got {resolved}); Gamma "
                "control planes run 4.12 or later — match your control-plane version."}
    vf = None
    if values_file:
        p = Path(values_file).expanduser()
        if not p.is_file():
            return {"status": "blocked", "message": f"values_file not found: {p}"}
        vf = str(p.resolve())
    holders = [h for p in (gateway_port, gateway_port + helm.INTERNAL_PORT_SHIFT) if (h := runner.port_holder(p))]
    if holders:
        return {"status": "blocked", "message": f"host port(s) {[h['port'] for h in holders]} are held by "
                f"{sorted({h['project'] for h in holders})}. Free them (see stop_with), or pick another "
                "gateway_port that is registered as an HTTP domain on the Cloud gateway.",
                "conflicts": holders, "stop_with": sorted({h["stop_with"] for h in holders})}
    rec = helm.launch(instance, resolved, license_path, vf, resume=False, profile="hybrid",
                      gateway_port=gateway_port, token_file=str(tok.resolve()), gamma=gamma)
    return {"status": "starting", "instance": instance, "version": resolved, "cluster": rec.cluster,
            "kube_context": helm.kube_context(instance, "hybrid"), "urls": helm.urls_of(rec),
            "license": {"mounted": True, "source": license_src}, "values_file": vf,
            "control_plane": "gamma" if gamma else "apim",
            "log_path": str(helm.log_path(instance, "hybrid")),
            "reminders": [f"localhost:{gateway_port} must be an HTTP domain registered on this gateway in "
                          "Gravitee Cloud, or every call 404s with 'No context-path matches'.",
                          "Match the version to your Cloud control plane (shown in the Cloud console)."],
            "next": f"Call hybrid_wait(instance='{instance}')."}


CLOUD_CRED_DIR = Path.home() / ".gravitee" / "cloud"


def _cloud_credentials(name: str, token_file: str) -> "tuple[Path | None, str | None, str | None]":
    """(token path, saved license path or None, error). Never reads or returns the token itself."""
    if token_file:
        tok = Path(token_file).expanduser()
    elif name:
        tok = CLOUD_CRED_DIR / f"{name}.token"
    else:
        found = sorted(CLOUD_CRED_DIR.glob("*.token")) if CLOUD_CRED_DIR.is_dir() else []
        if len(found) != 1:
            names = [f.stem for f in found]
            hint = (f"(saved: {names})" if names else
                    "— save its token as ~/.gravitee/cloud/<name>.token and license as <name>.license.key "
                    "(chmod 600), or pass cloud_token_file=<path>. Create the gateway in Gravitee Cloud: "
                    "Dashboard → Deploy Gateway → Hybrid Gateway → add the HTTP domain localhost:<port> "
                    "(no protocol) → Generate Installation Details.")
            return None, None, f"which Cloud gateway? pass cloud_gateway=<name> {hint}"
        tok = found[0]
    if not tok.is_file() or tok.stat().st_size == 0:
        return None, None, f"Cloud token file not found or empty: {tok}"
    lic = tok.with_name(tok.stem + ".license.key")
    return tok, (str(lic) if lic.is_file() else None), None


def _hybrid_view(instance: str) -> dict:
    return {k: v for k, v in helm.status(instance, "hybrid").items() if v is not None}


@mcp.tool()
def hybrid_wait(instance: str = "default", timeout_seconds: int = 900, poll_seconds: int = 5) -> dict:
    """Block until the Cloud hybrid gateway is up, then report whether it is syncing from Cloud
    (`cloud`: connected / NOT syncing, from the gateway's /_node/health). Fails fast on errors."""
    t0 = time.time()
    while True:
        s = helm.status(instance, "hybrid")
        if s["overall"] in ("healthy", "failed", "stopped", "down") or time.time() - t0 > timeout_seconds:
            break
        time.sleep(max(1, poll_seconds))
    out = {k: v for k, v in s.items() if v is not None}
    out["waited_seconds"] = int(time.time() - t0)
    out["status"] = {"healthy": "ready"}.get(s["overall"], s["overall"])
    return out


@mcp.tool()
def hybrid_status(instance: str = "default") -> dict:
    """Status of a Cloud hybrid gateway on kind: readiness, version, URLs and its Cloud connection."""
    return _hybrid_view(instance)


@mcp.tool()
def hybrid_logs(component: str = "gateway", instance: str = "default", lines: int = 100) -> dict:
    """Tail the Cloud hybrid gateway's logs (`gateway` or `redis`)."""
    if component not in helm.PROFILES["hybrid"]["logs"]:
        return {"status": "invalid_component", "valid": sorted(helm.PROFILES["hybrid"]["logs"])}
    p = helm.logs(instance, component, lines, "hybrid")
    return {"status": "ok" if p.returncode == 0 else "error", "instance": instance,
            "component": component, "logs": p.stdout or p.stderr}


@mcp.tool()
def hybrid_down(instance: str = "default", volumes: bool = False, confirm: bool = False) -> dict:
    """Stop the Cloud hybrid gateway's kind cluster (resumable), or volumes=True to delete it. The
    gateway entry in Gravitee Cloud is untouched (it just shows disconnected).

    The hybrid gateway is LONG-LIVED and is NOT part of "down all stacks" / "clean up my stacks".
    Only stop it when the user explicitly asks for the hybrid gateway to go down, or when a NEW
    hybrid gateway needs its port — then pass confirm=True. Without confirm=True this refuses.
    """
    if not confirm:
        return {"status": "needs_confirmation", "instance": instance,
                "message": "The Cloud hybrid gateway is long-lived and is not part of 'down all stacks'. Leave it "
                           "running unless the user explicitly asked to stop the hybrid gateway, or a new hybrid "
                           "gateway needs its port — then call hybrid_down(confirm=True)."}
    node, rec = helm.node_state(instance, "hybrid"), helm.load(instance, "hybrid")
    if node == "absent":
        if rec:
            helm.forget(instance, "hybrid")
        return {"status": "ok", "instance": instance, "message": "no cluster (already gone)."}
    if volumes:
        p = helm.delete(instance, "hybrid")
        helm.forget(instance, "hybrid")
        action = "deleted"
    else:
        p = helm.stop(instance, "hybrid")
        action = "stopped — hybrid_up resumes it"
    return {"status": "ok" if p.returncode == 0 else "error", "instance": instance,
            "cluster": helm.cluster_name(instance, "hybrid"), "action": action,
            "output": (p.stdout + p.stderr)[-800:]}


@mcp.tool()
def config_status(prune: bool = False) -> dict:
    """Inventory the per-project config files and say which stacks are actually deployed.

    The config dir (~/.gravitee/stacker-config) holds one subfolder per project. What each file
    is, and when it is STALE (left behind by a down that bypassed the tool — a raw `docker compose
    down`, a crash, a Docker restart, or a stop under an older build):
      - `override.yml` — editable config diff for the RUNNING stack; deleted on down.
        Stale if present while the project is down (it would re-apply on the next up).
      - `compose-snapshot.yml` — read-only full compose; written on up, deleted on down.
        Stale if present while the project is down.
      - `tf/` — Terraform state; data-bound (valid only while the stack and its data live).
        Stale if present while the project is down.
      - `<service>.gravitee.yml` — on-demand full-defaults reference dumps; never stale, never pruned.

    Reports each project as `up`/`down` (ground truth = running docker containers, not stacker's
    records) and flags stale items. Pass prune=True to DELETE the stale overrides, snapshots and
    tf state (and any folder left empty); reference dumps are never touched. First migrates any
    legacy flat `<project>.<kind>` files into their per-project subfolders.
    """
    moved = runner.migrate_config_layout()
    base = runner.config_dir()
    running = runner.running_compose_projects() | helm.running_clusters()

    projects, pruned = [], []
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        project = d.name
        up = project in running
        override = (d / "override.yml").is_file()
        snap = (d / "compose-snapshot.yml").is_file()
        tf_state = (d / "tf" / "terraform.tfstate").is_file()
        dumps = sorted(f.name for f in d.iterdir() if f.name.endswith(".gravitee.yml"))
        stale_override = override and not up
        stale_snap = snap and not up
        stale_tf = (d / "tf").is_dir() and not up   # any tf/ leftovers on a down project
        if prune:
            if stale_override:
                (d / "override.yml").unlink(missing_ok=True)
                pruned.append(f"{project}/override.yml")
                override = stale_override = False
            if stale_snap:
                (d / "compose-snapshot.yml").unlink(missing_ok=True)
                pruned.append(f"{project}/compose-snapshot.yml")
                snap = stale_snap = False
            if stale_tf:
                terraform.reset_state(project)
                pruned.append(f"{project}/tf/")
                tf_state = stale_tf = False
            for junk in (".DS_Store",):
                (d / junk).unlink(missing_ok=True)
            if not any(d.iterdir()):
                d.rmdir()
                continue
        projects.append({
            "project": project,
            "state": "up" if up else "down",
            "override": override,
            "stale_override": stale_override,
            "snapshot": snap,
            "stale_snapshot": stale_snap,
            "tf_state": tf_state,
            "stale_tf_state": stale_tf,
            "gravitee_yaml_dumps": dumps,
        })

    # anything still flat in the root is a straggler migration couldn't place (dest already existed)
    legacy_flat = sorted(f.name for f in base.iterdir()
                         if f.is_file() and f.name.endswith(".yml"))
    counts = {k: sum(1 for p in projects if p[k])
              for k in ("stale_override", "stale_snapshot", "stale_tf_state")}
    total_stale = sum(counts.values())
    return {
        "status": "ok",
        "config_dir": str(base),
        "projects": projects,
        "summary": {"total": len(projects),
                    "up": sum(1 for p in projects if p["state"] == "up"),
                    "down": sum(1 for p in projects if p["state"] == "down"),
                    "stale_overrides": counts["stale_override"],
                    "stale_snapshots": counts["stale_snapshot"],
                    "stale_tf_states": counts["stale_tf_state"]},
        "pruned": pruned or None,
        "migrated": moved or None,
        "legacy_flat_files": legacy_flat or None,
        "note": ("`override.yml`, `compose-snapshot.yml` and `tf/` belong to a RUNNING stack; on a down "
                 "project they are stale. `.gravitee.yml` dumps are reference files and always kept. "
                 + (f"{total_stale} stale item(s) — call config_status(prune=True) to remove."
                    if total_stale else
                    f"Pruned {len(pruned)}." if pruned else "Nothing stale.")),
    }

@mcp.tool()
def stacker_capabilities(product: str = "") -> dict:
    """START HERE when unsure what stacker can do. Returns every deployment type (compose APIM / AM /
    Gamma, official quick-setups, APIM and AM on kind via Helm, classic hybrid via the bridge
    feature, Next-Gen Cloud hybrid), every BUILT-IN feature per product with its ports and license
    needs, the user's CUSTOM feature overlays (~/.gravitee/stacker-features), and the workflow
    tools (plugins, config, Terraform, licenses, coexist).

    Check this before adding a service or overlay yourself — e.g. mail capture is the built-in
    `mailpit` feature on APIM, AM and Gamma; Prometheus, Redis rate limiting, Alert Engine and the
    classic-hybrid bridge are built in too. `product` filters to apim | am | gamma.
    """
    return {"status": "ok", **catalog.catalog(product)}


@mcp.tool()
def doctor() -> dict:
    """Check environment readiness and report what's missing.

    Call this first when setting up. The Docker Compose stacks (APIM, AM, the public Gamma
    platform, quick-setups) need only Docker (public images). Optional extras: kind + helm +
    kubectl for helm_* / hybrid_* (Kubernetes), terraform or OpenTofu for apim_tf_*, and for
    hybrid_* the user's own Gravitee Cloud gateway token + license. A Gravitee license is optional
    elsewhere and only unlocks enterprise features. stacker_capabilities lists everything stacker
    can deploy.
    """
    docker_err = runner.docker_running_error()
    docker_ok = docker_err is None

    lic_path, lic_src = apim.resolve_license("")
    next_steps = []
    if not docker_ok:
        next_steps.append(f"Start Docker: {docker_err}")
    if not lic_path:
        next_steps.append(f"(optional) drop a Gravitee license at {apim.DEFAULT_LICENSE_PATH} "
                          "for enterprise features — OSS works without it.")

    tf_ok, tf_detail = terraform.toolchain_ok()
    k8s_missing = helm.missing_tools()

    return {
        "docker": {"ok": docker_ok, "detail": docker_err or "running"},
        "license": {"found": bool(lic_path),
                    "path": lic_path or str(apim.DEFAULT_LICENSE_PATH), "source": lic_src},
        "terraform": {"ok": tf_ok, "detail": tf_detail,
                      "needed_for": "apim_tf_* (declarative config via the Automation API); "
                                    "optional — only for TF-driven seeding, APIM >= 4.9."},
        "kubernetes": {"ok": not k8s_missing, "missing": k8s_missing or None,
                       "needed_for": "helm_* (self-hosted APIM or AM on kind) and hybrid_* (Cloud hybrid gateway on kind); optional."},
        "apim_stack": {"ready": docker_ok, "needs": "Docker only (public images).",
                       "latest_version": apim.resolve_version("latest")[0],
                       "next_steps": next_steps or ["ready — call apim_up()"]},
        "gamma_stack": {"ready": docker_ok,
                        "needs": "Docker only — public images, no ACR, no license required.",
                        "next_steps": next_steps or ["ready — call gamma_up()"]},
        "am_stack": {"ready": docker_ok, "needs": "Docker only.",
                     "next_steps": next_steps or ["ready — call am_up()"]},
    }


def main() -> None:
    """Console-script entry point: run the server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
