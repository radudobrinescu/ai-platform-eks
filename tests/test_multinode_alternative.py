"""A group of nodes is listed next to the single-node options when it is worth a look.

new-model uses a MultiNodeEndpoint on its own only when no single instance
type holds the model. A model that fits one large node (8x B200 or H200) may
also fit a group of smaller, cheaper nodes, which the output never showed.
Now the cheapest such group is a row of the options table, with a Tip that
deploys it, when:

- it costs at least MULTINODE_ALT_SAVING less than the pick, or the pick is
  hard to get (Capacity Block only, no price in the region, not launchable)
  and the group is easy to get and cheaper than every easy single node;
- it reaches the speed floor at the users asked (pipeline stages over the
  network are slower per user);
- it runs on a GPU type the model's recipe documents, and on the recipe's
  multi-node layout when some group runs it (as --nodes chooses);
- the tier is vLLM (the llm-d tiers run one node per replica).

It is never the pick: the group has a fixed size, no autoscaling, no scale to
zero and no llm-d routing.
"""
# ruff: noqa: F811  (new_model is a fixture imported from test_default_output)
from __future__ import annotations

import shlex

import pytest

from recommend_instance import multinode
from recommend_instance.model import ModelSpec
from recommend_instance.render_summary import MULTINODE_ALT_SAVING
from test_default_output import _manifest, _options, _pick, dense, new_model  # noqa: F401  (fixture)
from test_recipe_gpu_types import ergo


def moe() -> ModelSpec:
    """A GLM-4.5-sized MoE: 358B parameters, 39B active, no recipe."""
    return ModelSpec(model_id="org/moe-358b", params=358_337_791_296, num_layers=92, hidden_size=5120,
                     num_heads=96, num_kv_heads=8, head_dim=128, vocab_size=151552, max_position=131072,
                     architecture="Glm4MoeForCausalLM", is_moe=True, num_experts=160, active_experts=8,
                     active_params=39_172_228_416, expert_params=335_963_750_400)


def big_dense() -> ModelSpec:
    return ModelSpec(model_id="org/dense-400b", params=int(400e9), num_layers=126, hidden_size=16384,
                     num_heads=128, num_kv_heads=8, head_dim=128, vocab_size=128256, max_position=131072,
                     architecture="LlamaForCausalLM")


def _group_rows(out: str) -> list[list[str]]:
    if not any(ln.split()[:1] == ["Instance"] for ln in out.splitlines()):
        return []           # no table: nothing to compare with the pick
    return [r for r in _options(out) if "multi-node" in r[-1]]


def _tip(out: str) -> str:
    text = " ".join(out.split())
    return text.split("Tip multi-node,", 1)[1].split("./platformctl new-model", 1)[1].split(" Instance ", 1)[0]


def _hourly(row: list[str]) -> float:
    return float(next(c for c in row if c.startswith("$")).lstrip("$").replace(",", ""))


class TestListed:
    def test_a_much_cheaper_group_is_a_row_not_the_pick(self, new_model):
        out = new_model([], moe())
        assert _manifest(out)["kind"] == "VLLMEndpoint"
        (row,) = _group_rows(out)
        assert row[0] != "→" and "recommended" not in row[-1]
        assert "fixed size" in row[-1] and row[2].startswith("PP")
        pick = next(r for r in _options(out) if r[0] == "→")
        assert _hourly(row) <= _hourly(pick) * (1 - MULTINODE_ALT_SAVING)

    def test_the_tip_deploys_that_group(self, new_model):
        out = new_model([], moe())
        (row,) = _group_rows(out)
        nodes, itype = row[0].split("× ")
        words = shlex.split(_tip(out))
        assert words[0] == "org/moe-358b"
        assert words[words.index("--nodes") + 1] == nodes and words[words.index("--instance-type") + 1] == itype
        again = new_model(words[1:], moe())
        m = _manifest(again)
        assert m["kind"] == "MultiNodeEndpoint"
        assert (str(m["spec"]["nodes"]), m["spec"]["instanceType"]) == (nodes, itype)
        assert f"${_hourly(row):,.2f}/hr" in _pick(again) or f"${_hourly(row):,.2f}/hr" in again

    def test_sorted_with_the_others_by_price(self, new_model):
        hourly = [_hourly(r) for r in _options(new_model([], moe()))]
        assert hourly == sorted(hourly)

    def test_when_the_pick_is_hard_to_get_and_no_single_node_is_easy(self, new_model):
        # Without H200 in the region, the 400B dense model fits only B200/B300
        # (Capacity Block types): a group of H100 nodes is the fallback, even
        # though it costs more.
        from test_default_output import EVERYWHERE
        out = new_model([], big_dense(), offered=EVERYWHERE - {"p5e.48xlarge", "p5en.48xlarge"})
        (row,) = _group_rows(out)
        assert "Capacity Block" not in row[-1]
        assert "multi-node, easier to get" in " ".join(out.split())


class TestNotListed:
    def test_under_the_speed_floor(self, new_model):
        # a dense 400B model over pipeline stages: a few tok/s per user on the
        # cheap groups, so the 25% cheaper rule finds none
        assert not _group_rows(new_model([], big_dense()))
        assert _group_rows(new_model(["--target-tok-s", "0"], big_dense())), "listed once no floor applies"

    def test_not_when_an_easy_single_node_is_cheaper(self, new_model):
        # The pick (B200) is often Capacity Block only, but an H200 node is
        # easy to get and cheaper than any group that meets the floor.
        import json
        options = json.loads(new_model(["--json"], big_dense()))["options"]
        assert any(o["instance"] == "p5e.48xlarge" for o in options)
        out = new_model([], big_dense())
        assert not _group_rows(out) and "multi-node" not in out

    def test_a_small_model(self, new_model):
        out = new_model([], dense())
        assert not _group_rows(out) and "multi-node" not in out

    @pytest.mark.parametrize("argv", [["--tier", "llm-d"], ["--min-replicas", "0"], ["--tp", "8"]])
    def test_where_a_group_cannot_honour_the_flags(self, new_model, argv):
        out = new_model(argv, moe())
        assert "multi-node" not in out

    def test_off_the_recipes_gpu_types(self, new_model):
        # Ergo's recipe documents H200 and B300: a cheaper group of RTX PRO 6000
        # nodes exists, but is not a tested way to serve it.
        from recommend_instance import catalog
        from recommend_instance.vram import estimate_vram
        spec = ergo()
        vram = estimate_vram(spec, "mxfp4", "fp16", 8192, 1, 1)
        prices = {i.name: i.price_usd_h for i in catalog.INSTANCES}
        groups = multinode.options(spec, vram, prices=prices, safety_margin=0.1)
        assert any(g.instance.gpu == "RTX PRO 6000" for g in groups), "precondition: such a group fits"
        assert "multi-node" not in new_model([], spec)


def _moe_recipe(*strategies: str, rendered: str = "") -> dict[str, dict]:
    """recipes.vllm.ai for moe(): its GPU types (RTX PRO 6000 among them), the
    multi-node `strategies`, and a rendering of them on `rendered`."""
    mid = moe().model_id
    doc = {"hf_id": mid, "meta": {"hardware": {"b200": "verified", "h200": "verified", "h100": "verified",
                                               "rtx_pro_6000": "verified"}},
           "recommended_command": {"hardware": "b200", "strategy": "single_node_tp",
                                   "alternatives": {s: f"/{mid}/strategies/{s}.json" for s in strategies},
                                   **({"by_hardware": {rendered: f"/{mid}/hw/{rendered}.json"}} if rendered else {})},
           "model": {"model_id": mid, "base_args": [], "base_env": {}},
           "features": {}, "opt_in_features": [], "variants": {"default": {}}, "hardware_overrides": {},
           "presets": {}}
    docs = {f"/{mid}.json": doc}
    for s in strategies if rendered else ():
        docs[f"/{mid}/hw/{rendered}.json"] = {"alternatives": {s: "x" for s in strategies}}
        docs[f"/{mid}/hw/{rendered}/strategies/{s}.json"] = {
            "strategy": s, "hardware": rendered, "node_count": 2, "deploy_type": "multi_node", "env": {},
            "head_argv": ["vllm", "serve", mid, "--tensor-parallel-size", "8", "--pipeline-parallel-size", "2"]}
    return docs


class TestTheRecipesMultiNodeLayout:
    """The row is chosen as --nodes chooses its group: among the groups that
    run the recipe's multi-node layout when some do
    (multinode.prefer_recipe_layout)."""

    @pytest.fixture
    def site(self, monkeypatch):
        from recommend_instance import vllm_recipes

        def serve(docs):
            monkeypatch.setattr(vllm_recipes, "_fetch", lambda url: docs.get(url.removeprefix(vllm_recipes.SITE)))
            vllm_recipes.clear_cache()
        return serve

    def test_a_cheaper_group_off_the_recipes_layout_is_not_a_row(self, site, new_model):
        # Rendered on H100 only: no H100 group is 25% cheaper than the pick, or
        # cheaper than the easy H200 node, so the RTX PRO 6000 group goes.
        site(_moe_recipe("multi_node_tp_pp"))
        (row,) = _group_rows(new_model([], moe()))
        assert "RTX PRO 6000" in row[1], "precondition: with no rendering the cheap group is a row"
        site(_moe_recipe("multi_node_tp_pp", rendered="h100"))
        out = new_model([], moe())
        assert not _group_rows(out) and "multi-node" not in out
