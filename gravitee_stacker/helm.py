"""Self-hosted APIM on a local kind cluster via the official Helm chart (`graviteeio/apim`).

One kind cluster per instance (`stacker-apim`, `stacker-apim-<instance>`), namespace `apim`,
release `gravitee-apim`. Why per instance: kind binds host ports when a cluster is CREATED, so a
shared cluster would hold 8082-8085 forever and block the compose stacks. Per-instance clusters
use the same coexist offsets as compose (0, +20000, +40000) and free their ports when stopped.

Lifecycle mirrors compose: `helm_up` provisions in the background (create cluster -> preload
images -> Mongo/ES -> helm install) and `helm_wait` blocks until every deployment is ready;
`helm_down` STOPS the cluster's node container (data kept, ports freed) and `volumes=True`
deletes the cluster. A stopped cluster resumes on the next `helm_up`.

Chart notes (proven live on 4.14.16, rendered back to 4.1): chart version == APIM version;
the chart's Bitnami MongoDB/Elasticsearch subcharts stay OFF (Bitnami images are no longer
pullable) — official mongo/elasticsearch images run as plain manifests instead; services are
NodePorts (30082-30085) mapped to host ports by kind; autoscaling is off (kind has no
metrics-server). `kind load docker-image` fails on Docker Desktop's containerd image store, so
locally cached images are preloaded with a single-platform `docker save | ctr import`.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import apim, runner

CHART = "graviteeio/apim"
REPO_NAME = "graviteeio"
REPO_URL = "https://helm.gravitee.io"
NAMESPACE = "apim"
RELEASE = "gravitee-apim"
MIN_VERSION = (4, 1)   # 4.0 charts can't pin NodePorts
MONGO_IMAGE = "mongo:6.0"
ES_IMAGE = "docker.elastic.co/elasticsearch/elasticsearch:8.8.1"
OFFSET_STEP = 20000
MAX_OFFSET = 40000

# chart component -> (in-cluster NodePort, canonical host port, url role, image repository)
COMPONENTS = {
    "gateway": (30082, 8082, "gateway", "graviteeio/apim-gateway"),
    "api":     (30083, 8083, "management API", "graviteeio/apim-management-api"),
    "ui":      (30084, 8084, "console", "graviteeio/apim-management-ui"),
    "portal":  (30085, 8085, "portal", "graviteeio/apim-portal-ui"),
}
DEPLOYMENTS = [f"{RELEASE}-{c}" for c in COMPONENTS] + ["mongo", "elasticsearch"]
LOG_TARGETS = {**{c: f"{RELEASE}-{c}" for c in COMPONENTS}, "mongo": "mongo", "elasticsearch": "elasticsearch"}
_OK, _FAIL = "PROVISION_OK", "PROVISION_FAILED"


# ── names + state ────────────────────────────────────────────────────────────
def cluster_name(instance: str = "default") -> str:
    return "stacker-apim" if instance == "default" else f"stacker-apim-{instance}"


def project_for(instance: str = "default") -> str:
    """Key for this instance's config folder (stacker-config/<project>/), e.g. its tf state."""
    return cluster_name(instance)


def kube_context(instance: str = "default") -> str:
    return f"kind-{cluster_name(instance)}"


def node_container(instance: str = "default") -> str:
    return f"{cluster_name(instance)}-control-plane"


def state_dir() -> Path:
    d = runner.state_dir() / "helm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def work_dir(instance: str) -> Path:
    d = state_dir() / instance
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_path(instance: str) -> Path:
    return work_dir(instance) / "provision.log"


@dataclass
class HelmUp:
    instance: str
    version: str
    offset: int
    cluster: str
    pid: int = 0
    started: str = ""
    values_file: Optional[str] = None   # user's values layered on top of the base
    license: bool = False


def _meta(instance: str) -> Path:
    return state_dir() / f"{instance}.json"


def record(rec: HelmUp) -> None:
    _meta(rec.instance).write_text(json.dumps(asdict(rec), indent=2))


def load(instance: str) -> Optional[HelmUp]:
    p = _meta(instance)
    if not p.is_file():
        return None
    try:
        return HelmUp(**json.loads(p.read_text()))
    except (json.JSONDecodeError, TypeError, OSError):
        return None


def forget(instance: str) -> None:
    _meta(instance).unlink(missing_ok=True)
    shutil.rmtree(state_dir() / instance, ignore_errors=True)


def known_instances() -> list[str]:
    return sorted(p.stem for p in state_dir().glob("*.json"))


# ── toolchain / docker ───────────────────────────────────────────────────────
def missing_tools() -> list[str]:
    return [t for t in ("docker", "kind", "helm", "kubectl") if not shutil.which(t)]


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=runner._child_env())


def node_state(instance: str = "default") -> str:
    """'running' | 'stopped' | 'absent' — from the kind node container."""
    p = _run(["docker", "inspect", "-f", "{{.State.Status}}", node_container(instance)], 15)
    if p.returncode != 0:
        return "absent"
    return "running" if p.stdout.strip() == "running" else "stopped"


def running_clusters() -> set[str]:
    """Names of stacker kind clusters whose node is running (config_status treats them as up)."""
    p = _run(["docker", "ps", "--filter", "label=io.x-k8s.kind.cluster",
              "--format", '{{.Label "io.x-k8s.kind.cluster"}}'], 15)
    return {n.strip() for n in p.stdout.splitlines() if n.strip().startswith("stacker-apim")}


def docker_platform() -> str:
    p = _run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"], 15)
    return p.stdout.strip() or "linux/amd64"


def image_cached(image: str) -> bool:
    return _run(["docker", "image", "inspect", image], 15).returncode == 0


# ── versions ─────────────────────────────────────────────────────────────────
def _mm(v: str) -> tuple[int, int]:
    p = v.split(".")
    return (int(p[0]), int(p[1])) if len(p) >= 2 and p[0].isdigit() and p[1].isdigit() else (0, 0)


def chart_versions(update: bool = True) -> list[str]:
    _run(["helm", "repo", "add", REPO_NAME, REPO_URL], 60)   # idempotent
    if update:
        _run(["helm", "repo", "update", REPO_NAME], 120)
    p = _run(["helm", "search", "repo", CHART, "--versions", "-o", "json"], 60)
    try:
        return [r["version"] for r in json.loads(p.stdout or "[]") if r.get("name") == CHART]
    except json.JSONDecodeError:
        return []


def resolve_version(version: str) -> tuple[Optional[str], Optional[str]]:
    """Chart version == APIM version. 'latest' -> newest stable chart."""
    versions = [v for v in chart_versions() if v.count(".") == 2 and v.replace(".", "").isdigit()]
    if not versions:
        return None, "could not list graviteeio/apim chart versions (is https://helm.gravitee.io reachable?)"
    if version in ("", "latest"):
        resolved = max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))
    elif version in versions:
        resolved = version
    else:
        same = sorted((v for v in versions if _mm(v) == _mm(version)),
                      key=lambda v: tuple(int(x) for x in v.split(".")))
        hint = f" Available {'.'.join(map(str, _mm(version)))}.x: {same[-5:]}" if same else ""
        return None, f"no graviteeio/apim chart {version}.{hint}"
    if _mm(resolved) < MIN_VERSION:
        return None, f"APIM {resolved} isn't supported on kind (its chart can't pin NodePorts); use >= 4.1."
    return resolved, None


# ── ports ────────────────────────────────────────────────────────────────────
def host_ports(offset: int) -> dict[str, int]:
    return {c: host + offset for c, (_np, host, _role, _img) in COMPONENTS.items()}


def urls_for(offset: int) -> dict[str, str]:
    hp = host_ports(offset)
    return {
        "console": f"http://localhost:{hp['ui']} (admin/admin)",
        "portal": f"http://localhost:{hp['portal']}",
        "management API": f"http://localhost:{hp['api']}/management",
        "gateway": f"http://localhost:{hp['gateway']}",
    }


def allocate_offset(instance: str) -> Optional[int]:
    rec = load(instance)
    if rec is not None:
        return rec.offset
    claimed = {r.offset for i in known_instances() if (r := load(i))}
    for off in range(0, MAX_OFFSET + 1, OFFSET_STEP):
        if off in claimed:
            continue
        if not runner.ports_in_use(list(host_ports(off).values())):
            return off
    return None


# ── provisioning files ───────────────────────────────────────────────────────
def _kind_config(instance: str, offset: int) -> str:
    maps = "\n".join(
        f'  - {{containerPort: {np}, hostPort: {host + offset}, listenAddress: "127.0.0.1"}}'
        for (np, host, _r, _i) in COMPONENTS.values())
    return (f"kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nname: {cluster_name(instance)}\n"
            f"nodes:\n- role: control-plane\n  extraPortMappings:\n{maps}\n")


DATASTORES = f"""apiVersion: v1
kind: PersistentVolumeClaim
metadata: {{name: mongo-data}}
spec: {{accessModes: [ReadWriteOnce], resources: {{requests: {{storage: 2Gi}}}}}}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {{name: elasticsearch-data}}
spec: {{accessModes: [ReadWriteOnce], resources: {{requests: {{storage: 2Gi}}}}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: mongo}}
spec:
  strategy: {{type: Recreate}}
  selector: {{matchLabels: {{app: mongo}}}}
  template:
    metadata: {{labels: {{app: mongo}}}}
    spec:
      containers:
      - name: mongo
        image: {MONGO_IMAGE}
        imagePullPolicy: IfNotPresent
        ports: [{{containerPort: 27017}}]
        readinessProbe: {{exec: {{command: ["mongosh", "--quiet", "--eval", "db.adminCommand('ping')"]}}, periodSeconds: 5}}
        volumeMounts: [{{name: data, mountPath: /data/db}}]
      volumes: [{{name: data, persistentVolumeClaim: {{claimName: mongo-data}}}}]
---
apiVersion: v1
kind: Service
metadata: {{name: mongo}}
spec: {{selector: {{app: mongo}}, ports: [{{port: 27017}}]}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: elasticsearch}}
spec:
  strategy: {{type: Recreate}}
  selector: {{matchLabels: {{app: elasticsearch}}}}
  template:
    metadata: {{labels: {{app: elasticsearch}}}}
    spec:
      containers:
      - name: elasticsearch
        image: {ES_IMAGE}
        imagePullPolicy: IfNotPresent
        ports: [{{containerPort: 9200}}]
        env:
        - {{name: discovery.type, value: single-node}}
        - {{name: xpack.security.enabled, value: "false"}}
        - {{name: cluster.name, value: elasticsearch}}
        - {{name: ES_JAVA_OPTS, value: "-Xms512m -Xmx512m"}}
        readinessProbe: {{httpGet: {{path: /_cluster/health, port: 9200}}, periodSeconds: 5}}
        volumeMounts: [{{name: data, mountPath: /usr/share/elasticsearch/data}}]
      volumes: [{{name: data, persistentVolumeClaim: {{claimName: elasticsearch-data}}}}]
---
apiVersion: v1
kind: Service
metadata: {{name: elasticsearch}}
spec: {{selector: {{app: elasticsearch}}, ports: [{{port: 9200}}]}}
"""


def _base_values(offset: int, license_path: Optional[str]) -> str:
    hp = host_ports(offset)
    lines = [
        "# Generated by gravitee-stacker — base values for APIM on kind. Your values_file is layered",
        "# on top (-f), so anything you set there wins. Changing service types/nodePorts or turning",
        "# ingress on will break the localhost URLs stacker reports.",
        "mongodb: {enabled: false}        # Bitnami subchart: images no longer pullable",
        "elasticsearch: {enabled: false}  # Bitnami subchart: images no longer pullable",
        "mongo:",
        "  uri: mongodb://mongo:27017/gravitee?serverSelectionTimeoutMS=5000&connectTimeoutMS=5000&socketTimeoutMS=5000",
        "es:",
        "  endpoints: [http://elasticsearch:9200]",
    ]
    for comp, (nodeport, _h, _r, _i) in COMPONENTS.items():
        lines += [f"{comp}:", "  autoscaling: {enabled: false}", "  image: {pullPolicy: IfNotPresent}",
                  f"  service: {{type: NodePort, nodePort: {nodeport}}}"]
        if comp == "api":
            lines.append("  ingress: {management: {enabled: false}, portal: {enabled: false}}")
        else:
            lines.append("  ingress: {enabled: false}")
        if comp == "ui":
            lines.append(f"  baseURL: http://localhost:{hp['api']}/management/")
        if comp == "portal":
            lines.append(f"  baseURL: http://localhost:{hp['api']}/portal/environments/DEFAULT")
    if license_path:
        key = base64.b64encode(Path(license_path).read_bytes()).decode()
        lines += ["license:", f"  key: {key}"]
    return "\n".join(lines) + "\n"


def _write_secret_file(path: Path, content: str) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def _images(version: str) -> list[str]:
    return [f"{img}:{version}" for (_np, _h, _r, img) in COMPONENTS.values()] + [MONGO_IMAGE, ES_IMAGE]


def _provision_script(instance: str, version: str, values_file: Optional[str], resume: bool) -> str:
    wd = work_dir(instance)
    ctx, node, name = kube_context(instance), node_container(instance), cluster_name(instance)
    platform = docker_platform()
    user_values = f" -f {_q(values_file)}" if values_file else ""
    preload = "\n".join(
        f"if docker image inspect {_q(img)} >/dev/null 2>&1; then "
        f"echo 'preload {img}'; docker save --platform {platform} {_q(img)} | "
        f"docker exec -i {node} ctr -n k8s.io images import --snapshotter=overlayfs - >/dev/null "
        f"|| echo 'preload failed for {img} (the node will pull it)'; "
        f"else echo 'not cached: {img} (the node will pull it)'; fi"
        for img in _images(version))
    if resume:
        body = f"""step "start stopped cluster"
docker start {node} >/dev/null
for i in $(seq 1 60); do kubectl --context {ctx} get --raw=/readyz >/dev/null 2>&1 && break; sleep 2; done
step "cluster API ready"
"""
    else:
        body = f"""step "create kind cluster {name}"
kind create cluster --config {_q(wd / 'kind.yaml')} --wait 120s
step "preload cached images"
{preload}
step "namespace + Mongo/Elasticsearch"
kubectl --context {ctx} create namespace {NAMESPACE}
kubectl --context {ctx} -n {NAMESPACE} apply -f {_q(wd / 'datastores.yaml')}
step "helm install {CHART} {version}"
helm repo add {REPO_NAME} {REPO_URL} >/dev/null 2>&1 || true
helm install {RELEASE} {CHART} --version {version} --kube-context {ctx} -n {NAMESPACE} -f {_q(wd / 'values.yaml')}{user_values}
"""
    return f"""#!/usr/bin/env bash
# Generated by gravitee-stacker — provisions APIM {version} on kind cluster {name}.
set -euo pipefail
trap 'echo "{_FAIL} (exit $?) at: $STEP"' ERR
step() {{ STEP="$1"; echo "== $1 ($(date +%H:%M:%S))"; }}
{body}step "done — pods start now; helm_wait reports readiness"
echo "{_OK}"
"""


def _q(s) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"


# ── launch / status ──────────────────────────────────────────────────────────
def launch(instance: str, version: str, offset: int, license_path: Optional[str],
           values_file: Optional[str], resume: bool) -> HelmUp:
    wd = work_dir(instance)
    if not resume:
        (wd / "kind.yaml").write_text(_kind_config(instance, offset))
        (wd / "datastores.yaml").write_text(DATASTORES)
        _write_secret_file(wd / "values.yaml", _base_values(offset, license_path))
    script = wd / "provision.sh"
    script.write_text(_provision_script(instance, version, values_file, resume))
    log = open(log_path(instance), "w")
    proc = subprocess.Popen(["bash", str(script)], stdout=log, stderr=subprocess.STDOUT,
                            env=runner._child_env(), start_new_session=True)
    rec = HelmUp(instance=instance, version=version, offset=offset, cluster=cluster_name(instance),
                 pid=proc.pid, started=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                 values_file=values_file, license=bool(license_path))
    record(rec)
    return rec


def _provision_state(instance: str) -> str:
    """'running' | 'ok' | 'failed' | 'unknown' — the background provisioning job."""
    rec = load(instance)
    if rec and rec.pid and runner.pid_alive(rec.pid):
        return "running"
    try:
        text = log_path(instance).read_text()
    except OSError:
        return "unknown"
    if _FAIL in text:
        return "failed"
    return "ok" if _OK in text else "unknown"


def deployments(instance: str) -> dict[str, dict]:
    p = _run(["kubectl", "--context", kube_context(instance), "-n", NAMESPACE, "get", "deploy", "-o", "json"], 30)
    out = {}
    try:
        for d in json.loads(p.stdout or "{}").get("items", []):
            name = d["metadata"]["name"]
            want = d.get("spec", {}).get("replicas", 1)
            st = d.get("status", {})
            ready = st.get("readyReplicas", 0) or 0
            updated = st.get("updatedReplicas", 0) or 0   # mid-upgrade, old pods are still "ready"
            out[name] = {"ready": ready, "desired": want, "ok": want > 0 and ready >= want and updated >= want}
    except json.JSONDecodeError:
        pass
    return out


def _answers(port: int) -> bool:
    """True if something answers HTTP on localhost:<port> (any status code counts)."""
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(f"http://localhost:{port}/", timeout=3)
        return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False


def status(instance: str = "default") -> dict:
    rec = load(instance)
    node = node_state(instance)
    prov = _provision_state(instance) if rec else "unknown"
    deps = deployments(instance) if node == "running" else {}
    missing = [d for d in DEPLOYMENTS if d not in deps]
    not_ready = sorted(n for n, d in deps.items() if not d["ok"])
    if prov == "running":       # the background job owns the state until it finishes: right after
        overall = "starting"    # helm_up the node is still "absent" (cluster not created yet) and,
    elif node == "absent":      # on resume, still "stopped" (docker start not run yet)
        overall = "down"
    elif node == "stopped":
        overall = "stopped"
    elif prov == "failed":
        overall = "failed"
    elif deps and not missing and not not_ready and rec and all(
            _answers(p) for p in host_ports(rec.offset).values()):
        overall = "healthy"
    else:
        overall = "starting"
    out = {"instance": instance, "overall": overall, "cluster": cluster_name(instance),
           "kube_context": kube_context(instance), "namespace": NAMESPACE, "node": node,
           "provisioning": prov, "version": rec.version if rec else None,
           "offset": rec.offset if rec else None,
           "urls": urls_for(rec.offset) if rec else None,
           "deployments": deps or None,
           "not_ready": (not_ready + missing) or None,
           "values_file": rec.values_file if rec else None}
    if overall in ("failed", "starting") and rec:
        try:
            out["log_tail"] = log_path(instance).read_text()[-1500:]
        except OSError:
            pass
    return out


def stop(instance: str) -> subprocess.CompletedProcess:
    rec = load(instance)
    if rec and rec.pid and runner.pid_alive(rec.pid):   # don't leave a half-run provision behind
        try:
            os.killpg(os.getpgid(rec.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return _run(["docker", "stop", node_container(instance)], 120)


def delete(instance: str) -> subprocess.CompletedProcess:
    rec = load(instance)
    if rec and rec.pid and runner.pid_alive(rec.pid):
        try:
            os.killpg(os.getpgid(rec.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return _run(["kind", "delete", "cluster", "--name", cluster_name(instance)], 300)


def upgrade(instance: str, values_file: Optional[str], version: Optional[str]) -> subprocess.CompletedProcess:
    rec = load(instance)
    wd = work_dir(instance)
    cmd = ["helm", "upgrade", RELEASE, CHART, "--version", version or rec.version,
           "--kube-context", kube_context(instance), "-n", NAMESPACE, "-f", str(wd / "values.yaml")]
    vf = values_file if values_file is not None else rec.values_file
    if vf:
        cmd += ["-f", vf]
    return _run(cmd, 300)


def preload_images(instance: str, version: str) -> list[str]:
    """Preload any locally cached images for `version` into the node (for upgrades)."""
    out, node, platform = [], node_container(instance), docker_platform()
    for img in _images(version):
        if not image_cached(img):
            out.append(f"not cached: {img}")
            continue
        p = subprocess.run(f"docker save --platform {platform} {_q(img)} | docker exec -i {node} "
                           f"ctr -n k8s.io images import --snapshotter=overlayfs -",
                           shell=True, capture_output=True, text=True, timeout=600)
        out.append(f"{'preloaded' if p.returncode == 0 else 'preload failed'}: {img}")
    return out


def logs(instance: str, component: str, lines: int = 100) -> subprocess.CompletedProcess:
    return _run(["kubectl", "--context", kube_context(instance), "-n", NAMESPACE, "logs",
                 f"deploy/{LOG_TARGETS[component]}", f"--tail={lines}"], 60)


def tf_target(instance: str) -> dict:
    """What the Terraform tools need to drive this instance's Automation API."""
    rec = load(instance)
    if rec is None or node_state(instance) != "running":
        return {"ok": False, "message": f"kind instance '{instance}' isn't running — helm_up first."}
    return {"ok": True, "version": rec.version, "project": project_for(instance),
            "server_url": f"http://localhost:{host_ports(rec.offset)['api']}/automation"}


def license_path_for(license: str) -> tuple[Optional[str], str]:
    return apim.resolve_license(license)
