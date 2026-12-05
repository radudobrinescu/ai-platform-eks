"""LiteLLM scales out with its load, and its limits hold across replicas.

Measured on 2026-12-05 (Stockholm): one LiteLLM pod (one worker, 1 CPU)
proxies ~1,100 streamed tokens/s; Qwen4-35B-A3B served 7,815 tok/s at 64
users directly and 1,104 through LiteLLM. A worker is one async Python process
(one core), so a bigger pod does not help: LiteLLM's production guide is "one
Uvicorn worker per pod and scale by adding pods", with Redis "as soon as you
run more than one proxy instance" - the rpm/tpm/parallel-request counters live
in Redis (REDIS_* environment variables), else each replica counts on its own
and a team's rpmLimit / tpmLimit apply per replica.

- A HorizontalPodAutoscaler on CPU (metrics-server is an EKS add-on of every
  cluster; KEDA comes only with the llm-d tier), at least 2 replicas.
- The Deployment sets no replicas, so Argo CD does not reset the autoscaler's.
- A pod requests the one core its worker can use.
- A Redis for the counters only: no persistence, a memory cap, reachable from
  the LiteLLM pods only (team workloads must not reach the counters).
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "platform" / "services" / "litellm"


def docs() -> list[dict]:
    out = []
    for f in sorted(DIR.glob("*.yaml")):
        out += [d for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d]
    return out


def one(kind: str, name: str) -> dict:
    found = [d for d in docs() if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, (kind, name, len(found))
    return found[0]


def container(deploy: dict, name: str) -> dict:
    return next(c for c in deploy["spec"]["template"]["spec"]["containers"] if c["name"] == name)


class TestAutoscaling:
    def test_an_autoscaler_on_cpu_for_litellm(self):
        hpa = one("HorizontalPodAutoscaler", "litellm")
        assert hpa["apiVersion"] == "autoscaling/v2"
        assert hpa["spec"]["scaleTargetRef"] == {"apiVersion": "apps/v1", "kind": "Deployment", "name": "litellm"}
        assert hpa["spec"]["minReplicas"] >= 2                 # no single front door
        assert hpa["spec"]["maxReplicas"] >= 4 * hpa["spec"]["minReplicas"] // 2
        cpu = next(m for m in hpa["spec"]["metrics"] if m["type"] == "Resource")
        assert cpu["resource"]["name"] == "cpu" and 50 <= cpu["resource"]["target"]["averageUtilization"] <= 80

    def test_scale_down_waits_for_long_streams(self):
        hpa = one("HorizontalPodAutoscaler", "litellm")
        assert hpa["spec"]["behavior"]["scaleDown"]["stabilizationWindowSeconds"] >= 900

    def test_the_deployment_leaves_the_replica_count_to_the_autoscaler(self):
        assert "replicas" not in one("Deployment", "litellm")["spec"]

    def test_a_pod_requests_the_core_its_worker_uses(self):
        res = container(one("Deployment", "litellm"), "litellm")["resources"]
        assert res["requests"]["cpu"] in ("1", 1, "1000m")

    def test_a_disruption_budget_still_keeps_one_serving(self):
        pdb = one("PodDisruptionBudget", "litellm")
        assert pdb["spec"].get("maxUnavailable") == 1 or pdb["spec"].get("minAvailable") == 1


class TestSharedLimits:
    def test_litellm_counts_in_redis(self):
        env = {e["name"]: e.get("value") for e in container(one("Deployment", "litellm"), "litellm")["env"]}
        assert env["REDIS_HOST"] == "litellm-redis" and env["REDIS_PORT"] == "6379"

    def test_redis_holds_counters_only(self):
        redis = one("Deployment", "litellm-redis")
        c = container(redis, "redis")
        image = c["image"]
        assert image.startswith("redis:") and ":latest" not in image and image.count(":") == 1
        args = " ".join(c.get("args", []) + c.get("command", []))
        assert '--save ""' in args or "--save ''" in args or "--save" in c.get("args", [])
        assert "--appendonly no" in args and "--maxmemory" in args
        assert c["resources"]["limits"]["memory"]
        sc = c["securityContext"]
        assert sc["allowPrivilegeEscalation"] is False and sc["readOnlyRootFilesystem"] is True

    def test_redis_has_a_service(self):
        svc = one("Service", "litellm-redis")
        assert [p["port"] for p in svc["spec"]["ports"]] == [6379]
        assert svc["spec"]["selector"] == {"app": "litellm-redis"}

    def test_only_litellm_reaches_redis(self):
        np = one("NetworkPolicy", "litellm-redis")
        assert np["spec"]["podSelector"] == {"matchLabels": {"app": "litellm-redis"}}
        assert np["spec"]["policyTypes"] == ["Ingress"]
        (rule,) = np["spec"]["ingress"]
        assert rule["from"] == [{"podSelector": {"matchLabels": {"app": "litellm"}}}]
        assert rule["ports"] == [{"protocol": "TCP", "port": 6379}]


class TestUnderLoad:
    """Found live (2026-12-05, 128 users, 2,048 requests): a saturated worker
    answers /health/liveliness after more than the probes' 1 s, so the kubelet
    restarted busy pods and the Service dropped them (ready 4 -> 2 while 5 were
    wanted; 138 streams reset). A busy pod is not a dead one."""

    def probes(self):
        return container(one("Deployment", "litellm"), "litellm")

    def test_probes_wait_for_a_busy_worker(self):
        c = self.probes()
        for probe in ("readinessProbe", "livenessProbe"):
            assert c[probe]["timeoutSeconds"] >= 5, probe

    def test_only_a_stuck_pod_is_restarted(self):
        live = self.probes()["livenessProbe"]
        assert live["failureThreshold"] * live["periodSeconds"] >= 90

    def test_start_up_has_its_own_probe(self):
        start = self.probes()["startupProbe"]
        assert start["failureThreshold"] * start["periodSeconds"] >= 300   # database migration at start

    def test_the_autoscaler_adds_pods_before_they_saturate(self):
        hpa = one("HorizontalPodAutoscaler", "litellm")
        cpu = next(m for m in hpa["spec"]["metrics"] if m["type"] == "Resource")
        assert cpu["resource"]["target"]["averageUtilization"] <= 60

    def test_streams_finish_when_a_pod_is_removed(self):
        spec = one("Deployment", "litellm")["spec"]["template"]["spec"]
        assert spec["terminationGracePeriodSeconds"] >= 900
        assert self.probes()["lifecycle"]["preStop"]["sleep"]["seconds"] >= 5
