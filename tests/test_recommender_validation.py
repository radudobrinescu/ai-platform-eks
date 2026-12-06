"""new-model's speed estimates against every trusted measurement.

Each entry is one benchmark run: a model as new-model reads it (snapshots in
fixtures/model_specs, captured with capture.py), the instance it ran on, and
the per-user decode speed measured at 1 / 8 / 32 / 64 concurrent users,
256-token streamed answers, directly against vLLM, with nothing else on the
model. The test runs the real CLI for each point and holds its estimate to
TOLERANCE.

A point the model is known to get wrong is marked expected-to-fail (strict:
when a refit makes it pass, the mark must go). A run that something else
disturbed (an agent's requests on the same model, a CPU limit) is not
trusted: it is left out, with the reason, in UNTRUSTED.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from recommend_instance import arch, catalog, cli
from recommend_instance.model import ModelSpec

SPECS = Path(__file__).resolve().parent / "fixtures" / "model_specs"
TOLERANCE = 0.25
ALL_TYPES = frozenset(i.name for i in catalog.INSTANCES)


@dataclasses.dataclass(frozen=True)
class Run:
    model: str
    instance: str
    measured: dict              # users -> per-user tok/s
    source: str
    speculative: str = "off"    # the CLI's --speculative for this run
    known_off: tuple = ()       # users the model is known to miss (xfail)


RUNS = (
    Run("Amazon-FMR/Ergo", "p5e.48xlarge", {1: 56.6, 8: 49.4, 32: 35.9, 64: 28.6},
        "Stockholm 2026-12-06 11:00 UTC, TP4 x DP2 (recipe), 12 cores"),
    Run("Amazon-FMR/Ergo", "p5e.48xlarge", {1: 122.7, 8: 75.9, 32: 45.4, 64: 31.7},
        "Stockholm 2026-12-06 11:30 UTC, as above with DSpark", speculative="on"),
    Run("Qwen/Qwen4-35B-A3B", "p6-b200.48xlarge", {1: 254.0, 8: 202.5, 32: 161.6, 64: 138.9},
        "Stockholm 2026-12-05, one B200, no other traffic on the model",
        # One user: the step model counts memory reads only, and a small-active
        # MoE's step is mostly fixed cost (router, permute, launches): 405 vs 254.
        known_off=(1,)),
)
UNTRUSTED = {
    "Ergo 2026-12-03 / 05 (39.7 / 28.7 / 19.6 / 15.3; 30.0 / 29.4 / 19.5 / 20.0)":
        "a 4-core CPU limit and an agent's 830k-token requests on the same model",
    "Ergo 2026-12-06 before 10:27 UTC": "an agent's requests on the same model (LiteLLM spend log)",
}


def spec(model_id: str) -> ModelSpec:
    doc = json.loads((SPECS / (model_id.replace("/", "__") + ".json")).read_text(encoding="utf-8"))
    if doc.get("attn"):
        doc["attn"] = arch.Attention(**doc["attn"])
    return ModelSpec(**doc)


def estimate(monkeypatch, capsys, run: Run, users: int) -> float:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("PLATFORM_MODEL_CACHE_BUCKET", raising=False)
    model = spec(run.model)
    monkeypatch.setattr(cli, "fetch_model", lambda *_: model)
    monkeypatch.setattr(cli, "detect_region", lambda e: e or "us-west-2")
    monkeypatch.setattr(cli, "resolve_prices", lambda *_: ({i.name: i.price_usd_h for i in catalog.INSTANCES}, "s"))
    monkeypatch.setattr(cli, "resolve_offerings", lambda *_: ALL_TYPES)
    cli.main([run.model, "--instance-type", run.instance, "--users", str(users),
              "--speculative", run.speculative, "--json"])
    opts = json.loads(capsys.readouterr().out)["options"]
    return next(o for o in opts if o["instance"] == run.instance)["per_user_tok_s_at_users"]


def _points():
    for run in RUNS:
        for users, measured in run.measured.items():
            marks = [pytest.mark.xfail(strict=True, reason="known: " + run.source)] if users in run.known_off else []
            yield pytest.param(run, users, measured, marks=marks,
                               id=f"{run.model.split('/')[1]}-{run.instance.split('.')[0]}-"
                                  f"{'spec-' if run.speculative == 'on' else ''}{users}u")


@pytest.mark.parametrize("run, users, measured", list(_points()))
def test_the_estimate_is_within_tolerance(monkeypatch, capsys, run, users, measured):
    est = estimate(monkeypatch, capsys, run, users)
    assert abs(est - measured) <= TOLERANCE * measured, f"{est:.1f} tok/s estimated, {measured} measured ({run.source})"


def test_every_snapshot_is_used_or_pending():
    used = {r.model.replace("/", "__") for r in RUNS}
    pending = {"openai__gpt-oss-120b", "RedHatAI__Llama-3.3-70B-Instruct-FP8-dynamic"}   # us-west-2 benchmark
    assert {p.stem for p in SPECS.glob("*.json")} == used | pending
