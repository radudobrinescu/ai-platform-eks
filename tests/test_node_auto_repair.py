"""A broken node is repaired: the EKS node monitoring agent reports it, and
Karpenter replaces or reboots it. The parts only work together (an agent
without the feature repairs nothing; a reboot without its permission becomes a
replacement), so one switch, node_auto_repair, turns them all on or off."""
from __future__ import annotations

import re
from pathlib import Path

CLUSTER = Path(__file__).resolve().parents[1] / "terraform/30.eks/30.cluster"
KARPENTER = (CLUSTER / "karpenter.tf").read_text(encoding="utf-8")
MAIN = (CLUSTER / "main.tf").read_text(encoding="utf-8")
VARIABLES = (CLUSTER / "variables.tf").read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_one_switch_for_every_part():
    assert "local.node_auto_repair ? { eks-node-monitoring-agent = {" in _flat(MAIN)
    assert re.search(r"nodeRepair\s*=\s*local\.node_auto_repair", KARPENTER)
    assert re.search(r"awsFeatureGates = \{\s*rebootForRepair\s*=\s*local\.node_auto_repair", KARPENTER)
    assert "iam_policy_statements = local.node_auto_repair ? [{" in KARPENTER


def test_it_needs_karpenter_and_can_be_turned_off():
    assert "node_auto_repair = local.capabilities.autoscaling && coalesce(var.node_auto_repair," in KARPENTER
    block = VARIABLES.split('variable "node_auto_repair"', 1)[1].split("\n}", 1)[0]
    assert re.search(r"default\s*=\s*null", block)


def test_only_this_clusters_karpenter_nodes_can_be_rebooted():
    statement = KARPENTER.split('"AllowRebootForNodeRepair"', 1)[1].split("}] : []", 1)[0]
    assert re.findall(r'"ec2:\w+"', statement) == ['"ec2:RebootInstances"']
    assert "aws:ResourceTag/kubernetes.io/cluster/${module.eks.cluster_name}" in statement
    assert "aws:ResourceTag/karpenter.sh/nodepool" in statement
    assert 'resources = ["*"]' not in statement
