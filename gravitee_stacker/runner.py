"""Shared docker / subprocess helpers used by the stack modules (apim, am, gamma,
quicksetup, plugins).

Small, dependency-light utilities: the child-process environment, docker readiness
checks, port probing, compose-project introspection, log tailing, and reading a running
stack's license entitlements. Each stack module owns its own compose plumbing; this module
holds only what they share.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional


def state_dir() -> Path:
    """Where tracked up-process metadata + captured logs live (.run/).

    Defaults to ``<project root>/.run`` (gitignored); override with GAMMA_MCP_STATE_DIR.
    Each stack module namespaces a subdir under here (apim/, am/, gamma/).
    """
    override = os.environ.get("GAMMA_MCP_STATE_DIR")
    if override:
        d = Path(override).expanduser()
    else:
        d = Path(__file__).resolve().parent.parent / ".run"
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_dir() -> Path:
    """Where per-project config lives (editable rendered gravitee_* values + snapshots).
    Shared across stacks; override with STACKER_CONFIG_DIR (default ~/.gravitee/stacker-config)."""
    d = Path(os.environ.get("STACKER_CONFIG_DIR")
             or Path.home() / ".gravitee" / "stacker-config").expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


# Each stack's config files live in a per-PROJECT subfolder of config_dir():
#   <config_dir>/<project>/override.yml          (editable config diff; persists)
#   <config_dir>/<project>/compose-snapshot.yml  (read-only snapshot; up→write, down→delete)
#   <config_dir>/<project>/<service>.gravitee.yml (on-demand full-defaults dump; persists)
# so one stack's files group together instead of scattering across a flat directory.
def project_config_dir(project: str) -> Path:
    return config_dir() / project


def override_path(project: str) -> Path:
    return project_config_dir(project) / "override.yml"


def compose_snapshot_path(project: str) -> Path:
    return project_config_dir(project) / "compose-snapshot.yml"


def gravitee_yaml_path(project: str, service: str) -> Path:
    return project_config_dir(project) / f"{service}.gravitee.yml"


def migrate_config_layout() -> list[str]:
    """Move any legacy FLAT `<project>.<kind>` files into per-project subfolders. Idempotent;
    safe to call repeatedly. Never clobbers a file already present in the subfolder. Returns the
    moves made (for logging). Project/service names contain no dots, so parsing is unambiguous."""
    base = config_dir()
    moved: list[str] = []
    for p in sorted(base.iterdir()):
        if p.is_dir() or not p.name.endswith(".yml"):
            continue
        name, proj, leaf = p.name, None, None
        if name.endswith(".override.yml"):
            proj, leaf = name[: -len(".override.yml")], "override.yml"
        elif name.endswith(".compose-snapshot.yml"):
            proj, leaf = name[: -len(".compose-snapshot.yml")], "compose-snapshot.yml"
        elif name.endswith(".gravitee.yml"):
            stem = name[: -len(".gravitee.yml")]
            if "." in stem:
                proj, svc = stem.rsplit(".", 1)
                leaf = f"{svc}.gravitee.yml"
        if not proj or not leaf:
            continue
        dest = base / proj / leaf
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            continue  # a subfolder copy already won; leave the legacy file for manual cleanup
        p.rename(dest)
        moved.append(f"{name} -> {proj}/{leaf}")
    return moved


def running_compose_projects() -> set[str]:
    """The set of docker-compose project names that currently have running containers —
    the ground truth for 'which stacks are actually up', independent of stacker's records."""
    p = subprocess.run(
        ["docker", "ps", "--format", '{{.Label "com.docker.compose.project"}}'],
        capture_output=True, text=True, timeout=15)
    return {ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()}


# GUI-launched MCP servers (e.g. the Claude desktop app) inherit launchd's minimal PATH
# (/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin), which hides Homebrew on Apple silicon — so
# kind/helm/terraform looked "missing" there while working from a terminal-launched client.
# Append the usual package-manager dirs that exist and aren't already on PATH (user order wins).
_EXTRA_TOOL_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/local/sbin",
                    "/opt/local/bin", "/home/linuxbrew/.linuxbrew/bin", "~/.local/bin", "~/bin")


def ensure_tool_path() -> list[str]:
    """Append missing standard tool dirs to os.environ['PATH']; returns what was added."""
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    added = []
    for d in _EXTRA_TOOL_DIRS:
        d = os.path.expanduser(d)
        if d not in parts and os.path.isdir(d):
            parts.append(d)
            added.append(d)
    if added:
        os.environ["PATH"] = os.pathsep.join(parts)
    return added


ensure_tool_path()


def _child_env() -> dict[str, str]:
    """Environment for child processes.

    Force UTF-8 so unicode output is captured cleanly regardless of the MCP client's
    locale, and keep everything else from the parent (so the user's docker config,
    REGISTRY overrides, etc. flow through exactly as they would in their own shell).
    """
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    env.setdefault("LANG", "en_US.UTF-8")
    return env


# ── Environment sanity ────────────────────────────────────────────────────────
def docker_running_error() -> Optional[str]:
    """None if docker is on PATH and `docker info` succeeds, else a clear message."""
    if shutil.which("docker") is None:
        return "`docker` not on PATH."
    info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=20)
    if info.returncode != 0:
        last = info.stderr.strip().splitlines()[-1] if info.stderr.strip() else ""
        return f"Docker does not appear to be running (`docker info` failed). {last}".strip()
    return None


def docker_total_memory_gib() -> Optional[float]:
    """Docker VM total memory in GiB (for the Kafka stack's >=16 GiB advisory), or None."""
    r = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return None
    try:
        return int(r.stdout.strip()) / (1024 ** 3)
    except ValueError:
        return None


def _kind_stop_hint(cluster: str) -> str:
    """How to free a port held by a kind cluster, by stacker naming convention."""
    for prefix, product in (("stacker-apim", "apim"), ("stacker-am", "am")):
        if cluster == prefix or cluster.startswith(prefix + "-"):
            inst = cluster[len(prefix) + 1:] or "default"
            prod = "" if product == "apim" else ', product="am"'
            return f"stacker kind {product.upper()} cluster — stop it with helm_down(instance='{inst}'{prod})"
    if cluster == "stacker-hybrid" or cluster.startswith("stacker-hybrid-"):
        return ("the user's LONG-LIVED Cloud hybrid gateway — do not stop it to make room; use another "
                "instance/port band instead")
    return f"a kind cluster stacker doesn't manage — the user can stop it with: docker stop {cluster}-control-plane"


def port_holder(port: int) -> Optional[dict]:
    """Who holds a host port: a compose project, a kind cluster, another container, or a non-Docker
    process. `project` is the compose project name for compose holders (what down_conflicting can
    stop) and a descriptive label otherwise; `stop_with` says how to free the port."""
    ids = subprocess.run(["docker", "ps", "-q", "--filter", f"publish={port}"],
                         capture_output=True, text=True, timeout=15)
    for cid in ids.stdout.split():
        insp = subprocess.run(
            ["docker", "inspect", "--format",
             '{{.Name}}\t{{index .Config.Labels "com.docker.compose.project"}}\t'
             '{{index .Config.Labels "io.x-k8s.kind.cluster"}}', cid],
            capture_output=True, text=True, timeout=15)
        parts = (insp.stdout.rstrip("\n").split("\t") + ["", "", ""])[:3]
        name, project, cluster = parts[0].lstrip("/") or cid, parts[1], parts[2]
        if project:
            return {"port": port, "container": name, "project": project, "holder": "compose",
                    "stop_with": f"compose project '{project}' — its *_down tool, or down_conflicting=true"}
        if cluster:
            return {"port": port, "container": name, "project": f"(kind cluster {cluster})", "holder": "kind",
                    "cluster": cluster, "stop_with": _kind_stop_hint(cluster)}
        return {"port": port, "container": name, "project": f"(container {name})", "holder": "container",
                "stop_with": f"a standalone container — the user can stop it with: docker stop {name}"}
    r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=10)
    rows = [ln.split() for ln in r.stdout.splitlines()[1:] if ln.strip()]
    if rows:
        cmd, pid = rows[0][0], rows[0][1]
        return {"port": port, "container": None, "project": f"(process {cmd} pid {pid})", "holder": "process",
                "stop_with": f"a non-Docker process ({cmd}, pid {pid}) — the user must stop it"}
    return None


def non_compose_holders(conflicts: list[dict]) -> list[dict]:
    """Conflicts down_conflicting can't resolve (anything that isn't a compose project)."""
    return [c for c in conflicts if c.get("holder", "compose") != "compose"]


def ports_in_use(ports: list[int]) -> list[int]:
    """Which of these host ports currently have a LISTEN socket."""
    busy = []
    for p in ports:
        r = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{p}", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            busy.append(p)
    return busy


def tail_file(path: Path, lines: int) -> str:
    if not path.is_file():
        return ""
    try:
        content = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def project_running_containers(project: str) -> list[str]:
    """Names of RUNNING containers in a compose project, by docker label — the
    authoritative 'is this stack up?' signal.

    Independent of the tracked launcher process (which exits the moment `up -d`
    returns, so PID-liveness reports a genuinely-running stack as down) AND of the
    compose -f files. Used so preflight/up never treat an already-running stack as
    absent and recreate its containers out from under the user.
    """
    r = subprocess.run(
        ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", "status=running", "--format", "{{.Names}}"],
        capture_output=True, text=True, timeout=15,
    )
    return [n for n in r.stdout.split() if n] if r.returncode == 0 else []


def find_mgmt_api_container(project: str) -> Optional[str]:
    """Name of the RUNNING management-api container in a compose project (works across the
    apim/kafka/gamma naming: `...-management-api-1` and gamma's `...-management_api-1`).
    Excludes the management-UI container."""
    for n in project_running_containers(project):
        low = n.lower()
        if "management-api" in low or "management_api" in low:
            return n
    return None


def read_stack_license(project: str) -> dict:
    """Read the enterprise license entitlements from a running stack's management-api, via its
    node license endpoint (basic admin:adminadmin on the in-container node port 18083). Returns
    tier/packs/features/expiry, or a no_license/not_running status. Generic across APIM-family
    stacks (apim, gamma, quicksetups) — pass the compose project name."""
    import json as _json

    cid = find_mgmt_api_container(project)
    if not cid:
        return {"status": "not_running", "project": project,
                "message": f"no running management-api container for project '{project}' — is the stack up?"}
    # Try the node license endpoint (both known paths); succeed on the first body carrying a licenseId.
    script = ('for u in http://localhost:18083/_node/license http://localhost:18083/license; do '
              'body=$(curl -s -u admin:adminadmin "$u" 2>/dev/null); '
              'case "$body" in *licenseId*) printf "%s" "$body"; exit 0;; esac; done; exit 3')
    try:
        p = subprocess.run(["docker", "exec", cid, "sh", "-c", script],
                           capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        return {"status": "error", "project": project, "container": cid,
                "message": "timed out querying the node license endpoint."}
    if p.returncode != 0 or "licenseId" not in (p.stdout or ""):
        return {"status": "no_license", "project": project, "container": cid,
                "message": "management-api is running but no enterprise license is loaded (OSS mode), "
                           "or the node license endpoint is unreachable."}
    try:
        lic = _json.loads(p.stdout.strip())
    except _json.JSONDecodeError:
        return {"status": "error", "project": project, "container": cid, "raw": p.stdout[:400]}
    packs = [x.strip() for x in (lic.get("packs") or "").split(",") if x.strip()]
    features = [x.strip() for x in (lic.get("features") or "").split(",") if x.strip()]
    return {
        "status": "ok", "project": project, "container": cid,
        "tier": lic.get("tier"), "packs": packs, "features": features,
        "entitlements": sorted(set(packs + features)),
        "expiryDate": lic.get("expiryDate"), "licenseId": lic.get("licenseId"),
        "company": lic.get("company"), "email": lic.get("email"),
        "note": "packs + features are this license's enterprise entitlements. A console module shown "
                "as 'Upgrade to access' means its required pack is NOT in this list — an entitlement "
                "gap, not a mount/load problem.",
    }


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by someone else
    return True
