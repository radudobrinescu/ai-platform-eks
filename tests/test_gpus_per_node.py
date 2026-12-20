"""The node has exactly the GPUs the model uses (spec.gpusPerNode).

Bench, 2026-12-20: NemoChonk-Nano (one GPU, gpuNames: [rtx-pro-server-6000])
ran on a g7e.12xlarge Spot node, 2 GPUs at $4.61/h, while a g7e.4xlarge (1
GPU) was $2.94/h on Spot and $4.00/h on demand: gpuNames does not bound the
node's size, and Karpenter weighs Spot capacity as well as price. The
operator's aim (2026-12-20): the smallest node that fits.

new-model writes gpusPerNode = gpuCount when every listed option's instance
has exactly that many GPUs (each option fills its node), so the RGDs add
karpenter.k8s.aws/instance-gpu-count In [N]. Not with --instance-type (the
type decides), a shared GPU (time-slicing), or when the counts differ. A
model without the field renders exactly the node affinity it had.
"""
# ruff: noqa: F811  (new_model is a fixture imported from test_recipe_gpu_types)
from __future__ import annotations

import yaml

from test_deployed_layout import qwen7b
from test_manifest_gpu_list import EVERYWHERE
from test_recipe_gpu_types import ROOT, _manifest, ergo, llama, new_model  # noqa: F401


class TestTheManifest:
    def test_one_gpu_model(self, new_model):
        _, out, _ = new_model([], qwen7b(), EVERYWHERE)
        spec = _manifest(out)["spec"]
        assert spec.get("gpuCount", 1) == 1 and spec["gpusPerNode"] == 1

    def test_a_whole_node_model(self, new_model):
        _, out, _ = new_model([], ergo(), EVERYWHERE)
        spec = _manifest(out)["spec"]
        assert spec["gpuCount"] == spec["gpusPerNode"] == 8

    def test_two_gpus(self, new_model):
        _, out, _ = new_model([], llama(), EVERYWHERE)
        spec = _manifest(out)["spec"]
        assert spec["gpuCount"] == spec["gpusPerNode"] == 2

    def test_not_with_a_pin(self, new_model):
        _, out, _ = new_model(["--instance-type", "p5e.48xlarge"], ergo(), EVERYWHERE)
        assert "gpusPerNode" not in _manifest(out)["spec"]


class TestTheSchema:
    def test_optional_and_off_by_default(self):
        for name in ("vllm-endpoint", "llmd-endpoint"):
            rgd = yaml.safe_load((ROOT / f"platform/config/kro/{name}.yaml").read_text(encoding="utf-8"))
            assert rgd["spec"]["schema"]["spec"]["gpusPerNode"] == "integer | default=0"
