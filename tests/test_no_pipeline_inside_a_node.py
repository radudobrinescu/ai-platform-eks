"""Inside one node new-model splits a model with tensor parallelism, not
pipeline stages, whenever it can.

For Qwen4-35B-A3B pinned to a p6-b200 (8 x B200), new-model wrote gpuCount 8
with pipelineParallelSize 8 (us-west-2, 2026-12-06): stages run one after the
other, so it is no faster than one GPU and holds all eight. For a small-active
MoE the step model preferred it, because it avoids tensor parallelism's
all-reduce. Pipeline parallelism is for spanning nodes, or for a model whose
attention heads do not divide for tensor parallelism (vLLM's guidance); inside
a node it spreads the weights over the same GPUs as tensor parallelism, so
memory is never the reason. An explicit --tp keeps the layout it asks for.
"""
from __future__ import annotations



from recommend_instance import catalog
from recommend_instance.recommend import _valid_parallelism_configs
from test_recommender_flags_honoured import _manifest
from test_recommender_validation import spec
from test_worker_cpu import new_model  # noqa: F401

INSTANCE = {i.name: i for i in catalog.INSTANCES}


def test_no_pipeline_stages_when_tensor_parallel_fits():
    assert all(pp == 1 for _, pp in _valid_parallelism_configs(INSTANCE["p6-b200.48xlarge"], 16, None))


def test_pipeline_stages_when_the_heads_do_not_divide():
    # 6 heads: TP2 is the most, so 8 GPUs need stages
    assert any(pp > 1 for _, pp in _valid_parallelism_configs(INSTANCE["p6-b200.48xlarge"], 6, None))


def test_an_explicit_tp_is_honoured():
    assert (1, 8) in _valid_parallelism_configs(INSTANCE["p6-b200.48xlarge"], 16, 1)


def test_qwen4_on_a_b200_node_is_not_pipelined(new_model):  # noqa: F811
    code, out, err = new_model(["--instance-type", "p6-b200.48xlarge", "--speculative", "off", "--max-price", "1000"],
                               spec("Qwen/Qwen4-35B-A3B"))
    assert code == 0, out + err
    assert "pipelineParallelSize" not in _manifest(out)["spec"]
