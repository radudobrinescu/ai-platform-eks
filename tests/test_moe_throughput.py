"""The recommender's throughput follows the deployed layout, and MoE load.

Measured on Amazon-FMR/Ergo, 8x H200 (p5e), TP4 x DP2, through LiteLLM,
256-token streams, 2026-12-03: per-user 39.7 / 28.7 / 19.6 / 15.3 tok/s at
1 / 8 / 32 / 64 users. The recommender said 66.9 / 66.9 / 57.9 / 41.0: it
assumed TP8 (a single stream runs on one TP4 engine) and that batching is free
up to 24 users (an MoE batch reads every expert its tokens touch).

That run was CPU-throttled (a 4-core limit for 11 busy vLLM processes) and
overlapped by an agent's requests: with 12 cores, direct, no other traffic,
2026-12-06, Ergo served 56.6 / 49.4 / 35.9 / 28.6. The CLI's estimate is held
to that run; the MoE curve below keeps its own calibration.
"""
from __future__ import annotations

import pytest

from recommend_instance import throughput
from recommend_instance.throughput import MoeProfile, per_user_tok_s

ERGO = MoeProfile(active_ratio=8 / 256, dp=2)
MEASURED = {1: 56.6, 8: 49.4, 32: 35.9, 64: 28.6}      # 12 cores, direct, clean, 2026-12-06


def test_a_dense_model_is_unchanged():
    # The curve every dense estimate used before: flat to 24, then 1/sqrt.
    for n in (1, 8, 24, 32, 64, 200):
        old = 50.0 if n <= throughput.SATURATION_BATCH else 50.0 / (n / throughput.SATURATION_BATCH) ** 0.5
        assert per_user_tok_s(50.0, n) == pytest.approx(old)


# The curve's calibration: the 2026-12-03 run's shares of its one-user speed.
@pytest.mark.parametrize("users, measured_share", [(8, 28.7 / 39.7), (32, 19.6 / 39.7), (64, 15.3 / 39.7)])
def test_the_moe_curve_reproduces_its_calibration(users, measured_share):
    assert per_user_tok_s(1.0, users, ERGO) == pytest.approx(measured_share, abs=0.04)


def test_data_parallel_engines_share_the_load():
    one_engine = MoeProfile(active_ratio=8 / 256, dp=1)
    assert per_user_tok_s(1.0, 16, ERGO) > per_user_tok_s(1.0, 16, one_engine)


def test_ergo_on_h200_is_estimated_within_the_stated_band(monkeypatch, capsys):
    # The recommender's own --users estimates, from the layout it deploys.
    import json

    from recommend_instance import catalog, cli
    from test_recipe_gpu_types import STOCKHOLM, ergo
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("PLATFORM_MODEL_CACHE_BUCKET", raising=False)
    monkeypatch.setattr(cli, "fetch_model", lambda *_: ergo())
    monkeypatch.setattr(cli, "detect_region", lambda e: e or "eu-north-1")
    monkeypatch.setattr(cli, "resolve_prices", lambda *_: ({i.name: i.price_usd_h for i in catalog.INSTANCES}, "s"))
    monkeypatch.setattr(cli, "resolve_offerings", lambda *_: STOCKHOLM)
    for users, measured in MEASURED.items():
        cli.main(["Amazon-FMR/Ergo", "--instance-type", "p5e.48xlarge", "--users", str(users),
                  "--speculative", "off", "--json"])       # measured without the draft
        opts = json.loads(capsys.readouterr().out)["options"]
        est = next(o for o in opts if o["instance"] == "p5e.48xlarge")["per_user_tok_s_at_users"]
        assert measured * 0.70 <= est <= measured * 1.30, (users, est, measured)   # in-sample, as the validation
