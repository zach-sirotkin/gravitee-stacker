"""Terraform / Automation-API integration for APIM (Phase 1).

Positioning: Terraform here is **seed / declare**, NOT continuous reconcile — apply once to
stand up a scenario on a running stack, then interact with it via the console. So the tools
default to showing a plan (drift) before any apply, and nothing is ever auto-applied on up.

State lifecycle: the tfstate is DATA-BOUND. It maps your HCL to the real API ids in Mongo, so
it is valid only while that data lives. Stacker keeps it in the per-project config folder
(`<config_dir>/<project>/tf/`) and RESETS it whenever it wipes the instance's volumes
(`apim_down(volumes=True)` or a wipe-forcing version change) — non-destructive, since the state
then points at resources that no longer exist. Your `.tf` config is the durable, version-
independent definition; re-apply it onto each fresh stack.

Version gating: the Automation API floor is effectively APIM 4.9, and the provider version must
match the APIM version (compat matrix at https://documentation.gravitee.io/apim/terraform).
We auto-select the provider constraint for the running version and warn about resources that
need a newer APIM (portals >=4.13, authorization >=4.14, MCP >=4.13).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from . import apim, helm, runner

MIN_TF = (1, 9)  # the gravitee-io/apim provider requires Terraform / OpenTofu 1.9+
_GENERATED_TF = "_stacker_provider.tf"  # our generated provider block (never treated as user config)


# ── toolchain ────────────────────────────────────────────────────────────────
def terraform_bin() -> Optional[str]:
    """Path to terraform (or opentofu) if installed, else None."""
    return shutil.which("terraform") or shutil.which("tofu")


def terraform_version() -> Optional[tuple[int, int, int]]:
    b = terraform_bin()
    if not b:
        return None
    try:
        p = subprocess.run([b, "version", "-json"], capture_output=True, text=True, timeout=15)
        v = json.loads(p.stdout).get("terraform_version", "")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def toolchain_ok() -> tuple[bool, str]:
    """(ok, message) — terraform present and new enough."""
    v = terraform_version()
    if v is None:
        return False, "terraform (or opentofu) is not installed — needed for the apim_tf_* tools."
    if v < MIN_TF:
        return False, f"terraform {'.'.join(map(str, v))} is too old; the provider needs >= 1.9."
    return True, f"terraform {'.'.join(map(str, v))}"


# ── version gating (compat matrix) ───────────────────────────────────────────
def _major_minor(v: Optional[str]) -> Optional[tuple[int, int]]:
    m = re.match(r"(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def provider_constraint_for(apim_version: Optional[str]) -> Optional[str]:
    """Provider version constraint matched to the running APIM version, or None below the
    Automation-API floor (APIM < 4.9). Matrix: 4.12+ -> 1.2.x, 4.11 -> 1.0.x, 4.9/4.10 -> 0.5.x."""
    mm = _major_minor(apim_version)
    if mm is None:
        return None
    if mm >= (4, 12):
        return "~> 1.2.0"
    if mm == (4, 11):
        return "~> 1.0.0"
    if mm in ((4, 9), (4, 10)):
        return "~> 0.5.0"
    return None  # < 4.9: Automation API not available


def floor_ok(apim_version: Optional[str]) -> bool:
    return provider_constraint_for(apim_version) is not None


def feature_gate_warnings(apim_version: Optional[str], config_text: str) -> list[str]:
    """Warn about resources in the config that need a newer APIM than is running."""
    mm = _major_minor(apim_version) or (0, 0)
    warns = []
    if mm < (4, 14) and re.search(r"\bapim_authz_\w+", config_text):
        warns.append("config uses apim_authz_* (Authorization) which needs APIM >= 4.14")
    if mm < (4, 13) and re.search(r"\bapim_(portal\w*|catalog_mcp_server|mcp_proxy)\b", config_text):
        warns.append("config uses portal / MCP resources which need APIM >= 4.13")
    return warns


# ── per-project state locations ──────────────────────────────────────────────
def state_dir(project: str) -> Path:
    """Where the generated provider + tfstate live for a project (data-bound; reset on wipe)."""
    return runner.config_dir() / project / "tf"


def plugin_cache_dir() -> Path:
    d = Path.home() / ".gravitee" / "stacker-tf-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ── bundled seed packs (ready-made HCL scenarios shipped with stacker) ────────
def packs_dir() -> Path:
    return Path(__file__).resolve().parent / "tf-packs"


def list_packs() -> list[str]:
    d = packs_dir()
    return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []


def pack_dir(pack: str) -> Optional[Path]:
    d = packs_dir() / pack
    return d if d.is_dir() else None


def reset_state(project: str) -> bool:
    """Delete a project's tf working dir (called when its volumes are wiped). Best-effort."""
    d = state_dir(project)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
        return True
    return False


def has_state(project: str) -> bool:
    return (state_dir(project) / "terraform.tfstate").is_file()


# ── provider wiring for a running instance ───────────────────────────────────
def automation_url(instance: str) -> Optional[str]:
    """server_url for the provider — the instance's mgmt-api Automation endpoint (coexist-safe)."""
    rec = apim._rec_for(instance)
    if rec is None:
        return None
    port = apim.plan_ports(rec.offset, rec.variant, rec.features)["urls"].get("management API")
    return f"http://localhost:{port}/automation" if port else None


def _write_provider(sdir: Path, server_url: str, constraint: str) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / _GENERATED_TF).write_text(
        'terraform {\n'
        '  required_providers {\n'
        '    apim = {\n'
        '      source  = "gravitee-io/apim"\n'
        f'      version = "{constraint}"\n'
        '    }\n'
        '  }\n'
        '}\n\n'
        'provider "apim" {\n'
        f'  server_url = "{server_url}"\n'
        '  username   = "admin"  # stacker local stack\n'
        '  password   = "admin"\n'
        '}\n'
    )


def _stage_config(sdir: Path, config_dir: Optional[str]) -> int:
    """Copy the user's *.tf / *.tfvars into the working dir (minus any stray provider block),
    removing previously-staged files first. Returns the number of config files staged."""
    for f in list(sdir.glob("*.tf")) + list(sdir.glob("*.tfvars")) + list(sdir.glob("*.tf.json")):
        if f.name != _GENERATED_TF:
            f.unlink()
    if not config_dir:
        return 0
    src = Path(config_dir).expanduser()
    n = 0
    for pat in ("*.tf", "*.tf.json", "*.tfvars", "*.tfvars.json"):
        for f in src.glob(pat):
            if f.name == _GENERATED_TF:
                continue
            shutil.copy2(f, sdir / f.name)
            n += 1
    return n


def _staged_config_text(sdir: Path) -> str:
    out = []
    for f in sdir.glob("*.tf"):
        if f.name != _GENERATED_TF:
            out.append(f.read_text(errors="ignore"))
    return "\n".join(out)


# ── run ──────────────────────────────────────────────────────────────────────
def run(instance: str, action: str, config_dir: Optional[str] = None, backend: str = "compose") -> dict:
    """Run a terraform action ('plan' | 'apply' | 'destroy') against a running APIM instance.

    Generates the provider for the instance, stages the user's config, inits, then runs the
    action. apply is always preceded by an implicit plan (its output is included). Returns a
    structured result; never raises for ordinary terraform failures."""
    ok, tmsg = toolchain_ok()
    if not ok:
        return {"status": "unavailable", "reason": "toolchain", "message": tmsg}

    if backend == "helm":   # self-hosted APIM on kind (helm_up)
        t = helm.tf_target(instance)
        if not t["ok"]:
            return {"status": "not_running", "instance": instance, "backend": backend, "message": t["message"]}
        version, project, url = t["version"], t["project"], t["server_url"]
    else:
        rec = apim._rec_for(instance)
        if rec is None or not (apim.is_up_running(instance) or apim.stack_running(rec.variant, instance)):
            return {"status": "not_running", "instance": instance,
                    "message": f"APIM instance '{instance}' isn't running — start it first (apim_up)."}
        version, project, url = rec.version, apim.project_for(rec.variant, instance), automation_url(instance)

    constraint = provider_constraint_for(version)
    if constraint is None:
        return {"status": "unavailable", "reason": "version", "instance": instance, "apim_version": version,
                "message": f"Automation API/Terraform isn't available on APIM {version} (floor is 4.9). "
                           "Use a newer stack for TF-driven config."}

    sdir = state_dir(project)
    _write_provider(sdir, url, constraint)

    staged = _stage_config(sdir, config_dir)
    if action in ("plan", "apply") and staged == 0:
        return {"status": "error", "reason": "no_config", "instance": instance,
                "message": "no .tf files found in config_dir — pass a directory of resource "
                           "definitions (the provider block is generated for you)."}

    warns = feature_gate_warnings(version, _staged_config_text(sdir))
    env = {**os.environ, "TF_PLUGIN_CACHE_DIR": str(plugin_cache_dir()), "TF_IN_AUTOMATION": "1"}
    bin_ = terraform_bin()

    def _tf(args, timeout):
        p = subprocess.run([bin_, *args], cwd=str(sdir), env=env,
                           capture_output=True, text=True, timeout=timeout)
        return p

    init = _tf(["init", "-input=false", "-no-color", "-upgrade"], 300)
    if init.returncode != 0:
        return {"status": "error", "phase": "init", "instance": instance,
                "provider": constraint, "warnings": warns or None,
                "output": (init.stdout + init.stderr)[-3000:]}

    if action == "plan":
        p = _tf(["plan", "-input=false", "-no-color"], 300)
    elif action == "apply":
        p = _tf(["apply", "-input=false", "-auto-approve", "-no-color"], 600)
    elif action == "destroy":
        p = _tf(["destroy", "-input=false", "-auto-approve", "-no-color"], 600)
    else:
        return {"status": "error", "message": f"unknown action '{action}'."}

    return {
        "status": "ok" if p.returncode == 0 else "error",
        "action": action,
        "instance": instance,
        "project": project,
        "apim_version": version,
        "provider": constraint,
        "server_url": url,
        "state_dir": str(sdir),
        "config_files_staged": staged,
        "warnings": warns or None,
        "returncode": p.returncode,
        "output": (p.stdout + p.stderr)[-6000:],
    }
