"""new-model's default output: short, the same shape on every path, and every
number from the source --verbose and the manifest use (2026-12-07).

    <model> · <params> · <precision> · <window>
    → <pick> · <GPUs> · <layout> · <price>
        Speed / Context / Serving / Weights, then ⚠ lines only to act on
        Tip lines: the other tiers this model can use
         Instance ... $/hr  $/mo   (the pick and the alternatives, cheapest first)
      →  <pick>                     recommended
    Cheaper: ... (when there is a concrete one)
    <manifest>
    Deploy: ./platformctl new-model ... --deploy   (details: --verbose)
"""
from __future__ import annotations

import argparse
import re

import pytest
import yaml

from recommend_instance import bedrock, catalog, cli
from recommend_instance.decision import context_tokens
from recommend_instance.model import ModelSpec
from recommend_instance.throughput import SPEED_UNCERTAINTY
from test_recipe_gpu_types import ergo

STATIC_PRICES = {i.name: i.price_usd_h for i in catalog.INSTANCES}
EVERYWHERE = frozenset(i.name for i in catalog.INSTANCES)
ROWS = ("Speed", "Context", "Serving", "Weights")


def dense(params=8.2e9, mid="Qwen/Qwen3-8B", window=40960, **kw) -> ModelSpec:
    return ModelSpec(model_id=mid, params=int(params), num_layers=36, hidden_size=4096, num_heads=32,
                     num_kv_heads=8, head_dim=128, vocab_size=151936, max_position=window,
                     architecture="Qwen3ForCausalLM", **kw)


@pytest.fixture
def new_model(monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("PLATFORM_MODEL_CACHE_BUCKET", raising=False)

    def run(argv, spec, offered=EVERYWHERE):
        monkeypatch.setattr(cli, "fetch_model", lambda _id, _t: spec)
        monkeypatch.setattr(cli, "detect_region", lambda e: e or "us-west-2")
        monkeypatch.setattr(cli, "resolve_prices", lambda *_: (dict(STATIC_PRICES), "cache (us-west-2)"))
        monkeypatch.setattr(cli, "resolve_offerings", lambda *_: offered)
        try:
            cli.main([spec.model_id, *argv])
        except SystemExit as e:
            assert e.code in (0, None), capsys.readouterr()
        return capsys.readouterr().out

    return run


def _manifest(out: str) -> dict:
    return yaml.safe_load("\n".join(ln.split("│ ", 1)[1] for ln in out.splitlines() if "│ " in ln))


def _row(out: str, label: str) -> str:
    """A detail row, its continuation lines joined."""
    lines = out.splitlines()
    i = next(i for i, ln in enumerate(lines) if ln.startswith(f"    {label}"))
    text = [lines[i][4 + 9:]]
    for ln in lines[i + 1:]:
        if not ln.startswith(" " * 13) or ln.strip().startswith("⚠"):
            break
        text.append(ln.strip())
    return " ".join(t.strip() for t in text)


def _pick(out: str) -> str:
    return next(ln for ln in out.splitlines() if ln.startswith("→"))


class TestShape:
    def test_the_rows_come_in_order_and_the_manifest_last(self, new_model):
        out = new_model([], ergo())
        lines = out.splitlines()
        order = [next(i for i, ln in enumerate(lines) if ln.startswith(f"    {r}")) for r in ROWS]
        assert order == sorted(order)
        assert lines[1].startswith("Amazon-FMR/Ergo · ") and lines[3].startswith("→ ")
        assert lines[-1].startswith("Deploy: ./platformctl new-model Amazon-FMR/Ergo") and "--verbose" in lines[-1]
        assert lines.index(next(ln for ln in lines if ln.startswith("workloads/"))) < len(lines) - 1

    def test_it_is_short(self, new_model):
        out = new_model([], ergo())
        before_manifest = out.split("workloads/", 1)[0].splitlines()
        assert len(before_manifest) <= 18, "\n".join(before_manifest)

    def test_the_estimate_band_is_stated_once(self, new_model):
        out = new_model([], ergo())
        assert out.count(f"±{SPEED_UNCERTAINTY:.0%}") == 1

    @pytest.mark.parametrize("gone", ["Why:", "Next steps", "Throughput estimates", "Mixture of experts",
                                      "You'll deploy this", "RECOMMENDED"])
    def test_the_detail_is_in_verbose(self, new_model, gone):
        assert gone not in new_model([], ergo())
        assert gone in new_model(["--verbose"], ergo())

    def test_verbose_shows_the_same_manifest(self, new_model):
        assert _manifest(new_model([], ergo())) == _manifest(new_model(["--verbose"], ergo()))


def _options(out: str) -> list[list[str]]:
    """The options table's rows, split into cells (the → marker kept)."""
    lines = out.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.split()[:1] == ["Instance"])
    rows = []
    for ln in lines[start + 1:]:
        if not ln.strip():
            break
        rows.append(re.split(r"\s{2,}", ln.strip()))
    return rows


class TestOptionsTable:
    def test_the_pick_is_in_the_table_and_marked(self, new_model):
        rows = _options(new_model([], dense()))
        picked = [r for r in rows if r[0] == "→"]
        assert len(picked) == 1 and picked[0][-1] == "recommended"
        assert picked[0][1] == _pick(new_model([], dense())).split()[1]

    @pytest.mark.parametrize("argv", [[], ["--users", "400", "--target-tok-s", "20"]])
    def test_rows_are_sorted_by_price(self, new_model, argv):
        rows = _options(new_model(argv, dense()))
        hourly = [float(next(c for c in r if c.startswith("$")).lstrip("$").replace(",", "")) for r in rows]
        assert len(rows) >= 2 and hourly == sorted(hourly)

    def test_every_row_has_its_monthly_price(self, new_model):
        for r in _options(new_model([], dense())):
            hr, mo = [float(c.lstrip("$").replace(",", "")) for c in r if c.startswith("$")]
            # monthly comes from the unrounded hourly price: up to half a cent x 730 h apart
            assert mo == pytest.approx(hr * 730, abs=0.005 * 730 + 1)

    def test_the_pick_is_highlighted_in_colour(self, new_model, monkeypatch):
        from recommend_instance import render_summary
        from recommend_instance.ux import _AnsiPalette
        monkeypatch.setattr(render_summary, "_palette", lambda _on: _AnsiPalette)
        out = new_model([], dense())
        row = next(ln for ln in out.splitlines() if "recommended" in ln)
        assert row.startswith(_AnsiPalette.GREEN + _AnsiPalette.BOLD)


class TestNumbers:
    def test_the_headline(self, new_model):
        head = new_model([], ergo()).splitlines()[1]
        spec = ergo()
        assert f"{spec.params / 1e12:.3g}T params" in head and "MoE" in head
        assert f"{spec.active_params / 1e9:.3g}B active" in head
        assert "mxfp4" in head and "1M-token window" in head

    def test_monthly_is_730_hours(self, new_model):
        pick = _pick(new_model([], ergo()))
        hourly = float(re.search(r"\$([\d,.]+)/hr", pick).group(1).replace(",", ""))
        monthly = float(re.search(r"~\$([\d,]+)/mo", pick).group(1).replace(",", ""))
        assert hourly == pytest.approx(STATIC_PRICES["p5e.48xlarge"], abs=0.005)
        assert monthly == pytest.approx(hourly * 730, abs=1)
        assert "on demand in us-west-2" in pick

    def test_the_context_is_what_the_layout_holds(self, new_model):
        out = new_model(["--json"], ergo())
        import json
        d = json.loads(out)
        assert d["recommended"]["layout"] == "TP4 × DP2"
        text = _row(new_model([], ergo()), "Context")
        held = int(re.search(r"~([\d,]+) tokens", text).group(1).replace(",", ""))
        # the same function the verbose box uses, on the deployed option
        from recommend_instance.recommend import apply_deployed_layouts, find_options
        from recommend_instance.recipes import recipe_for
        from recommend_instance.vram import estimate_vram
        spec = ergo()
        vram = estimate_vram(spec, "mxfp4", "fp16", 8192, 1, 1)
        opts = find_options(total_need_gb=vram.total_gb, num_heads=64, tp_pin=None, require_in_cluster=False,
                            safety_margin=0.1, prices=STATIC_PRICES, max_price=1e9, model=spec, weight_q="mxfp4")
        o = next(o for o in apply_deployed_layouts(opts, recipe_for(spec.architecture, spec.model_id), spec, "mxfp4", "fp16", 1,
                                                   vram=vram) if o.instance.name == "p5e.48xlarge")
        args = argparse.Namespace(max_model_len=-1, kv_quant="fp16", seq=8192)
        assert held == round(context_tokens(spec, vram, o, args), -2)

    def test_users_at_once_for_a_small_model(self, new_model):
        speed = _row(new_model([], dense()), "Speed")
        assert speed.startswith("~") and "for one user" in speed


class TestServingAndWeights:
    def test_ergo(self, new_model):
        out = new_model([], ergo())
        assert _row(out, "Serving") == "vLLM · Ergo's recipe · speculative decoding with Amazon-FMR/Ergo-dspark"
        assert "gpu-large pool" in _row(out, "Weights")

    def test_a_fleet_says_what_the_manifest_runs(self, new_model):
        out = new_model(["--users", "400", "--target-tok-s", "20"], dense())
        spec = _manifest(out)["spec"]
        assert re.match(rf"→ {spec['replicas']}× ", _pick(out))
        assert f"vLLM, {spec['replicas']} replicas" in _row(out, "Serving")
        assert f"over {spec['replicas']} replicas" in _row(out, "Speed")
        assert f"for {spec['replicas']} replicas" in _row(out, "Cost")

    def test_scale_to_zero(self, new_model):
        out = new_model(["--min-replicas", "0"], dense())
        assert "llm-d, scales to zero" in _row(out, "Serving")

    def test_several_nodes(self, new_model):
        out = new_model(["--nodes", "2", "--instance-type", "g6.8xlarge"], dense(params=14.8e9, mid="Qwen/Qwen3-14B"))
        assert re.match(r"→ 2× g6\.8xlarge · 1× L4 24 GB per node · PP2 · ", _pick(out))
        assert _row(out, "Serving").startswith("vLLM multi-node over 2 nodes")
        assert _manifest(out)["kind"] == "MultiNodeEndpoint"


class TestWarnings:
    def test_a_gated_model_needs_the_token_secret(self, new_model):
        out = " ".join(new_model([], dense(gated=True)).split())
        assert "⚠" in out and "hf-token Secret" in out

    def test_a_capacity_block(self, new_model):
        out = " ".join(new_model(["--instance-type", "p6-b300.48xlarge"], ergo()).split())
        assert "often available only through a Capacity Block. If the node does not launch: ./platformctl capacity p6-b300.48xlarge" in out

    def test_a_large_model_not_cached(self, new_model):
        out = " ".join(new_model([], ergo()).split())
        assert "./platformctl cache-model Amazon-FMR/Ergo" in out

    def test_nothing_to_warn_about(self, new_model):
        out = new_model([], dense())
        assert "⚠" not in out

    def test_over_max_price_rows_are_flagged(self, new_model):
        out = new_model(["--max-price", "70"], ergo())
        row = next(ln for ln in out.splitlines() if ln.lstrip().startswith("p6-b300.48xlarge"))
        assert "over --max-price" in row


class TestNoFit:
    def test_what_is_short_and_how_to_fit(self, new_model):
        huge = dense(params=40e12, mid="org/huge")
        out = new_model([], huge)
        assert "✗ Fits no node" in out and "GiB of GPU memory" in out and "Deploy:" not in out


class TestBedrock:
    def test_the_same_shape(self, monkeypatch, capsys):
        monkeypatch.setenv("NO_COLOR", "1")
        fm = {"modelId": "amazon.nova-lite-v1:0", "modelName": "Nova Lite", "providerName": "Amazon"}
        monkeypatch.setattr(bedrock, "detect_region", lambda e: "us-west-2")
        monkeypatch.setattr(bedrock, "list_text_models", lambda r: [fm])
        monkeypatch.setattr(bedrock, "system_profiles_by_model", lambda r: {})
        monkeypatch.setattr(bedrock, "token_prices", lambda r, f: (6e-8, 2.4e-7))
        assert cli.main(["--source", "bedrock", "nova-lite"]) == 0
        out = capsys.readouterr().out
        assert out.splitlines()[1].startswith("amazon.nova-lite-v1:0 · Amazon")
        assert _pick(out).startswith("→ nova-lite · amazon.nova-lite-v1:0")
        assert "$0.06 per 1M input tokens · $0.24 per 1M output tokens" in _row(out, "Price")
        assert "Instance" not in out and out.splitlines()[-1].startswith("Deploy:")
        assert 'inputCostPerToken: "0.00000006"' in out
