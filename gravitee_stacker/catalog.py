"""What gravitee-stacker can deploy, and with which features — one catalog, built from the code.

Used three ways so a client model never has to guess (or hand-roll something that exists):
  * the MCP server ``instructions`` (sent to every client at connect time) — ``instructions_text()``;
  * the ``stacker_capabilities`` tool — ``catalog()``, the full structured map incl. custom overlays;
  * CI — a check that every built-in feature and deployment type is described here and in README.

Feature names/descriptions come from each product module's ``FEATURES`` / ``FEATURE_INFO``;
deployment types are listed below. Add a new feature or deploy path there, and it shows up
everywhere.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import am, apim, gamma

# (id, what it is, when to use it, entry tools, notes)
DEPLOYMENT_TYPES = [
    {
        "id": "apim-compose",
        "what": "Self-hosted APIM on Docker Compose (gateway, management API, console, portal, Mongo, ES).",
        "use_for": "Most APIM repros: config, policies, plugins, versions. Fastest path; needs only Docker.",
        "start": 'apim_up(version=…, features=[…])  →  apim_wait',
        "variants": {"default": "OSS base", "kafka": "native-Kafka gateway + KRaft broker (EE license, single instance)"},
        "product": "apim",
    },
    {
        "id": "am-compose",
        "what": "Self-hosted Access Management on Docker Compose (gateway, management API, console, Mongo, nginx).",
        "use_for": "AM repros: domains, IdPs, flows, MFA, OAuth/OIDC.",
        "start": "am_up(version=…, features=[…])  →  am_wait",
        "product": "am",
    },
    {
        "id": "gamma-compose",
        "what": "The public Gravitee Gamma platform (Agent / Authorization / Event / Edge Management on APIM).",
        "use_for": "Gamma features: AI agents, MCP servers, AuthZ, event management.",
        "start": "gamma_up(version=…, features=[…])  →  gamma_wait",
        "product": "gamma",
    },
    {
        "id": "quick-setup",
        "what": "Any official APIM docker/quick-setup/* config (keycloak, postgresql, opensearch, …) as shipped upstream.",
        "use_for": "Reproducing a customer who followed a specific upstream quick-setup. Prefer apim_up features to MIX capabilities.",
        "start": "quicksetup_list(version) → quicksetup_up(name)",
        "product": "apim",
    },
    {
        "id": "apim-helm-kind",
        "what": "Self-hosted APIM on a local kind cluster with the official graviteeio/apim Helm chart.",
        "use_for": "Kubernetes/Helm customers and testing THEIR values.yaml (values_file is layered on top).",
        "start": 'helm_up(version=…, values_file=…)  →  helm_wait',
        "product": "apim",
    },
    {
        "id": "am-helm-kind",
        "what": "Access Management on kind with the official graviteeio/am Helm chart (AM 4.0+).",
        "use_for": "AM customers on Kubernetes/Helm; testing their AM values.",
        "start": 'helm_up(product="am", version=…, values_file=…)  →  helm_wait(product="am")',
        "product": "am",
    },
    {
        "id": "classic-hybrid",
        "what": "Classic hybrid: a data-plane gateway pulling config over HTTP from a bridge server. No Cloud needed.",
        "use_for": "Classic Cloud / bridge customers (gateway ↔ bridge sync, management.type=http).",
        "start": 'apim_up(features=["bridge"])  (EE license)',
        "product": "apim",
    },
    {
        "id": "nextgen-cloud-hybrid",
        "what": "A Next-Gen Cloud HYBRID gateway on kind, connected to the USER'S OWN Gravitee Cloud.",
        "use_for": "The user's standing Cloud data plane + Cloud-connection issues (token, sync, reporting). Long-lived: "
                   "not part of 'down all stacks'. Needs the user's Cloud gateway token + license; default port 7082.",
        "start": 'hybrid_up(cloud_gateway="<name>")  →  hybrid_wait',
        "product": "apim",
    },
]

WORKFLOWS = {
    "lifecycle": "apim_down / am_down / gamma_down / quicksetup_down / helm_down stop a stack (data kept; volumes=True "
                 "wipes it) — hybrid_down needs confirm=True. helm_upgrade re-applies values or changes version on kind. "
                 "apim_latest_version / am_latest_version resolve the newest release.",
    "coexist": "Run several stacks at once: pass instance='<name>' (ports shift +20000/+40000). Ask the user before "
               "choosing coexist over stopping a conflicting stack — stack_preflight returns that choice. Compose and "
               "kind stacks share host ports; a port_conflict reply names the holder and how to free it (stop_with) — "
               "down_conflicting only stops compose stacks.",
    "plugins": "apim_plugin_search / _info (built-for version) / _bundled / _add / _remove / _list — add catalog plugins to a running APIM.",
    "config": "apim_config / am_config / gamma_config — see and edit the rendered gravitee_* overrides on a running stack "
              "(compose snapshot written on every up; config_status inventories the files).",
    "terraform": "apim_tf_plan / _apply / _destroy / _seed — declarative config via the Automation API "
                 "(compose or backend='helm'); seed packs give ready-made content.",
    "licenses": "apim_license / gamma_license — show entitlements on a running stack. License file: ~/.gravitee/license.key.",
    "alert-engine": "apim_alert_engine_fix, ae_log_level, ae_trigger_dump — for stacks with the alert-engine feature.",
    "health": "doctor (tooling), stack_preflight (ports/version before launch), `*_status` / `*_list` / `*_logs`.",
}

RULES = [
    "Before adding ANY extra service, container or overlay yourself (mail capture, Prometheus, Redis, alerting, "
    "bridge/hybrid, …), check the built-in features below or call stacker_capabilities — use the feature instead.",
    "If something genuinely isn't built in, author a custom overlay in ~/.gravitee/stacker-features/ "
    "(<product>-feature-<name>.yml) and pass its <name> in features — never edit the installed package.",
    "Confirm version (and variant) with the user before launching; don't pick coexist vs. stopping a stack for them.",
    "The Cloud hybrid gateway (hybrid_*) is LONG-LIVED: 'down all stacks' / 'clean up' never includes it. Stop it "
    "only when the user explicitly asks, or to free its port for a new hybrid gateway (hybrid_down(confirm=True)).",
]


def _features(module, default: tuple = ()) -> dict:
    ports = getattr(module, "_FEATURE_PORTS", {})
    lic = set(getattr(module, "FEATURES_REQUIRING_LICENSE", ()))
    out = {}
    for name in module.FEATURES:
        out[name] = {
            "description": module.FEATURE_INFO[name],
            "host_ports": [p for _var, p in ports.get(name, [])] or None,
            "requires_license": name in lic or None,
            "on_by_default": name in default or None,
        }
        out[name] = {k: v for k, v in out[name].items() if v is not None}
    return out


def built_in_features() -> dict:
    return {
        "apim": _features(apim, getattr(apim, "DEFAULT_FEATURES", ())),
        "am": _features(am),
        "gamma": _features(gamma),
    }


def _header(path: Path) -> str:
    try:
        for line in path.read_text(errors="replace").splitlines()[:6]:
            line = line.strip()
            if line.startswith("#"):
                return line.lstrip("# ").strip()[:160]
    except OSError:
        pass
    return ""


_TICKET = re.compile(r"(^(zd|kb)\d)|\d{4,}")
_TICKET_WORDS = re.compile(r"\b(ZD[- ]?\d+|ticket|repro)\b", re.I)


def _is_ticket_repro(name: str, header: str) -> bool:
    """Ticket-specific overlays (e.g. zd12345, kb12, gw98765, or a header citing a ZD ticket) are listed by
    name only; the rest (otel, mtls, jemalloc, …) are general-purpose and described."""
    return bool(_TICKET.search(name) or _TICKET_WORDS.search(header))


def custom_overlays() -> dict:
    """User overlays in the features dir: general-purpose ones with their header line, and
    ticket-specific repros by name only."""
    d = apim.features_dir()
    out = {"dir": str(d), "reusable": {}, "ticket_repros": {}}
    if not d.is_dir():
        return out
    for prod in ("apim", "am", "gamma"):
        reusable, repros = {}, []
        for f in sorted(d.glob(f"{prod}-feature-*.yml")):
            name = f.stem[len(f"{prod}-feature-"):]
            if name in getattr({"apim": apim, "am": am, "gamma": gamma}[prod], "FEATURES", ()):
                reusable[name] = "(shadows the built-in) " + _header(f)
                continue
            h = _header(f)
            if _is_ticket_repro(name, h):
                repros.append(name)
            else:
                reusable[name] = h.split(":", 1)[-1].strip() if h.lower().startswith("feature overlay") and ":" in h else h
        if reusable:
            out["reusable"][prod] = reusable
        if repros:
            out["ticket_repros"][prod] = repros
    return out


def catalog(product: str = "") -> dict:
    p = (product or "").strip().lower()
    feats = built_in_features()
    custom = custom_overlays()
    if p in feats:
        feats = {p: feats[p]}
        custom = {**custom, "reusable": {p: custom["reusable"].get(p, {})},
                  "ticket_repros": {p: custom["ticket_repros"].get(p, [])}}
    deploy = [t for t in DEPLOYMENT_TYPES if not p or t["product"] == p]
    return {
        "deployment_types": deploy,
        "built_in_features": feats,
        "custom_overlays": custom,
        "how_to_use_features": "Pass names in the up tool's `features` list, e.g. apim_up(features=['mailpit','prometheus']). "
                               "Built-ins and custom overlays combine freely; '-name' opts out of a default.",
        "workflows": WORKFLOWS,
        "rules": RULES,
    }


def tools_not_described(tool_names) -> list[str]:
    """Tools the instructions never mention, by name or by family shorthand ('apim_plugin_search / _info',
    '`*_status`'). CI fails on any — a tool a client isn't told about is a tool it won't use."""
    text = instructions_text()
    out = []
    for name in tool_names:
        prefix, _, suffix = name.rpartition("_")
        if (re.search(rf"\b{re.escape(name)}\b", text)
                or re.search(rf"\b{re.escape(prefix)}_\w+ /[^\n]*\b_{re.escape(suffix)}\b", text)
                or re.search(rf"\*_{re.escape(suffix)}\b", text)):
            continue
        out.append(name)
    return sorted(out)


def instructions_text() -> str:
    """Compact capability map sent as the MCP server instructions."""
    lines = ["gravitee-stacker stands up local Gravitee stacks for support repros. Deployment types:"]
    for t in DEPLOYMENT_TYPES:
        lines.append(f"- {t['id']}: {t['what']} Start: {t['start']}")
    lines.append("Built-in features (pass in the up tool's `features` list):")
    for prod, feats in built_in_features().items():
        lines.append(f"- {prod}: " + " | ".join(f"{n}: {i['description'].rstrip('.')}" for n, i in feats.items()))
    lines.append("Also: " + " | ".join(f"{k}: {v if k == 'lifecycle' else v.split(' — ')[0]}" for k, v in WORKFLOWS.items()))
    lines.append("Rules:")
    lines += [f"- {r}" for r in RULES]
    lines.append("Call stacker_capabilities for the full catalog, including the user's custom overlays.")
    return "\n".join(lines)


README_START = "<!-- catalog:start (generated from gravitee_stacker/catalog.py — run `python -m gravitee_stacker.catalog --write-readme`) -->"
README_END = "<!-- catalog:end -->"


def readme_markdown() -> str:
    """The README's "At a glance" block. CI fails if README.md doesn't match this."""
    out = ["## At a glance", "",
           "**Deployment types** — what stacker can stand up:", "",
           "| Type | What | Use it for | Start with |", "|---|---|---|---|"]
    for t in DEPLOYMENT_TYPES:
        out.append(f"| `{t['id']}` | {t['what']} | {t['use_for']} | `{t['start']}` |")
    out += ["", "**Built-in features** — pass them in the up tool's `features` list "
            "(e.g. `apim_up(features=[\"mailpit\", \"prometheus\"])`); they combine freely:", "",
            "| Product | Feature | What it adds | Host port | Notes |", "|---|---|---|---|---|"]
    for prod, feats in built_in_features().items():
        for name, i in feats.items():
            notes = ", ".join(x for x in ("EE license" if i.get("requires_license") else "",
                                          "on by default" if i.get("on_by_default") else "") if x)
            ports = ", ".join(str(p) for p in i.get("host_ports") or []) or "—"
            out.append(f"| {prod} | `{name}` | {i['description']} | {ports} | {notes or '—'} |")
    out += ["", "**Workflows** on a running stack:", ""]
    out += [f"- **{k}** — {v}" for k, v in WORKFLOWS.items()]
    out += ["", "**Custom features:** anything not built in goes in `~/.gravitee/stacker-features/"
            "<product>-feature-<name>.yml` and is passed by `<name>` like a built-in (it survives upgrades "
            "and never ships with the tool).", "",
            "**How an assistant finds all this:** the server sends this map as its MCP *instructions* at "
            "connect time, and the `stacker_capabilities` tool returns the full catalog — including your "
            "own custom overlays — so a client uses a feature instead of hand-rolling, say, a mail server."]
    return "\n".join(out)


def sync_readme(path: Path, write: bool = False) -> bool:
    """True if README's generated block is current. write=True rewrites it in place."""
    text = path.read_text()
    if README_START not in text or README_END not in text:
        raise SystemExit(f"{path}: catalog markers not found")
    head, rest = text.split(README_START, 1)
    _old, tail = rest.split(README_END, 1)
    new = f"{head}{README_START}\n{readme_markdown()}\n{README_END}{tail}"
    if write and new != text:
        path.write_text(new)
    return new == text


if __name__ == "__main__":  # python -m gravitee_stacker.catalog [--write-readme] [--check-readme]
    import sys
    readme = Path(__file__).resolve().parent.parent / "README.md"
    if "--write-readme" in sys.argv:
        sync_readme(readme, write=True)
        print(f"wrote catalog block into {readme}")
    elif "--check-readme" in sys.argv:
        ok = sync_readme(readme)
        print("README catalog block is current" if ok else "README catalog block is STALE — run --write-readme")
        sys.exit(0 if ok else 1)
    else:
        print(instructions_text())
