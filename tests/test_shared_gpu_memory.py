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

from recommend_instance.catalog import TIME_SLICE_REPLICAS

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
# the GPU from the next shared model. A rolling update without surge is not   #
# enough: its new pod is created while the old one is still terminating.      #
# Recreate starts the new pod once the old one is gone; kro switches a running #
# Deployment to it and back (probe on kro 0.10.0, 2026-12-14).                 #
# --------------------------------------------------------------------------- #
RECREATE = '{"type": "Recreate"}'
DEFAULT = '{"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}'


def _strategy() -> str:
    import yaml
    rgd = yaml.safe_load(RGD.read_text(encoding="utf-8"))
    dep = next(r for r in rgd["spec"]["resources"] if (r.get("template") or {}).get("kind") == "Deployment")
    return dep["template"]["spec"]["strategy"]


def test_a_shared_model_is_updated_without_a_second_pod():
    assert _strategy() == f"${{dyn(schema.spec.surgeOnUpdate && !schema.spec.shared ? {DEFAULT} : {RECREATE})}}"
