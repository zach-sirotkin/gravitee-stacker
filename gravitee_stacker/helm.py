"""Gravitee on a local kind cluster via the official Helm chart (`graviteeio/apim`).

Two profiles, one cluster per instance (namespace `apim`, release `gravitee-apim`):

- **apim** (`helm_*`, cluster `stacker-apim[-x]`): SELF-HOSTED APIM — gateway, management API,
  console, portal, Mongo, Elasticsearch. Uses the same coexist port bands as compose (0/+20000/+40000).
- **hybrid** (`hybrid_*`, cluster `stacker-hybrid[-x]`): a NEXT-GEN CLOUD HYBRID GATEWAY — the gateway
  alone (control plane disabled) connected to the user's own Gravitee Cloud with THEIR Cloud token +
  license, plus an in-cluster Redis for rate limiting. Its host port must match an HTTP domain
  registered on that gateway in Cloud (the gateway rejects any other Host header).

Why one cluster per instance: kind binds host ports when a cluster is CREATED, so a shared cluster
would hold its ports forever and block the compose stacks. Lifecycle mirrors compose: provisioning
runs in the background (`*_up`) and `*_wait` blocks until ready; down STOPS the node container
(data kept, ports freed), `volumes=True` deletes the cluster. A stopped cluster resumes on `*_up`.

Chart notes (proven on 4.14.16, rendered back to 4.1): chart version == APIM version; the chart's
Bitnami MongoDB/Elasticsearch subcharts stay OFF (images no longer pullable) — official images run as
plain manifests; services are NodePorts mapped to host ports by kind; autoscaling is off (no
metrics-server). `kind load docker-image` fails on Docker Desktop's containerd image store, so cached
images are preloaded with a single-platform `docker save | ctr import`. Secrets: the license is
written base64 into a mode-600 values file; the Cloud token goes from the user's file straight into a
Kubernetes Secret (never into a values file); neither is ever printed.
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
NAMESPACE = "apim"     # apim + hybrid profiles; AM uses "am" (see namespace())
RELEASE = "gravitee-apim"
MIN_VERSION = (4, 1)   # 4.0 charts can't pin NodePorts
MONGO_IMAGE = "mongo:6.0"
ES_IMAGE = "docker.elastic.co/elasticsearch/elasticsearch:8.8.1"
REDIS_IMAGE = "redis:7.4-alpine"
OFFSET_STEP = 20000
MAX_OFFSET = 40000
TOKEN_SECRET = "stacker-cloud-token"
INTERNAL_PORT_SHIFT = 10000   # hybrid: gateway internal API (18082) on host gateway_port + 10000

# apim profile: chart component -> (in-cluster NodePort, canonical host port, url role, image repository)
COMPONENTS = {
    "gateway": (30082, 8082, "gateway", "graviteeio/apim-gateway"),
    "api":     (30083, 8083, "management API", "graviteeio/apim-management-api"),
    "ui":      (30084, 8084, "console", "graviteeio/apim-management-ui"),
    "portal":  (30085, 8085, "portal", "graviteeio/apim-portal-ui"),
}
AM_RELEASE = "gravitee-am"
# am profile: component -> (NodePort, canonical host port, url role, image, container port, pod component label)
AM_COMPONENTS = {
    "gateway": (30092, 8092, "AM gateway", "graviteeio/am-gateway", 8092, "gateway"),
    "api":     (30093, 8093, "AM management API", "graviteeio/am-management-api", 8093, "management-api"),
    "ui":      (30094, 8094, "AM console", "graviteeio/am-management-ui", 8080, "management-ui"),
}
PROFILES = {
    "apim": {
        "prefix": "stacker-apim", "chart": CHART, "release": RELEASE, "min": MIN_VERSION, "product": "APIM",
        "deployments": [f"{RELEASE}-{c}" for c in COMPONENTS] + ["mongo", "elasticsearch"],
        "logs": {**{c: f"{RELEASE}-{c}" for c in COMPONENTS}, "mongo": "mongo", "elasticsearch": "elasticsearch"},
    },
    "hybrid": {
        "prefix": "stacker-hybrid", "chart": CHART, "release": RELEASE, "min": MIN_VERSION, "product": "APIM",
        "deployments": [f"{RELEASE}-gateway", "redis"],
        "logs": {"gateway": f"{RELEASE}-gateway", "redis": "redis"},
    },
    "am": {
        "prefix": "stacker-am", "chart": "graviteeio/am", "release": AM_RELEASE, "min": (4, 0), "product": "AM",
        "deployments": [f"{AM_RELEASE}-gateway", f"{AM_RELEASE}-management-api",
                        f"{AM_RELEASE}-management-ui", "mongo"],
        "logs": {"gateway": f"{AM_RELEASE}-gateway", "api": f"{AM_RELEASE}-management-api",
                 "ui": f"{AM_RELEASE}-management-ui", "mongo": "mongo"},
    },
}
_OK, _FAIL = "PROVISION_OK", "PROVISION_FAILED"


# ── names + state ────────────────────────────────────────────────────────────
def namespace(profile: str = "apim") -> str:
    return "am" if profile == "am" else NAMESPACE


def cluster_name(instance: str = "default", profile: str = "apim") -> str:
    prefix = PROFILES[profile]["prefix"]
    return prefix if instance == "default" else f"{prefix}-{instance}"


def project_for(instance: str = "default", profile: str = "apim") -> str:
    """Key for this instance's config folder (stacker-config/<project>/), e.g. its tf state."""
    return cluster_name(instance, profile)


def kube_context(instance: str = "default", profile: str = "apim") -> str:
    return f"kind-{cluster_name(instance, profile)}"


def node_container(instance: str = "default", profile: str = "apim") -> str:
    return f"{cluster_name(instance, profile)}-control-plane"


def state_dir() -> Path:
    d = runner.state_dir() / "helm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _key(instance: str, profile: str) -> str:
    return f"{profile}-{instance}"


def work_dir(instance: str, profile: str = "apim") -> Path:
    d = state_dir() / _key(instance, profile)
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_path(instance: str, profile: str = "apim") -> Path:
    return work_dir(instance, profile) / "provision.log"


@dataclass
class HelmUp:
    instance: str
    version: str
    cluster: str
    profile: str = "apim"
    offset: int = 0                         # apim: coexist band
    gateway_port: int = 0                   # hybrid: host port matching a Cloud HTTP domain
    pid: int = 0
    started: str = ""
    values_file: Optional[str] = None       # user's values layered on top of the base
    license: bool = False
    cloud_token_file: Optional[str] = None  # hybrid: path only, never the token itself
    gamma: bool = False                     # hybrid: control plane is Gravitee Gamma


def _meta(instance: str, profile: str) -> Path:
    return state_dir() / f"{_key(instance, profile)}.json"


def record(rec: HelmUp) -> None:
    _meta(rec.instance, rec.profile).write_text(json.dumps(asdict(rec), indent=2))


def load(instance: str, profile: str = "apim") -> Optional[HelmUp]:
    p = _meta(instance, profile)
    if not p.is_file():
        return None
    try:
        return HelmUp(**json.loads(p.read_text()))
    except (json.JSONDecodeError, TypeError, OSError):
        return None


def forget(instance: str, profile: str = "apim") -> None:
    _meta(instance, profile).unlink(missing_ok=True)
    shutil.rmtree(state_dir() / _key(instance, profile), ignore_errors=True)


def known_instances(profile: str = "apim") -> list[str]:
    pre = f"{profile}-"
    return sorted(p.stem[len(pre):] for p in state_dir().glob(f"{pre}*.json"))


# ── toolchain / docker ───────────────────────────────────────────────────────
def missing_tools() -> list[str]:
    return [t for t in ("docker", "kind", "helm", "kubectl") if not shutil.which(t)]


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=runner._child_env())


def node_state(instance: str = "default", profile: str = "apim") -> str:
    """'running' | 'stopped' | 'absent' — from the kind node container."""
    p = _run(["docker", "inspect", "-f", "{{.State.Status}}", node_container(instance, profile)], 15)
    if p.returncode != 0:
        return "absent"
    return "running" if p.stdout.strip() == "running" else "stopped"


def running_clusters() -> set[str]:
    """Names of stacker kind clusters whose node is running (config_status treats them as up)."""
    p = _run(["docker", "ps", "--filter", "label=io.x-k8s.kind.cluster",
              "--format", '{{.Label "io.x-k8s.kind.cluster"}}'], 15)
    prefixes = tuple(v["prefix"] for v in PROFILES.values())
    return {n.strip() for n in p.stdout.splitlines() if n.strip().startswith(prefixes)}


def docker_platform() -> str:
    p = _run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"], 15)
    return p.stdout.strip() or "linux/amd64"


def image_cached(image: str) -> bool:
    return _run(["docker", "image", "inspect", image], 15).returncode == 0


# ── versions ─────────────────────────────────────────────────────────────────
def _mm(v: str) -> tuple[int, int]:
    p = v.split(".")
    return (int(p[0]), int(p[1])) if len(p) >= 2 and p[0].isdigit() and p[1].isdigit() else (0, 0)


def chart_versions(update: bool = True, chart: str = CHART) -> list[str]:
    _run(["helm", "repo", "add", REPO_NAME, REPO_URL], 60)   # idempotent
    if update:
        _run(["helm", "repo", "update", REPO_NAME], 120)
    p = _run(["helm", "search", "repo", chart, "--versions", "-o", "json"], 60)
    try:
        return [r["version"] for r in json.loads(p.stdout or "[]") if r.get("name") == chart]
    except json.JSONDecodeError:
        return []


def resolve_version(version: str, profile: str = "apim") -> tuple[Optional[str], Optional[str]]:
    """Chart version == product version (APIM or AM). 'latest' -> newest stable chart."""
    prof = PROFILES[profile]
    chart = prof["chart"]
    versions = [v for v in chart_versions(chart=chart) if v.count(".") == 2 and v.replace(".", "").isdigit()]
    if not versions:
        return None, f"could not list {chart} chart versions (is https://helm.gravitee.io reachable?)"
    if version in ("", "latest"):
        resolved = max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))
    elif version in versions:
        resolved = version
    else:
        same = sorted((v for v in versions if _mm(v) == _mm(version)),
                      key=lambda v: tuple(int(x) for x in v.split(".")))
        hint = f" Available {'.'.join(map(str, _mm(version)))}.x: {same[-5:]}" if same else ""
        return None, f"no {chart} chart {version}.{hint}"
    if _mm(resolved) < prof["min"]:
        return None, (f"{prof['product']} {resolved} isn't supported on kind; use >= "
                      f"{'.'.join(map(str, prof['min']))}.")
    return resolved, None


# ── ports ────────────────────────────────────────────────────────────────────
def _components(profile: str) -> dict:
    return AM_COMPONENTS if profile == "am" else COMPONENTS


def host_ports(offset: int, profile: str = "apim") -> dict[str, int]:
    """apim/am profile: component -> host port for a coexist band."""
    return {c: spec[1] + offset for c, spec in _components(profile).items()}


def ports_of(rec: HelmUp) -> dict[str, int]:
    if rec.profile == "hybrid":
        return {"gateway": rec.gateway_port, "internal": rec.gateway_port + INTERNAL_PORT_SHIFT}
    return host_ports(rec.offset, rec.profile)


def urls_for(offset: int, profile: str = "apim") -> dict[str, str]:
    hp = host_ports(offset, profile)
    if profile == "am":
        return {
            "console": f"http://localhost:{hp['ui']} (admin/adminadmin)",
            "management API": f"http://localhost:{hp['api']}/management",
            "gateway": f"http://localhost:{hp['gateway']}/<domain-hrid> (e.g. /<domain>/oidc/.well-known/openid-configuration)",
        }
    return {
        "console": f"http://localhost:{hp['ui']} (admin/admin)",
        "portal": f"http://localhost:{hp['portal']}",
        "management API": f"http://localhost:{hp['api']}/management",
        "gateway": f"http://localhost:{hp['gateway']}",
    }


def urls_of(rec: HelmUp) -> dict[str, str]:
    if rec.profile == "hybrid":
        gp = rec.gateway_port
        return {"gateway": f"http://localhost:{gp}",
                "gateway internal API": f"http://localhost:{gp + INTERNAL_PORT_SHIFT}/_node (admin/adminadmin)"}
    return urls_for(rec.offset, rec.profile)


def allocate_offset(instance: str, profile: str = "apim") -> Optional[int]:
    rec = load(instance, profile)
    if rec is not None:
        return rec.offset
    claimed = {r.offset for i in known_instances(profile) if (r := load(i, profile))}
    for off in range(0, MAX_OFFSET + 1, OFFSET_STEP):
        if off in claimed:
            continue
        if not runner.ports_in_use(list(host_ports(off, profile).values())):
            return off
    return None


# ── provisioning files ───────────────────────────────────────────────────────
def _kind_config(instance: str, profile: str, ports: dict[str, int]) -> str:
    if profile == "hybrid":
        pairs = [(30082, ports["gateway"]), (30182, ports["internal"])]
    else:
        pairs = [(spec[0], ports[c]) for c, spec in _components(profile).items()]
    maps = "\n".join(f'  - {{containerPort: {np}, hostPort: {hp}, listenAddress: "127.0.0.1"}}' for np, hp in pairs)
    return (f"kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nname: {cluster_name(instance, profile)}\n"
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


# hybrid profile: Redis for rate limiting (official image) + a NodePort for the gateway's internal API
HYBRID_EXTRAS = f"""apiVersion: apps/v1
kind: Deployment
metadata: {{name: redis}}
spec:
  selector: {{matchLabels: {{app: redis}}}}
  template:
    metadata: {{labels: {{app: redis}}}}
    spec:
      containers:
      - name: redis
        image: {REDIS_IMAGE}
        imagePullPolicy: IfNotPresent
        ports: [{{containerPort: 6379}}]
        readinessProbe: {{exec: {{command: ["redis-cli", "ping"]}}, periodSeconds: 5}}
---
apiVersion: v1
kind: Service
metadata: {{name: redis}}
spec: {{selector: {{app: redis}}, ports: [{{port: 6379}}]}}
---
apiVersion: v1
kind: Service
metadata: {{name: {RELEASE}-gateway-internal}}
spec:
  type: NodePort
  selector: {{app.kubernetes.io/component: gateway, app.kubernetes.io/instance: {RELEASE}}}
  ports: [{{name: internal-api, port: 18082, targetPort: 18082, nodePort: 30182}}]
"""


# am profile: Mongo (same manifests as apim, on a PVC) + stacker-owned NodePort Services. The AM chart's
# Services can't pin a nodePort, so these select the chart's pods by label at fixed ports instead.
AM_EXTRAS = "---\n".join(d for d in DATASTORES.split("---\n") if "mongo" in d) + "".join(
    f"""---
apiVersion: v1
kind: Service
metadata: {{name: stacker-am-{c}}}
spec:
  type: NodePort
  selector: {{app.kubernetes.io/instance: {AM_RELEASE}, app.kubernetes.io/component: {label}}}
  ports: [{{port: {cport}, targetPort: {cport}, nodePort: {np}}}]
""" for c, (np, _h, _r, _i, cport, label) in AM_COMPONENTS.items())


def _license_lines(license_path: Optional[str]) -> list[str]:
    if not license_path:
        return []
    return ["license:", f"  key: {base64.b64encode(Path(license_path).read_bytes()).decode()}"]


def _base_values(offset: int, license_path: Optional[str]) -> str:
    """apim profile base values."""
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
        "# The console bootstraps from the management API, which hands back installation.api.url —",
        "# chart default https://apim.example.com (fine behind the docs' ingress, broken on localhost).",
        "installation:",
        "  api:",
        f"    url: \"http://localhost:{hp['api']}\"",
        "  standalone:",
        "    console:",
        f"      urls: [{{orgId: DEFAULT, url: \"http://localhost:{hp['ui']}/\"}}]",
        "    portal:",
        f"      urls: [{{envId: DEFAULT, url: \"http://localhost:{hp['portal']}/\"}}]",
    ]
    for comp, (nodeport, _h, _r, _i) in COMPONENTS.items():
        lines += [f"{comp}:", "  autoscaling: {enabled: false}", "  image: {pullPolicy: IfNotPresent}",
                  f"  service: {{type: NodePort, nodePort: {nodeport}}}"]
        if comp == "api":
            lines.append("  ingress: {management: {enabled: false}, portal: {enabled: false}}")
            lines.append(f"  portalURL: \"http://localhost:{hp['portal']}\"   # portal links in emails")
        else:
            lines.append("  ingress: {enabled: false}")
        if comp == "ui":
            lines.append(f"  baseURL: http://localhost:{hp['api']}/management/")
        if comp == "portal":
            lines.append(f"  baseURL: http://localhost:{hp['api']}/portal/environments/DEFAULT")
    return "\n".join(lines + _license_lines(license_path)) + "\n"


GAMMA_MIN_VERSION = (4, 12)   # first chart with the top-level `gamma.enabled` key


def _am_values(offset: int, license_path: Optional[str]) -> str:
    """am profile base values."""
    hp = host_ports(offset, "am")
    uri = "mongodb://mongo:27017/gravitee-am?serverSelectionTimeoutMS=5000&connectTimeoutMS=5000"
    lines = [
        "# Generated by gravitee-stacker — base values for AM on kind. Your values_file is layered on",
        "# top (-f), so anything you set there wins. Services stay ClusterIP: stacker adds its own",
        "# NodePort Services (stacker-am-*) because the AM chart can't pin nodePorts.",
        "mongodb-replicaset: {enabled: false}   # old charts' Bitnami subchart: images no longer pullable",
        "mongo:                                 # per the AM Helm docs: mongo.uri feeds every repository",
        f"  uri: \"{uri}\"",                   # and the default data plane
        "  rsEnabled: false",
        "console:                               # 4.14+ charts; harmless before",
        f"  ui: {{url: \"http://localhost:{hp['ui']}\"}}",
        f"  api: {{url: \"http://localhost:{hp['api']}/management\"}}",
    ]
    for comp in AM_COMPONENTS:
        lines += [f"{comp}:", "  autoscaling: {enabled: false}", "  image: {pullPolicy: IfNotPresent}",
                  "  ingress: {enabled: false}"]
        if comp == "api":
            lines.append(f"  gateway: {{url: \"http://localhost:{hp['gateway']}\"}}")
        if comp == "ui":
            lines.append(f"  baseURL: http://localhost:{hp['api']}/management")
    return "\n".join(lines + _license_lines(license_path)) + "\n"


def _hybrid_values(license_path: Optional[str], gamma: bool = False) -> str:
    """hybrid profile base values: gateway only, connected to Gravitee Cloud by the Cloud token."""
    lines = [
        "# Generated by gravitee-stacker — Next-Gen Cloud HYBRID gateway on kind. The control plane is",
        "# your Gravitee Cloud; only the gateway runs here. Your values_file is layered on top (-f).",
        "mongodb: {enabled: false}",
        "elasticsearch: {enabled: false}",
        "api: {enabled: false}",
        "ui: {enabled: false}",
        "portal: {enabled: false}",
        "alerts: {enabled: false}",
        "es: {enabled: false}            # analytics go to Cloud",
        "ratelimit: {type: redis}",
        f"gamma: {{enabled: {'true' if gamma else 'false'}}}   # true for a Gravitee GAMMA control plane (AuthZ/PDP sync)",
        "gateway:",
        "  autoscaling: {enabled: false}",
        "  image: {pullPolicy: IfNotPresent}",
        "  service: {type: NodePort, nodePort: 30082}",
        "  ingress: {enabled: false}",
        "  env:",
        "    - name: gravitee_cloud_token   # from the Secret stacker creates out of YOUR token file",
        f"      valueFrom: {{secretKeyRef: {{name: {TOKEN_SECRET}, key: token}}}}",
        "  services:",
        "    core: {http: {enabled: true}}  # internal API on 18082 (/_node/health)",
        "    sync: {kubernetes: {enabled: false}}",
        "    bridge: {enabled: false}",
        "  ratelimit:",
        "    redis: {host: redis, port: 6379, ssl: false}",
        "  reporters: {file: {enabled: false}}",
    ]
    return "\n".join(lines + _license_lines(license_path)) + "\n"


def _write_secret_file(path: Path, content: str) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def _images(version: str, profile: str = "apim") -> list[str]:
    if profile == "hybrid":
        return [f"{COMPONENTS['gateway'][3]}:{version}", REDIS_IMAGE]
    if profile == "am":
        return [f"{spec[3]}:{version}" for spec in AM_COMPONENTS.values()] + [MONGO_IMAGE]
    return [f"{img}:{version}" for (_np, _h, _r, img) in COMPONENTS.values()] + [MONGO_IMAGE, ES_IMAGE]


def _q(s) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"


def _provision_script(instance: str, profile: str, version: str, values_file: Optional[str],
                      resume: bool, token_file: Optional[str] = None) -> str:
    wd = work_dir(instance, profile)
    ctx, node, name = kube_context(instance, profile), node_container(instance, profile), cluster_name(instance, profile)
    platform = docker_platform()
    chart, release = PROFILES[profile]["chart"], PROFILES[profile]["release"]
    NS = namespace(profile)
    user_values = f" -f {_q(values_file)}" if values_file else ""
    preload = "\n".join(
        f"if docker image inspect {_q(img)} >/dev/null 2>&1; then "
        f"echo 'preload {img}'; docker save --platform {platform} {_q(img)} | "
        f"docker exec -i {node} ctr -n k8s.io images import --snapshotter=overlayfs - >/dev/null "
        f"|| echo 'preload failed for {img} (the node will pull it)'; "
        f"else echo 'not cached: {img} (the node will pull it)'; fi"
        for img in _images(version, profile))
    if resume:
        body = f"""step "start stopped cluster"
docker start {node} >/dev/null
for i in $(seq 1 60); do kubectl --context {ctx} get --raw=/readyz >/dev/null 2>&1 && break; sleep 2; done
step "cluster API ready"
""" + (f"""step "wait for Mongo to answer, then restart AM"
# After a node restart every pod starts at once. If AM's management API can't reach Mongo it stops
# its services but the JVM keeps running (no port, never exits), so it sits until the startup probe
# kills it ~5 min later. Deployment status is stale right after the restart, so ping Mongo itself.
for i in $(seq 1 90); do
  kubectl --context {ctx} -n {NS} exec deploy/mongo -- mongosh --quiet --eval 'db.runCommand({{ping:1}}).ok' 2>/dev/null | grep -q 1 && break
  sleep 2
done
kubectl --context {ctx} -n {NS} rollout restart deploy -l app.kubernetes.io/instance={release}
""" if profile == "am" else "")
    else:
        if profile == "hybrid":
            # the token goes from the user's file straight into a Secret (whitespace stripped), never echoed
            deps = f"""step "Cloud token Secret + Redis"
tr -d ' \\n\\r\\t' < {_q(token_file)} | kubectl --context {ctx} -n {NS} create secret generic {TOKEN_SECRET} --from-file=token=/dev/stdin >/dev/null
kubectl --context {ctx} -n {NS} apply -f {_q(wd / 'extras.yaml')}
"""
        elif profile == "am":
            deps = f"""step "Mongo + NodePort services"
kubectl --context {ctx} -n {NS} apply -f {_q(wd / 'extras.yaml')}
"""
        else:
            deps = f"""step "Mongo/Elasticsearch"
kubectl --context {ctx} -n {NS} apply -f {_q(wd / 'datastores.yaml')}
"""
        body = f"""step "create kind cluster {name}"
kind create cluster --config {_q(wd / 'kind.yaml')} --wait 120s
step "preload cached images"
{preload}
step "namespace"
kubectl --context {ctx} create namespace {NS}
{deps}step "helm install {chart} {version}"
helm repo add {REPO_NAME} {REPO_URL} >/dev/null 2>&1 || true
helm install {release} {chart} --version {version} --kube-context {ctx} -n {NS} -f {_q(wd / 'values.yaml')}{user_values}
"""
    return f"""#!/usr/bin/env bash
# Generated by gravitee-stacker — provisions {profile} {version} on kind cluster {name}.
set -euo pipefail
trap 'echo "{_FAIL} (exit $?) at: $STEP"' ERR
step() {{ STEP="$1"; echo "== $1 ($(date +%H:%M:%S))"; }}
{body}step "done — pods start now; wait reports readiness"
echo "{_OK}"
"""


# ── launch / status ──────────────────────────────────────────────────────────
def launch(instance: str, version: str, license_path: Optional[str], values_file: Optional[str],
           resume: bool, profile: str = "apim", offset: int = 0, gateway_port: int = 0,
           token_file: Optional[str] = None, gamma: bool = False) -> HelmUp:
    wd = work_dir(instance, profile)
    rec = HelmUp(instance=instance, version=version, cluster=cluster_name(instance, profile), profile=profile,
                 offset=offset, gateway_port=gateway_port, values_file=values_file,
                 license=bool(license_path), cloud_token_file=token_file, gamma=gamma)
    if not resume:
        (wd / "kind.yaml").write_text(_kind_config(instance, profile, ports_of(rec)))
        if profile == "hybrid":
            (wd / "extras.yaml").write_text(HYBRID_EXTRAS)
            _write_secret_file(wd / "values.yaml", _hybrid_values(license_path, gamma))
        elif profile == "am":
            (wd / "extras.yaml").write_text(AM_EXTRAS)
            _write_secret_file(wd / "values.yaml", _am_values(offset, license_path))
        else:
            (wd / "datastores.yaml").write_text(DATASTORES)
            _write_secret_file(wd / "values.yaml", _base_values(offset, license_path))
    script = wd / "provision.sh"
    script.write_text(_provision_script(instance, profile, version, values_file, resume, token_file))
    log = open(log_path(instance, profile), "w")
    proc = subprocess.Popen(["bash", str(script)], stdout=log, stderr=subprocess.STDOUT,
                            env=runner._child_env(), start_new_session=True)
    rec.pid = proc.pid
    rec.started = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    record(rec)
    return rec


def _provision_state(instance: str, profile: str = "apim") -> str:
    """'running' | 'ok' | 'failed' | 'unknown' — the background provisioning job."""
    rec = load(instance, profile)
    if rec and rec.pid and runner.pid_alive(rec.pid):
        return "running"
    try:
        text = log_path(instance, profile).read_text()
    except OSError:
        return "unknown"
    if _FAIL in text:
        return "failed"
    return "ok" if _OK in text else "unknown"


def deployments(instance: str, profile: str = "apim") -> dict[str, dict]:
    p = _run(["kubectl", "--context", kube_context(instance, profile), "-n", namespace(profile),
              "get", "deploy", "-o", "json"], 30)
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


def node_health(port: int) -> Optional[dict]:
    """The gateway's /_node/health on its internal API (basic admin/adminadmin), or None.
    A 500 means some probe is unhealthy — its body still carries the per-probe detail."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://localhost:{port}/_node/health")
    req.add_header("Authorization", "Basic " + base64.b64encode(b"admin:adminadmin").decode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}")
        except ValueError:
            return None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _probes(health: Optional[dict]) -> dict[str, bool]:
    return {k: bool(v.get("healthy")) for k, v in (health or {}).items() if isinstance(v, dict)}


def status(instance: str = "default", profile: str = "apim") -> dict:
    rec = load(instance, profile)
    node = node_state(instance, profile)
    prov = _provision_state(instance, profile) if rec else "unknown"
    deps = deployments(instance, profile) if node == "running" else {}
    missing = [d for d in PROFILES[profile]["deployments"] if d not in deps]
    not_ready = sorted(n for n, d in deps.items() if not d["ok"])
    ports = ports_of(rec) if rec else {}
    check = [p for c, p in ports.items() if c != "internal"]
    if prov == "running":       # the background job owns the state until it finishes: right after
        overall = "starting"    # *_up the node is still "absent" (cluster not created yet) and,
    elif node == "absent":      # on resume, still "stopped" (docker start not run yet)
        overall = "down"
    elif node == "stopped":
        overall = "stopped"
    elif prov == "failed":
        overall = "failed"
    elif deps and not missing and not not_ready and check and all(_answers(p) for p in check):
        overall = "healthy"
    else:
        overall = "starting"
    out = {"instance": instance, "profile": profile, "overall": overall, "cluster": cluster_name(instance, profile),
           "kube_context": kube_context(instance, profile), "namespace": namespace(profile), "node": node,
           "provisioning": prov, "version": rec.version if rec else None,
           "offset": rec.offset if rec and profile == "apim" else None,
           "gateway_port": rec.gateway_port if rec and profile == "hybrid" else None,
           "control_plane": (("gamma" if rec.gamma else "apim") if rec and profile == "hybrid" else None),
           "urls": urls_of(rec) if rec else None,
           "deployments": deps or None,
           "not_ready": (not_ready + missing) or None,
           "values_file": rec.values_file if rec else None}
    if profile == "hybrid" and overall == "healthy":
        probes = _probes(node_health(ports["internal"]))
        out["node_health"] = probes or None
        mgmt = probes.get("management-repository")
        out["cloud"] = ("connected" if mgmt else "NOT syncing from Cloud (check token/version)") if probes else "unknown"
    if overall in ("failed", "starting") and rec:
        try:
            out["log_tail"] = log_path(instance, profile).read_text()[-1500:]
        except OSError:
            pass
    return out


def _kill_provision(rec: Optional[HelmUp]) -> None:
    if rec and rec.pid and runner.pid_alive(rec.pid):   # don't leave a half-run provision behind
        try:
            os.killpg(os.getpgid(rec.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def stop(instance: str, profile: str = "apim") -> subprocess.CompletedProcess:
    _kill_provision(load(instance, profile))
    return _run(["docker", "stop", node_container(instance, profile)], 120)


def delete(instance: str, profile: str = "apim") -> subprocess.CompletedProcess:
    _kill_provision(load(instance, profile))
    return _run(["kind", "delete", "cluster", "--name", cluster_name(instance, profile)], 300)


def upgrade(instance: str, values_file: Optional[str], version: Optional[str],
            profile: str = "apim") -> subprocess.CompletedProcess:
    rec = load(instance, profile)
    wd = work_dir(instance, profile)
    cmd = ["helm", "upgrade", PROFILES[profile]["release"], PROFILES[profile]["chart"], "--version", version or rec.version,
           "--kube-context", kube_context(instance, profile), "-n", namespace(profile), "-f", str(wd / "values.yaml")]
    vf = values_file if values_file is not None else rec.values_file
    if vf:
        cmd += ["-f", vf]
    return _run(cmd, 300)


def preload_images(instance: str, version: str, profile: str = "apim") -> list[str]:
    """Preload any locally cached images for `version` into the node (for upgrades)."""
    out, node, platform = [], node_container(instance, profile), docker_platform()
    for img in _images(version, profile):
        if not image_cached(img):
            out.append(f"not cached: {img}")
            continue
        p = subprocess.run(f"docker save --platform {platform} {_q(img)} | docker exec -i {node} "
                           f"ctr -n k8s.io images import --snapshotter=overlayfs -",
                           shell=True, capture_output=True, text=True, timeout=600)
        out.append(f"{'preloaded' if p.returncode == 0 else 'preload failed'}: {img}")
    return out


def logs(instance: str, component: str, lines: int = 100, profile: str = "apim") -> subprocess.CompletedProcess:
    return _run(["kubectl", "--context", kube_context(instance, profile), "-n", namespace(profile), "logs",
                 f"deploy/{PROFILES[profile]['logs'][component]}", f"--tail={lines}"], 60)


def tf_target(instance: str) -> dict:
    """What the Terraform tools need to drive an apim-profile instance's Automation API."""
    rec = load(instance, "apim")
    if rec is None or node_state(instance, "apim") != "running":
        return {"ok": False, "message": f"kind instance '{instance}' isn't running — helm_up first."}
    return {"ok": True, "version": rec.version, "project": project_for(instance, "apim"),
            "server_url": f"http://localhost:{host_ports(rec.offset)['api']}/automation"}


def license_path_for(license: str) -> tuple[Optional[str], str]:
    return apim.resolve_license(license)
