"""An update of a model that holds a whole GPU node does not launch a second one.

A Deployment's default rolling update starts the new pod before it stops the
old one: for Ergo on a whole 8-GPU node that meant two 8-GPU Spot nodes, twice,
for the length of a load (Stockholm, 2026-12-03). surgeOnUpdate: false keeps the
rolling update but with no surge (old pod down, then the new up); true, the
default, renders the Kubernetes defaults, so existing Deployments are unchanged
(and a strategy change never restarts pods).
"""
from __future__ import annotations

from pathlib import Path

import yaml

from test_recipe_gpu_types import STOCKHOLM, _manifest, ergo, llama, new_model  # noqa: F401

RGD = Path(__file__).resolve().parents[1] / "platform/config/kro/vllm-endpoint.yaml"


def test_the_strategy():
    rgd = yaml.safe_load(RGD.read_text(encoding="utf-8"))
    assert rgd["spec"]["schema"]["spec"]["surgeOnUpdate"] == "boolean | default=true"
    deploy = next(r for r in rgd["spec"]["resources"] if r["id"] == "vllmdeployment")["template"]["spec"]
    assert deploy["strategy"] == {"type": "RollingUpdate", "rollingUpdate": {
        "maxSurge": '${schema.spec.surgeOnUpdate ? "25%" : "0%"}',
        "maxUnavailable": '${schema.spec.surgeOnUpdate ? "25%" : "100%"}'}}


def test_a_whole_node_model_is_updated_without_surge(new_model):
    _, out, _ = new_model([], ergo(), STOCKHOLM)
    assert _manifest(out)["spec"]["surgeOnUpdate"] is False


def test_a_small_model_keeps_the_default(new_model):
    small = llama()
    small.params = int(8e9)
    _, out, _ = new_model([], small, STOCKHOLM)
    assert "surgeOnUpdate" not in _manifest(out)["spec"]
