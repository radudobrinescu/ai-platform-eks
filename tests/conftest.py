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
    monkeypatch.setattr(catalog, "_REGION_OFFERINGS", None, raising=False)
    yield
