"""Pytest path setup.

The code under test lives next to the operational tooling rather than in an
installed package, so make the three import roots importable without a build
step:

  * ops/lib                                    -> sweep_env, recommend_instance/*
  * platform/services/cluster-dashboard/scripts -> fix_command_policy

Run from the repo root with: python3 -m pytest
"""

import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

for rel in (
    "ops/lib",
    "platform/services/cluster-dashboard/scripts",
):
    p = os.path.join(REPO_ROOT, rel)
    if p not in sys.path:
        sys.path.insert(0, p)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_ec2_offerings(monkeypatch):
    """new-model reads the region's instance-type offerings from EC2. No test
    may reach AWS by accident: every test starts with "unknown" (None) and the
    region filter off; a test that wants a region list sets its own."""
    try:
        from recommend_instance import catalog, cli
    except ImportError:
        yield
        return
    monkeypatch.setattr(cli, "resolve_offerings", lambda *a, **k: None, raising=False)
    # Nor the account's EC2 vCPU quotas (quotas.check): unknown, so nothing is said.
    from recommend_instance import quotas
    monkeypatch.setattr(quotas, "check", lambda *a, **k: None)
    monkeypatch.setattr(catalog, "_REGION_OFFERINGS", None, raising=False)
    yield


@pytest.fixture(autouse=True)
def _no_recipe_site_or_vllm_registry(monkeypatch):
    """new-model reads a model's recipe from recipes.vllm.ai and the platform
    image's model registry from GitHub. No test reaches either by accident:
    every test starts with "no recipe there" and "registry unknown" (the check
    is skipped), and an empty per-model cache. A test that wants either stubs it."""
    try:
        from recommend_instance import vllm_recipes, vllm_support
    except ImportError:
        yield
        return
    monkeypatch.setattr(vllm_recipes, "_fetch", lambda url: None)
    monkeypatch.setattr(vllm_support, "_fetch_registry", lambda tag: None)
    vllm_recipes.clear_cache()
    vllm_support.clear_cache()
    yield
    vllm_recipes.clear_cache()
    vllm_support.clear_cache()


@pytest.fixture(autouse=True)
def _no_git_push(monkeypatch):
    """--deploy / --undeploy end in `git commit` + `git push` of the working
    tree: run by a test, that commits a fixture model to the real branch and
    ArgoCD deploys it (2026-12-03: a test's org/llama launched a GPU node).
    No test may reach it; a test that reaches it fails."""
    try:
        from recommend_instance import gitops
    except ImportError:
        yield
        return

    def refuse(*_a, **_k):
        pytest.fail("a test reached --deploy/--undeploy (writes workloads/, git commit + push)")

    # deploy_model writes the manifest before it commits: stop it at the door.
    # A test that checks one of them stubs it itself (its stub wins).
    for name in ("deploy_model", "undeploy_model", "_git_commit_push"):
        monkeypatch.setattr(gitops, name, refuse)
    yield
