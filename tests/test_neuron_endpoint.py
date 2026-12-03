"""NeuronEndpoint: a model served by vLLM on AWS Trainium.

- The kind (platform/config/kro/neuron-endpoint.yaml): one Deployment whose pod
  takes a whole Trainium node (all its aws.amazon.com/neuron devices) on the
  `neuron` Karpenter pool, runs the vLLM Neuron image, and has 100 minutes to
  compile its graphs before it must be Ready.
- The platform knows it as it knows the other serving kinds: Argo CD may create
  it, LiteLLM registers it, the dashboard and the health agent see it.
- new-model --tier neuron emits it only for a checkpoint the vLLM Neuron plugin
  validates, on an instance the region offers and Karpenter can launch.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from recommend_instance import cli, neuron

ROOT = Path(__file__).resolve().parents[1]
RGD = ROOT / "platform/config/kro/neuron-endpoint.yaml"
POOL = ROOT / "terraform/30.eks/30.cluster/karpenter/neuron.yaml"


def _rgd() -> dict:
    return yaml.safe_load(RGD.read_text(encoding="utf-8"))


def _resource(rgd: dict, rid: str) -> dict:
    return next(r for r in rgd["spec"]["resources"] if r["id"] == rid)


def _pod(rgd: dict) -> dict:
    return _resource(rgd, "neurondeployment")["template"]["spec"]["template"]["spec"]


def _vllm(pod: dict) -> dict:
    return next(c for c in pod["containers"] if c["name"] == "vllm")


class TestKind:
    def test_its_schema(self):
        spec = _rgd()["spec"]["schema"]["spec"]
        assert _rgd()["spec"]["schema"]["kind"] == "NeuronEndpoint"
        assert spec["instanceType"] == "string | default=trn2.48xlarge"
        assert spec["neuronDevices"] == "integer | default=16 minimum=1"
        assert spec["neuronImage"].split("=", 1)[1] == (
            "public.ecr.aws/neuron/pytorch-inference-vllm-neuronx:0.32.0.1.3.0-neuronx-py314-sdk2.34.0-ubuntu26.04")

    def test_a_pod_takes_a_whole_neuron_node(self):
        pod = _pod(_rgd())
        res = _vllm(pod)["resources"]
        assert res["requests"]["aws.amazon.com/neuron"] == res["limits"]["aws.amazon.com/neuron"] == \
            "${schema.spec.neuronDevices}"
        assert "nvidia.com/gpu" not in res["requests"]
        assert pod["nodeSelector"] == {"workload-type": "neuron",
                                       "node.kubernetes.io/instance-type": "${schema.spec.instanceType}"}
        assert {"key": "aws.amazon.com/neuron", "operator": "Exists", "effect": "NoSchedule"} in pod["tolerations"]
        deploy = _resource(_rgd(), "neurondeployment")["template"]["spec"]
        assert deploy["strategy"] == {"type": "Recreate"}, "never a second pod beside the first"

    def test_it_has_the_time_to_compile(self):
        c = _vllm(_pod(_rgd()))
        assert c["readinessProbe"]["periodSeconds"] * c["readinessProbe"]["failureThreshold"] == 6000
        env = {e["name"]: e.get("value") for e in c["env"]}
        assert env["VLLM_NEURON_COMPILATION_TIMEOUT"] == "${string(schema.spec.compileTimeoutSeconds)}"
        assert env["VLLM_CACHE_ROOT"].startswith("/cache/"), "the neuron_native backend caches under it"
        assert "NEURON_COMPILED_ARTIFACTS" not in env, "the plugin does not read it"
        assert env["NEURON_LIBTORCH_COMPILATION_TIMEOUT"] == env["VLLM_NEURON_COMPILATION_TIMEOUT"]
        spec = _rgd()["spec"]["schema"]["spec"]
        assert (spec["workerCpu"], spec["workerMemory"]) == ("string  | default=160", "string  | default=1600Gi")
        assert env["NEURON_SKIP_EFA_AFFINITY"] == "1", "the pod requests no EFA interfaces"

    def test_the_server_flags(self):
        args = " ".join(_vllm(_pod(_rgd()))["args"].split())
        assert args.startswith('${[schema.spec.model, "--served-model-name", schema.spec.model, '
                               '"--tensor-parallel-size", string(schema.spec.tensorParallelSize),')
        for optional in ('["--additional-config", schema.spec.?additionalConfig.orValue("")]',
                         '["--hf-overrides", schema.spec.?hfOverrides.orValue("")]',
                         '["--max-num-batched-tokens", string(schema.spec.maxNumBatchedTokens)]'):
            assert optional in args
        assert "--pipeline-parallel-size" not in args, "the plugin has no pipeline parallelism"

    def test_the_service_litellm_registers(self):
        svc = _resource(_rgd(), "neuronservice")["template"]
        assert svc["metadata"]["name"] == "${schema.metadata.name}-neuron"
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "sync_params_neuron", ROOT / "platform/services/litellm-sync/scripts/sync_params.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.SERVING_KINDS["neuronendpoints"] == "http://{name}-neuron.{ns}.svc.cluster.local:8000/v1"
        assert mod.KIND_NAME["neuronendpoints"] == "NeuronEndpoint"


class TestPool:
    def _docs(self) -> list[dict]:
        from test_gpu_large_pool import _render
        return [d for d in yaml.safe_load_all(_render(POOL.read_text(encoding="utf-8"))) if d]

    def test_the_neuron_pool(self):
        cls, pool = self._docs()
        assert cls["spec"]["amiSelectorTerms"] == [{"alias": "bottlerocket@latest"}]
        assert cls["spec"]["instanceStorePolicy"] == "RAID0"
        tpl = pool["spec"]["template"]
        assert tpl["metadata"]["labels"] == {"workload-type": "neuron"}
        assert tpl["spec"]["taints"] == [{"key": "aws.amazon.com/neuron", "effect": "NoSchedule"}]
        assert pool["spec"]["limits"] == {"aws.amazon.com/neuron": "32"}

    def test_its_families_are_one_list(self):
        tf = (ROOT / "terraform/30.eks/30.cluster/karpenter.tf").read_text(encoding="utf-8")
        families = re.search(r'neuron_family_list\s*=\s*(\[[^\]]*\])', tf).group(1)
        assert tuple(json.loads(families)) == neuron.NEURON_FAMILIES
        assert len(re.findall(r"neuron_families\s*=\s*local\.neuron_families", tf)) == 2, "real and dummy render"
        assert "${neuron_families}" in POOL.read_text(encoding="utf-8")

    def test_the_file_sorts_last(self):
        assert sorted(p.name for p in POOL.parent.glob("*.yaml"))[-1] == POOL.name


class TestDevicePlugin:
    def test_the_platform_app(self):
        text = (ROOT / "argocd/bootstrap/templates/platform.yaml").read_text(encoding="utf-8")
        body = text.split("elements:", 1)[1].split("  template:", 1)[0]
        app = next(e for e in yaml.safe_load(body) if e["name"] == "neuron-device-plugin")
        assert (app["type"], app["chart"], app["chartRepo"], app["chartVersion"], app["namespace"]) == (
            "helm", "neuron-helm-chart", "public.ecr.aws/neuron", "1.11.2", "kube-system")
        values = yaml.safe_load((ROOT / app["valuesPath"]).read_text(encoding="utf-8"))
        assert set(neuron.INSTANCES) <= set(values["neuronInstances"])
        assert values["devicePlugin"]["enabled"] and not values["npd"]["enabled"] and not values["scheduler"]["enabled"]
        secret = yaml.safe_load((ROOT / "platform/config/neuron-chart-repo.yaml").read_text(encoding="utf-8"))
        assert secret["stringData"] == {"name": "neuron-charts", "url": "public.ecr.aws/neuron",
                                        "type": "helm", "enableOCI": "true"}


class TestPlatformKnowsIt:
    def test_teardown_and_status_know_every_serving_kind(self):
        # down deletes models early and strips litellm-sync's finalizer, or a
        # Trainium node keeps billing while the CR hangs in Terminating.
        text = (ROOT / "platformctl").read_text(encoding="utf-8")
        strip = re.search(r"for kind in ingress [^\n]*", text).group(0)
        delete = re.search(r'delete vllmendpoints[^ ]*', text).group(0)
        status = re.search(r'kubectl get vllmendpoints[^ ]*', text).group(0)
        for plural in ("multinodeendpoints", "neuronendpoints"):
            assert f"{plural}.kro.run" in strip and plural in delete and plural in status, plural

    def test_argo_cd_may_create_it_in_inference(self):
        text = (ROOT / "argocd/bootstrap/templates/projects.yaml").read_text(encoding="utf-8")
        assert re.search(r"- group: kro\.run\n\s+kind: NeuronEndpoint", text)

    @pytest.mark.parametrize("path", ["platform/config/rbac/team-developer.yaml",
                                      "platform/services/cluster-dashboard/manifests.yaml",
                                      "platform/services/cluster-dashboard/pha-rbac.yaml",
                                      "platform/services/litellm-sync/rbac.yaml"])
    def test_every_reader_may_read_it(self, path):
        assert '"neuronendpoints"' in (ROOT / path).read_text(encoding="utf-8")

    def test_ci_skips_its_schema(self):
        ci = (ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
        assert "NeuronEndpoint" in re.search(r"-skip '([^']+)'", ci).group(1).split(",")

    def test_the_manifest_goes_where_argo_cd_syncs_models(self):
        from recommend_instance.paths import KIND_DIR
        assert KIND_DIR["NeuronEndpoint"] == "workloads/models/inference"


class TestDashboard:
    def test_it_lists_the_kind_and_counts_its_chips(self):
        from dashboard.models import SERVING_KINDS, gpu_label, normalize_endpoint
        assert ("neuronendpoints", "neuron") in SERVING_KINDS
        ep = {"metadata": {"name": "q", "creationTimestamp": "2026-12-03T00:00:00Z"},
              "spec": {"model": "Qwen/Qwen3-32B", "neuronDevices": 16, "tensorParallelSize": 8},
              "status": {"ready": "True", "availableReplicas": 1}}
        rec = normalize_endpoint(ep, "neuron")
        assert (rec["gpuCount"], rec["tp"], rec["pp"], rec["status"]) == (16, 8, 1, "Running")
        assert gpu_label(rec) == "16× Neuron (TP8)"

    def test_neuron_devices_count_like_gpus_on_nodes_pods_and_pools(self):
        from dashboard.models import nodepool_records, node_records, pod_records
        node = {"metadata": {"name": "n1", "labels": {}}, "spec": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}],
                           "allocatable": {"cpu": "192", "memory": "2Ti", "aws.amazon.com/neuron": "16"}}}
        assert node_records([node])[0][0]["gpu"] == 16
        pod = {"metadata": {"name": "q-neuron-x", "namespace": "inference"}, "status": {"phase": "Running"},
               "spec": {"nodeName": "n1", "containers": [{"resources": {"requests": {"aws.amazon.com/neuron": "16"}}}]}}
        assert pod_records([pod])[0]["gpu"] == 16
        pool = {"metadata": {"name": "neuron"},
                "spec": {"limits": {"aws.amazon.com/neuron": "32"},
                         "template": {"spec": {"taints": [{"key": "aws.amazon.com/neuron"}], "requirements": []}}},
                "status": {"resources": {"aws.amazon.com/neuron": "16"}}}
        rec = nodepool_records([pool])[0]
        assert (rec["isGpu"], rec["gpuLimit"], rec["gpuStarted"]) == (True, 32, 16)
        from dashboard.models import _pool_limit
        assert _pool_limit({"nvidia.com/gpu": "1k"}) is None, "unparseable stays unknown, as before"

    def test_the_projection_keeps_neuron_requests(self):
        from dashboard.k8s import project_node, project_pod
        node = project_node({"metadata": {"name": "n"}, "status": {"allocatable": {"aws.amazon.com/neuron": "16"}}})
        assert node["status"]["allocatable"] == {"aws.amazon.com/neuron": "16"}
        pod = project_pod({"metadata": {"name": "p"}, "spec": {"containers": [
            {"name": "vllm", "resources": {"requests": {"aws.amazon.com/neuron": "16"}}}]}})
        assert pod["spec"]["containers"][0]["resources"]["requests"] == {"aws.amazon.com/neuron": "16"}

    def test_the_ui_has_a_label(self):
        html = (ROOT / "platform/services/cluster-dashboard/cluster-topology.html").read_text(encoding="utf-8")
        assert "  neuron: ['vLLM Neuron'" in html


class TestHealthAgent:
    def test_compiling_is_not_stuck(self):
        from datetime import datetime, timedelta, timezone
        from pha import triggers
        rules = triggers.Rules(stuck_sec=300, pod_not_ready_sec=600)
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        ep = {"metadata": {"creationTimestamp": (now - timedelta(minutes=40)).isoformat()}, "status": {}}
        assert triggers.stuck_vllm(ep, rules, now), "40 min is stuck for a GPU model"
        assert not triggers.stuck_neuron(ep, rules, now), "and normal for a Neuron model compiling"
        ep["metadata"]["creationTimestamp"] = (now - timedelta(minutes=101)).isoformat()
        assert triggers.stuck_neuron(ep, rules, now)

    def test_a_compiling_pod_is_not_reported(self):
        from datetime import datetime, timedelta, timezone
        from pha import triggers
        rules = triggers.Rules(pod_not_ready_sec=600)
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        since = (now - timedelta(minutes=40)).isoformat()

        def pod(mode):
            return {"metadata": {"name": "x", "namespace": "inference", "labels": {"ai-platform/serving-mode": mode}},
                    "status": {"phase": "Running", "conditions": [
                        {"type": "Ready", "status": "False", "lastTransitionTime": since}]}}
        assert triggers.detect_pod(pod("vllm"), rules, now)[0] == "PodNotReady"
        assert triggers.detect_pod(pod("neuron"), rules, now) is None

    def test_the_agent_scans_the_kind(self):
        # watch.py needs the kubernetes client, which these tests do not install.
        watch = (ROOT / "platform/services/cluster-dashboard/scripts/pha/watch.py").read_text(encoding="utf-8")
        assert '("neuronendpoints", "NeuronEndpoint", triggers.stuck_neuron)' in watch


@pytest.fixture
def new_model(monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")

    def run(argv, offered=frozenset(neuron.INSTANCES)):
        monkeypatch.setattr(cli, "detect_region", lambda e: e or "us-east-2")
        monkeypatch.setattr(neuron, "neuron_offered", lambda region, client=None: offered)
        monkeypatch.setattr(cli, "fetch_model", lambda *_: pytest.fail("no Hugging Face lookup for --tier neuron"))
        try:
            code = cli.main([*argv, "--tier", "neuron"])
        except SystemExit as e:
            out, err = capsys.readouterr()
            return (e.code, out, err) if isinstance(e.code, int) else (1, out, err + str(e.code))
        out, err = capsys.readouterr()
        return code, out, err

    return run


def _manifest(out: str) -> dict:
    return yaml.safe_load("\n".join(ln.split("│ ", 1)[1] for ln in out.splitlines() if "│ " in ln))


class TestNewModel:
    def test_a_validated_checkpoint_gets_its_recipe(self, new_model):
        code, out, err = new_model(["Qwen/Qwen3-32B"])
        assert code == 0, out + err
        m = _manifest(out)
        assert (m["kind"], m["metadata"]["namespace"]) == ("NeuronEndpoint", "inference")
        spec = m["spec"]
        assert (spec["instanceType"], spec["neuronDevices"], spec["tensorParallelSize"]) == ("trn2.48xlarge", 16, 8)
        assert json.loads(spec["additionalConfig"])["neuron_config"]["num_seqs_buckets"] == [4]
        assert spec["extraEnv"] == {"VLLM_NEURON_BACKEND": "neuron_native"}

    @pytest.mark.parametrize("model, why", [
        ("Qwen/Qwen2.5-3B-Instruct", "not one of the checkpoints"),
        ("Qwen/Qwen3-VL-32B-Instruct", "multimodal"),
        ("openai/gpt-oss-120b", "Karpenter cannot launch trn3.48xlarge"),
    ])
    def test_what_cannot_be_served_is_refused(self, new_model, model, why):
        code, _, err = new_model([model])
        assert code == 1 and why in err

    def test_a_region_without_trainium_is_refused(self, new_model):
        code, _, err = new_model(["Qwen/Qwen3-32B", "--region", "eu-north-1"], offered=frozenset())
        assert code == 1 and "eu-north-1 offers none of trn2.48xlarge" in err

    def test_trn3_is_never_pinned(self, new_model):
        code, out, _ = new_model(["openai/gpt-oss-20b"])
        assert _manifest(out)["spec"]["instanceType"] == "trn2.48xlarge" and "not used" in out
        code, _, err = new_model(["openai/gpt-oss-20b", "--instance-type", "trn3.48xlarge"])
        assert code == 1 and "Karpenter cannot launch" in err

    @pytest.mark.parametrize("flag", [["--quant", "fp8"], ["--tp", "4"], ["--nodes", "2"], ["--users", "8"],
                                      ["--kv-quant", "fp8"], ["--min-replicas", "0"]])
    def test_flags_that_do_not_apply_are_refused(self, new_model, flag):
        code, _, err = new_model(["Qwen/Qwen3-32B", *flag])
        assert code != 0 and ("does not apply" in err or "llm-d" in err)

    def test_a_users_raw_flag_replaces_the_recipes(self, new_model):
        _, out, _ = new_model(["meta-llama/Llama-3.3-70B-Instruct", "--extra-arg=--block-size=32"])
        assert _manifest(out)["spec"]["extraArgs"] == ["--block-size=32"]

    def test_json(self, new_model):
        _, out, _ = new_model(["openai/gpt-oss-20b", "--json"])
        doc = json.loads(out)
        assert doc["serving"]["kind"] == "NeuronEndpoint" and doc["neuron"]["instance_type"] == "trn2.48xlarge"


class TestRecipes:
    @pytest.mark.parametrize("recipe", list(neuron.RECIPES.values()), ids=list(neuron.RECIPES))
    def test_every_recipe_is_well_formed(self, recipe):
        assert set(recipe.instances) <= set(neuron.INSTANCES)
        assert recipe.source.startswith("https://github.com/vllm-project/vllm-neuron/")
        for blob in (recipe.additional_config, recipe.hf_overrides):
            if blob:
                json.loads(blob)
        assert recipe.tp in (1, 2, 4, 8, 16, 32, 64)

    @pytest.mark.parametrize("recipe", list(neuron.RECIPES.values()), ids=list(neuron.RECIPES))
    def test_every_recipe_pins_its_lnc(self, recipe):
        # Kubernetes (device plugin) defaults to LNC 2, the plugin to LNC 1.
        assert json.loads(recipe.additional_config)["logical_nc_config"] in (1, 2)

    def test_gpt_oss_parses_tool_calls_and_reasoning(self):
        for m in ("openai/gpt-oss-20b", "openai/gpt-oss-120b"):
            r = neuron.RECIPES[m]
            assert (r.tool_call_parser, r.reasoning_parser) == ("openai", "openai_gptoss")

    def test_the_instances_are_trainium_families_the_pool_allows(self):
        assert {i.split(".")[0] for i in neuron.INSTANCES} == set(neuron.NEURON_FAMILIES)
        assert [i for i, v in neuron.INSTANCES.items() if not v.launchable] == ["trn3.48xlarge"]
