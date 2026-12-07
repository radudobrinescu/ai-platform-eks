"""Pods as dashboard records, and which pod the diagnostics show for a model."""
from __future__ import annotations

from dashboard.k8s import LWS_GROUP_LABEL, LWS_WORKER_LABEL
from dashboard.quantities import _int_or, cpu_m, mem_mi


def _group_fields(p: dict) -> dict:
    """For a multi-node model's pod (a LeaderWorkerSet's), its place in the
    group, `group` {index, worker} (worker 0 = the leader), and `ready` (every
    container ready). Nothing for other pods, so their records are unchanged."""
    labels = (p.get("metadata", {}) or {}).get("labels", {}) or {}
    if LWS_GROUP_LABEL not in labels:
        return {}
    cstats = (p.get("status", {}) or {}).get("containerStatuses", []) or []
    return {"group": {"index": _int_or(labels.get(LWS_GROUP_LABEL), 0),
                      "worker": _int_or(labels.get(LWS_WORKER_LABEL), 0)},
            "ready": bool(cstats) and all(c.get("ready") for c in cstats)}


def pod_records(items: list[dict]) -> list[dict]:
    """Running and Pending pods with their summed requests."""
    out = []
    for p in items:
        phase = (p.get("status", {}) or {}).get("phase", "")
        if phase not in ("Running", "Pending"):
            continue
        reqs = [(c.get("resources", {}) or {}).get("requests", {}) or {}
                for c in (p.get("spec", {}) or {}).get("containers", []) or []]
        out.append({
            **_group_fields(p),
            "name": p["metadata"]["name"],
            "namespace": p["metadata"]["namespace"],
            "node": (p.get("spec", {}) or {}).get("nodeName", ""),
            "phase": phase,
            "gpu": sum(int(r.get("nvidia.com/gpu", "0") or 0) for r in reqs),
            "cpuReqM": sum(cpu_m(r.get("cpu", "0")) for r in reqs),
            "memReqMi": sum(mem_mi(r.get("memory", "0")) for r in reqs),
            "created": p["metadata"].get("creationTimestamp", ""),
        })
    return out


def deploy_pod(name: str, pods: list[dict]) -> dict | None:
    """The pod the diagnostics show for self-hosted model `name`: its newest
    GPU pod, else its newest pod; for a multi-node model, a pod of its group
    still waiting for a node, else the group's leader. The transient LiteLLM
    register Job pod is never it."""
    cand = [p for p in pods if p.get("namespace") == "inference"
            and p["name"].startswith(name + "-") and "-register" not in p["name"]]
    group = [p for p in cand if p.get("group")]
    if group:
        # A multi-node model: a pod still waiting for its node (the capacity
        # warning is its own), else the leader, whose log shows the load.
        return max(group, key=lambda p: (p.get("phase") == "Pending", p["group"]["worker"] == 0,
                                         p.get("created", "")))
    return max(cand, key=lambda p: ((p.get("gpu", 0) or 0) > 0, p.get("created", "")), default=None)
