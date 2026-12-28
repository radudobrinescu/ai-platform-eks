"""An interrupted Langfuse migration does not stop Langfuse for good.

langfuse-web migrates its databases when it starts. End-to-end test, 2026-12-25:
a migration (CREATE INDEX CONCURRENTLY) was cut off on a new cluster, and every
later start exited with Prisma's P3009, so the upgrade failed. Reproduced with
Langfuse 4.98.0 and Postgres 16.16: a killed pod, and a session that waits for
Prisma's lock ("deadlock detected"), both leave that state.

With these settings (same images, 2026-12-28): 6 of 6 pods stopped at different
points finished their migrations first, with the replacement waiting; 21 of 21
killed outright were repaired by the next start, with the same indexes as a
clean install.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

VALUES = Path(__file__).resolve().parents[1] / "platform/services/langfuse/helm-values.yaml"
LANGFUSE = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["langfuse"]
REPAIR = next(c for c in LANGFUSE["extraInitContainers"] if c["name"] == "migration-repair")
SCRIPT = REPAIR["args"][0]
PRE_STOP = LANGFUSE["extraLifecycle"]["preStop"]["exec"]["command"]


@pytest.mark.parametrize("script", [SCRIPT, PRE_STOP[2]])
def test_the_scripts_are_valid_shell(script):
    subprocess.run(["sh", "-n"], input=script, text=True, check=True)


def test_a_pod_that_must_stop_has_time_to_finish_migrating():
    assert "entrypoint[.]sh" in PRE_STOP[2]        # the brackets keep the hook from finding itself
    assert LANGFUSE["web"]["terminationGracePeriodSeconds"] >= 300


def test_it_never_waits_for_prismas_lock():
    """A waiting session is what makes Postgres abort the index build."""
    assert "pg_try_advisory_lock(72707369)" in SCRIPT
    assert "pg_advisory_lock(" not in SCRIPT


def test_it_changes_only_an_interrupted_migration():
    updates = [ln for ln in SCRIPT.splitlines() if "UPDATE _prisma_migrations" in ln]
    assert len(updates) == 2
    assert all("WHERE finished_at IS NULL AND rolled_back_at IS NULL" in ln for ln in updates)
    assert "NOT i.indisvalid" in SCRIPT and SCRIPT.count("DROP INDEX") == 1


def test_it_uses_the_databases_own_postgres_version():
    db = (VALUES.parents[1] / "litellm/litellm.yaml").read_text(encoding="utf-8")
    assert f"image: {REPAIR['image']}" in db
