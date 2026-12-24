"""Models that share a GPU each ask for their share of its memory, not 90% of it.

`shared: true` puts a model on the gpu-shared pool, where NVIDIA time-slicing
lets TIME_SLICE_REPLICAS pods use one GPU. Time-slicing shares the GPU's
compute, not its memory, and every vLLM was started with
`--gpu-memory-utilization 0.9`: the second model on a GPU found 90% of it in
use, and vLLM v0.33.0 refuses to start then ("Free memory on device ... on
startup is less than desired GPU memory utilization"). It crash-looped for as
long as the first one ran. End-to-end test, upgrade (2026-12-11): the seeded shared model sat on a g6.8xlarge, which had room for a
second pod, and the streamed shared model crash-looped beside it for 25
minutes; on 8-vCPU nodes the second pod did not fit and got a node of its own,
so the check passed.

new-model marks a model shared only when it fits one share: the GPU's memory
less the safety margin, divided by TIME_SLICE_REPLICAS (recommend.py). A shared
model now asks for that share; any other model gets 0.9, as before, so its pod
is unchanged.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from recommend_instance import shared_gpu
from recommend_instance.catalog import TIME_SLICE_REPLICAS
from test_manifest_gpu_list import EVERYWHERE
from test_recipe_gpu_types import _manifest, new_model  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
RGD = ROOT / "platform/config/kro/vllm-endpoint.yaml"
POOL = ROOT / "terraform/30.eks/30.cluster/karpenter/gpu-shared.yaml"
WHOLE_GPU = "0.9"
SHARE = "0.22"
FLAG = f'"--gpu-memory-utilization", (schema.spec.shared ? "{SHARE}" : "{WHOLE_GPU}")'
DEFAULT_SAFETY_MARGIN = 0.10      # new-model --safety-margin


def _args() -> str:
    text = RGD.read_text(encoding="utf-8")
    return " ".join(text[text.index('command: ["vllm", "serve"]'):].split())


def test_a_shared_model_asks_for_one_share_of_the_gpu():
    assert FLAG in _args()
    assert '"--gpu-memory-utilization", "0.9"' not in _args()


def test_every_share_fits_on_the_gpu_at_once():
    assert float(SHARE) * TIME_SLICE_REPLICAS <= float(WHOLE_GPU)


def test_the_share_is_what_new_model_sized_the_model_for():
    # recommend.py: per-GPU need <= vram * (1 - safety margin) / TIME_SLICE_REPLICAS
    assert float(SHARE) <= (1 - DEFAULT_SAFETY_MARGIN) / TIME_SLICE_REPLICAS


def test_the_pool_time_slices_as_many_pods_as_the_recommender_assumes():
    replicas = re.search(r"\[settings\.kubelet-device-plugins\.nvidia\.time-slicing\]\s*\n\s*replicas = (\d+)",
                         POOL.read_text(encoding="utf-8"))
    assert replicas and int(replicas.group(1)) == TIME_SLICE_REPLICAS


# --------------------------------------------------------------------------- #
# An update of a shared model never runs its old and new pod side by side.    #
# The upgrade restarts every shared model (0.9 -> 0.22). With a rolling update #
# the new pod started beside the old one, on the same GPU when the node had    #
# room (a g6.8xlarge), while the old one still held 90% of it: "Free memory on #
# device cuda:0 (2.11/22.04 GiB) on startup is less than desired GPU memory    #
# utilization (0.22, 4.85 GiB)" (reproduced on an L4 with vLLM v0.33.0,        #
# 2026-12-14). The new pod crash-looped for good and the old one kept 90% of   #
# the GPU from the next shared model.                                          #
#                                                                              #
# No surge: the old pod stops before the new one is made. Not Recreate: a      #
# Deployment made by v2026.12.1 carries the rollingUpdate defaults the API     #
# server wrote, no apply can remove them, and kro failed to switch it to       #
# Recreate ("spec.strategy.rollingUpdate: Forbidden", both E2E upgrade jobs,   #
# 2026-12-14; reproduced on kro 0.10.0, where no surge switches cleanly).      #
# --------------------------------------------------------------------------- #
NO_SURGE = '{"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}}'
DEFAULT = '{"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}'


def _strategy() -> str:
    import yaml
    rgd = yaml.safe_load(RGD.read_text(encoding="utf-8"))
    dep = next(r for r in rgd["spec"]["resources"] if (r.get("template") or {}).get("kind") == "Deployment")
    return dep["template"]["spec"]["strategy"]


def test_a_shared_model_is_updated_without_a_second_pod():
    assert f"schema.spec.shared ? dyn({NO_SURGE})" in _strategy()


def test_a_shared_model_stays_a_rolling_update_so_a_v2026_12_1_deployment_can_take_it():
    # The shared branch must not change the strategy type of a running Deployment.
    shared_branch = _strategy().split("schema.spec.shared ?", 1)[1].split(") : dyn(", 1)[0]
    assert '"type": "RollingUpdate"' in shared_branch and "Recreate" not in shared_branch


def test_any_other_model_keeps_the_strategy_it_had():
    s = _strategy()
    assert f"dyn({DEFAULT})" in s
    assert s.startswith('${!schema.spec.surgeOnUpdate ? dyn({"type": "Recreate"})')


# --------------------------------------------------------------------------- #
# The KV cache of a shared model has a fixed size (shared_gpu.py): vLLM's own #
# measurement counts a neighbour that starts at the same time.                 #
# --------------------------------------------------------------------------- #
GIB = 1024 ** 3


def _small(params: float = 0.75e9):
    from recommend_instance.model import ModelSpec
    return ModelSpec(model_id="org/small", params=int(params), num_layers=28, hidden_size=1024, num_heads=16,
                     num_kv_heads=8, head_dim=128, vocab_size=151936, max_position=40960,
                     architecture="Qwen3ForCausalLM")


def _kv(spec: dict) -> int | None:
    args = spec.get("extraArgs") or []
    return int(args[args.index(shared_gpu.KV_CACHE_FLAG) + 1]) if shared_gpu.KV_CACHE_FLAG in args else None


def test_the_share_is_the_one_the_kind_gives():
    assert f"{shared_gpu.SHARE}" == SHARE


@pytest.mark.parametrize("weights", [0.5, 1.4, 2.5])
def test_weights_overhead_and_cache_fit_in_one_share(weights):
    size = shared_gpu.kv_cache_bytes(weights, weights + 1.5, DEFAULT_SAFETY_MARGIN)
    gpu = shared_gpu.smallest_shared_gpu_gib(weights + 1.5, DEFAULT_SAFETY_MARGIN)
    assert size > 0 and size / GIB + weights + shared_gpu.ENGINE_OVERHEAD_GIB <= gpu * float(SHARE)


def test_a_model_that_leaves_no_room_keeps_vllms_sizing():
    assert shared_gpu.kv_cache_bytes(4.5, 4.9, DEFAULT_SAFETY_MARGIN) == 0
    assert shared_gpu.kv_cache_bytes(50, 60, DEFAULT_SAFETY_MARGIN) == 0


def test_new_model_writes_it_for_a_shared_model(new_model):  # noqa: F811
    _, out, err = new_model([], _small(), EVERYWHERE)
    spec = _manifest(out)["spec"]
    assert spec["shared"] is True, err
    assert _kv(spec) and len(spec["gpuNames"]) > 1          # one size for every listed GPU type


def test_not_for_a_model_with_its_own_gpu(new_model):  # noqa: F811
    _, out, _ = new_model([], _small(7e9), EVERYWHERE)
    spec = _manifest(out)["spec"]
    assert "shared" not in spec and _kv(spec) is None


@pytest.mark.parametrize("flag, value", [("--gpu-memory-utilization", "0.15"), ("--kv-cache-memory-bytes", "1073741824")])
def test_the_operators_own_sizing_wins(new_model, flag, value):  # noqa: F811
    _, out, _ = new_model([f"--extra-arg={flag}", f"--extra-arg={value}"], _small(), EVERYWHERE)
    args = _manifest(out)["spec"]["extraArgs"]
    assert args.count(flag) == 1 and args[args.index(flag) + 1] == value
    assert flag == shared_gpu.KV_CACHE_FLAG or shared_gpu.KV_CACHE_FLAG not in args
