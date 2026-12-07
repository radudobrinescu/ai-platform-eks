"""Nodes, Karpenter NodePools and NodeClaims, and per-node GPU records."""
from __future__ import annotations

from dashboard.pods import owned_by
from dashboard.quantities import _int_or, cpu_m, mem_mi


def node_records(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """(Ready nodes as dashboard records, node alerts).

    NotReady and resource-pressure conditions become alerts, except on nodes
    Karpenter is removing (deletionTimestamp or the `karpenter.sh/disrupted`
    taint): those go NotReady by design during scale-down. NotReady nodes are
    not listed as nodes."""
    nodes, alerts = [], []
    for n in items:
        meta = n.get("metadata", {}) or {}
        labels = meta.get("labels", {}) or {}
        name = meta["name"]
        terminating = bool(meta.get("deletionTimestamp")) or any(
            t.get("key") == "karpenter.sh/disrupted"
            for t in ((n.get("spec", {}) or {}).get("taints") or []))
        conditions = (n.get("status", {}) or {}).get("conditions", []) or []
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        if not terminating:
            for c in conditions:
                if c.get("type") in ("MemoryPressure", "DiskPressure", "PIDPressure") and c.get("status") == "True":
                    alerts.append({"node": name, "issue": c["type"], "sev": "warn"})
        if not ready:
            if not terminating:
                alerts.append({"node": name, "issue": "NotReady", "sev": "warn"})
            continue
        alloc = (n.get("status", {}) or {}).get("allocatable", {}) or {}
        zone = labels.get("topology.kubernetes.io/zone", "")
        nodes.append({
            "name": name,
            "instance": labels.get("node.kubernetes.io/instance-type", "unknown"),
            "pool": labels.get("karpenter.sh/nodepool", "__mng__"),
            "zone": zone,
            "region": labels.get("topology.kubernetes.io/region", zone[:-1] if zone else ""),
            "capacity": labels.get("karpenter.sh/capacity-type",
                                   labels.get("eks.amazonaws.com/capacityType", "on-demand")),
            "gpu": int(alloc.get("nvidia.com/gpu", "0")),
            "gpuProduct": labels.get("nvidia.com/gpu.product", "").replace("-", " "),
            "cpuAllocM": cpu_m(alloc.get("cpu", "0")),
            "memAllocMi": mem_mi(alloc.get("memory", "0")),
            "created": meta.get("creationTimestamp", ""),
        })
    return nodes, alerts


def apply_usage(nodes: list[dict], usage_items: list[dict] | None) -> None:
    """Attach metrics.k8s.io usage; None when metrics-server has no data."""
    usage = {}
    for it in usage_items or []:
        u = it.get("usage", {}) or {}
        usage[(it.get("metadata", {}) or {}).get("name", "")] = {
            "cpuUsedM": cpu_m(u.get("cpu", "0")), "memUsedMi": mem_mi(u.get("memory", "0"))}
    for n in nodes:
        n["cpuUsedM"] = usage.get(n["name"], {}).get("cpuUsedM")
        n["memUsedMi"] = usage.get(n["name"], {}).get("memUsedMi")


GPU_RESOURCE = "nvidia.com/gpu"


POOL_LABEL = "karpenter.sh/nodepool"


CAPACITY_TYPE_KEY = "karpenter.sh/capacity-type"


INSTANCE_FAMILY_KEY = "karpenter.k8s.aws/instance-family"


LAUNCH_STAGES = ("Launched", "Registered", "Initialized")


def _requirement_values(requirements: list[dict], key: str, operator: str) -> list[str]:
    return sorted({v for r in requirements if r.get("key") == key and r.get("operator") == operator
                   for v in r.get("values") or []})


def nodepool_records(items: list[dict]) -> list[dict]:
    """Karpenter NodePools as the Infrastructure view shows them, including
    pools that have no node right now: the GPU limit, how much of it is started,
    what the pool may buy, and the instance families it refuses."""
    out = []
    for pool in items:
        spec, status = pool.get("spec") or {}, pool.get("status") or {}
        template = spec.get("template") or {}
        tspec = template.get("spec") or {}
        requirements = tspec.get("requirements") or []
        used = status.get("resources") or {}
        out.append({
            "name": (pool.get("metadata") or {}).get("name", ""),
            "isGpu": any(t.get("key") == GPU_RESOURCE for t in tspec.get("taints") or []),
            "gpuLimit": _int_or((spec.get("limits") or {}).get(GPU_RESOURCE), None),
            "gpuStarted": _int_or(used.get(GPU_RESOURCE), 0),
            "nodes": _int_or(used.get("nodes"), 0),
            "capacityTypes": _requirement_values(requirements, CAPACITY_TYPE_KEY, "In"),
            "excludedFamilies": _requirement_values(requirements, INSTANCE_FAMILY_KEY, "NotIn"),
            "workload": ((template.get("metadata") or {}).get("labels") or {}).get("workload-type", ""),
        })
    return sorted(out, key=lambda p: p["name"])


def nodeclaim_records(items: list[dict]) -> list[dict]:
    """Karpenter NodeClaims with how far each got (launched, registered,
    initialized) and what it waits for. A claim that registered and never
    initializes is a node that joined without what it was started for (a GPU
    that is not reported): Karpenter does not replace it by itself."""
    out = []
    for claim in items:
        meta, status = claim.get("metadata") or {}, claim.get("status") or {}
        labels = meta.get("labels") or {}
        conditions = {c.get("type"): c for c in status.get("conditions") or []}
        done = {stage: (conditions.get(stage) or {}).get("status") == "True" for stage in LAUNCH_STAGES}
        waiting = next((stage for stage in LAUNCH_STAGES if stage in conditions and not done[stage]), "")
        blocker = conditions.get(waiting) or {}
        out.append({
            "name": meta.get("name", ""),
            "pool": labels.get(POOL_LABEL, ""),
            "instance": labels.get("node.kubernetes.io/instance-type", ""),
            "zone": labels.get("topology.kubernetes.io/zone", ""),
            "capacity": labels.get(CAPACITY_TYPE_KEY, ""),
            "created": meta.get("creationTimestamp", ""),
            "node": status.get("nodeName", ""),
            "ready": (conditions.get("Ready") or {}).get("status") == "True",
            "drifted": (conditions.get("Drifted") or {}).get("status") == "True",
            "deleting": bool(meta.get("deletionTimestamp")),
            "launched": done["Launched"], "registered": done["Registered"], "initialized": done["Initialized"],
            "waitingOn": waiting,
            "message": (blocker.get("message") or blocker.get("reason") or "")[:240],
        })
    return sorted(out, key=lambda c: c["name"])


def gpu_records(nodes: list[dict], pods: list[dict], endpoints: list[dict], util: dict) -> list[dict]:
    """Per GPU node: utilization and memory per GPU, and the model it serves."""
    out = []
    for n in nodes:
        if n.get("gpu", 0) <= 0:
            continue
        host = n["name"].split(".")[0]
        e = util.get(host) or util.get(n["name"]) or {}
        model = next((ep["name"] for ep in endpoints for p in pods
                      if p.get("node") == n["name"] and p.get("gpu", 0) > 0
                      and owned_by(ep["name"], p)), None)
        out.append({"node": host, "instance": n["instance"],
                    "util": e.get("util") or [0] * n["gpu"],
                    "mem": e.get("mem") or [None] * n["gpu"], "model": model})
    return out
