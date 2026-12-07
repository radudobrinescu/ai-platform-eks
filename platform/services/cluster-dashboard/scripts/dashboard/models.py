"""Models as the UI shows them (self-hosted and Bedrock), Argo CD, cost
views and links. The other records are in focused modules (endpoints, pods,
nodes, diagnostics, autoscaling, quantities); their names are re-exported
here, so `dashboard.models.<name>` keeps working.

Inputs are Kubernetes objects in their API shape (the watch caches keep that
shape, minus fields the dashboard never reads), so these functions behave the
same on a live list and on a recorded fixture.
"""
from __future__ import annotations

from dashboard.autoscaling import attach_scale, autoscaling_status, quantile_map  # noqa: F401
from dashboard.cost import model_cost, tok_per_dollar
from dashboard.diagnostics import (PROVISION_HINTS, active_provisioning, claim_pool, deploy_diagnostics, event_record, events_of_kind,  # noqa: F401
                                   log_container, log_tail_targets, provisioning_warnings)
from dashboard.endpoints import (SERVING_KINDS, SETTLED, WAKE_MARGIN_SEC, endpoint_records, gpu_label,  # noqa: F401
                                 model_status, normalize_endpoint, waking_from_zero)
from dashboard.nodes import (CAPACITY_TYPE_KEY, GPU_RESOURCE, INSTANCE_FAMILY_KEY, LAUNCH_STAGES,  # noqa: F401
                             POOL_LABEL, apply_usage, enrich_nodes, gpu_records, gpu_summary, node_records,
                             nodeclaim_records, nodepool_records)
from dashboard.pods import deploy_pod, owned_by, owning_model, pod_records  # noqa: F401
from dashboard.quantities import _int_or, cpu_m, mem_mi, quantity  # noqa: F401
from pha.loading import epoch


EMPTY_LITELLM = {"perModel": {}, "teams": [], "trend": [], "health": {}, "byTeam": [], "byUser": []}


def bedrock_from_config(config: dict | None) -> list[dict]:
    """Static Bedrock models in a parsed litellm-config `config.yaml`."""
    out = []
    for m in (config or {}).get("model_list") or []:
        mdl = str((m.get("litellm_params") or {}).get("model", ""))
        if mdl.startswith("bedrock/"):
            out.append({"name": m.get("model_name", ""), "model": mdl})
    return out


def bedrock_from_crs(items: list[dict]) -> list[dict]:
    """Bedrock models enrolled as BedrockModel CRs (alias = spec.modelName or the name)."""
    out = []
    for item in items:
        spec = item.get("spec") or {}
        name = spec.get("modelName") or (item.get("metadata") or {}).get("name", "")
        if name:
            out.append({"name": name, "model": str(spec.get("model", ""))})
    return out


def merge_bedrock(static: list[dict], crs: list[dict]) -> list[dict]:
    """Static entries plus CRs, de-duplicated by name; a CR wins."""
    merged = {m["name"]: m for m in static if m.get("name")}
    for m in crs:
        merged[m["name"]] = m
    return list(merged.values())


def group_record(ep: dict, pods: list[dict]) -> dict:
    """A multi-node model's group as the UI shows it: nodes per group, EFA
    devices per node (0 = NCCL over TCP), how many of its pods are ready, and
    its pods (`members`) in group order, leader first; `node` is "" for a pod
    still waiting for its node."""
    members = sorted(
        ({"pod": p["name"], "node": p.get("node", ""), "index": p["group"]["index"],
          "worker": p["group"]["worker"], "ready": p.get("ready", False)}
         for p in pods if p.get("group") and p.get("namespace") == "inference"
         and owned_by(ep["name"], p)),
        key=lambda m: (m["index"], m["worker"]))
    return {"nodes": ep["nodes"], "efaPerNode": ep.get("efaPerNode") or 0,
            "ready": sum(1 for m in members if m["ready"]), "members": members}


def build_models(endpoints: list[dict], bedrock: list[dict], litellm: dict,
                 pods: list[dict], nodes: list[dict], now: float | None = None) -> list[dict]:
    """One record per served model (self-hosted and Bedrock) with traffic,
    cost and tokens per dollar, busiest first. `now` (seconds since the epoch)
    tells a model waking from zero from one that is stuck."""
    by_node = {n["name"]: n for n in nodes}
    models = []
    for ep in endpoints:
        models.append({
            "name": ep["name"], "model": ep["model"], "tier": ep["mode"],
            "status": model_status(ep, pods, now),
            "gpu": gpu_label(ep),
            "replicas": ep.get("replicas"), "availableReplicas": ep.get("availableReplicas"),
            "router": ep.get("routerHealth", ""), "costHr": model_cost(ep["name"], pods, by_node),
            "reconcileError": ep.get("reconcileError", ""),
            "prefillReplicas": ep.get("prefillReplicas"), "decodeReplicas": ep.get("decodeReplicas"),
            "created": ep.get("created"),
            **({"group": group_record(ep, pods)} if ep.get("nodes") else {})})
    for b in bedrock:
        models.append({"name": b["name"], "model": b["model"], "tier": "bedrock",
                       "status": "running", "gpu": "—", "replicas": None, "availableReplicas": None,
                       "router": "", "costHr": 0.0, "created": None})
    per_model = litellm.get("perModel", {})
    health = litellm.get("health", {})
    for m in models:
        pm = per_model.get(m["name"])
        m["rpm"] = pm["rpm"] if pm else 0
        m["p50"] = pm["p50"] if pm else None
        m["p95"] = pm["p95"] if pm else None
        m["tps"] = pm["tps"] if pm else 0            # generated tokens/s
        m["inTps"] = pm.get("inTps", 0) if pm else 0  # input tokens/s
        m["ttftP50"] = pm.get("ttftP50") if pm else None
        m["ttftP95"] = pm.get("ttftP95") if pm else None
        m["errPct"] = pm["errPct"] if pm else 0
        if pm and m["tier"] == "bedrock":
            m["costHr"] = round(pm["spendHr"], 2)
        h = health.get(m["name"])
        m["health"] = h["status"] if h else ""
        m["tokPerDollar"] = tok_per_dollar(m.get("tps"), m.get("costHr"))
    models.sort(key=lambda x: (-(x.get("rpm") or 0), x["name"]))
    return models


def argocd_records(items: list[dict]) -> list[dict]:
    """Name, sync and health of each Argo CD Application ("?" for a status
    Argo CD has not reported yet), when the health last changed
    (`healthSince`, epoch s) and the last sync operation (`opPhase`,
    `opStartedAt`, `opMessage`); None when not reported."""
    def reported(app: dict, field: str) -> str:
        return ((app.get("status") or {}).get(field) or {}).get("status") or "?"

    out = []
    for a in items:
        st = a.get("status") or {}
        op = st.get("operationState") or {}
        out.append({"name": a["metadata"]["name"], "sync": reported(a, "sync"), "health": reported(a, "health"),
                    "healthSince": epoch((st.get("health") or {}).get("lastTransitionTime")),
                    "opPhase": op.get("phase"), "opStartedAt": epoch(op.get("startedAt")),
                    "opMessage": " ".join((op.get("message") or "").split())[:300] or None})
    return out


def cost_ext(models: list[dict], litellm: dict) -> dict:
    """Cost views: by model, team, user, 14-day trend, tokens-per-dollar ranking.
    Models with a cost basis but no throughput rank last (idle but billing)."""
    by_model = sorted([[m["name"], m["costHr"], m["tier"]] for m in models if m["costHr"] > 0],
                      key=lambda x: -x[1])
    by_eff = sorted([[m["name"], m["tokPerDollar"], m["tier"]] for m in models
                     if m.get("tokPerDollar") is not None], key=lambda x: -x[1])
    return {"byModel": by_model, "byTeam": litellm.get("byTeam", []), "trend": litellm.get("trend", []),
            "byUser": litellm.get("byUser", []), "byEfficiency": by_eff}


def build_links(alb_host: str, webui: str, litellm: str, langfuse: str, argocd: str) -> list[dict]:
    """Quick links: public edge URLs when set, else the internal ALB host and
    port (in-VPC and tunnel access); a link with no URL is omitted."""
    def alb(port: int) -> str:
        return f"http://{alb_host}:{port}" if alb_host else ""

    webui, litellm, langfuse = webui or alb(8080), litellm or alb(4000), langfuse or alb(3000)
    links = []
    if webui:
        links.append({"label": "Open WebUI", "url": webui, "desc": "Chat with models", "icon": "💬"})
    if litellm:
        links.append({"label": "LiteLLM Admin", "url": litellm.rstrip("/") + "/ui/",
                      "desc": "API gateway + keys + usage", "icon": "🔑"})
    if langfuse:
        links.append({"label": "Langfuse", "url": langfuse, "desc": "Traces, evals, cost", "icon": "📊"})
    if argocd:
        links.append({"label": "ArgoCD", "url": argocd, "desc": "GitOps sync status", "icon": "🚢"})
    return links
