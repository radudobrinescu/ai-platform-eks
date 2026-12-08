"""Investigator and Remediator Job specs. These Jobs run with cluster read
(investigator) or scoped write (remediator) access, so their exact shape
(service account, security context, deadlines, mounts, env) is pinned here."""
import json

from dash_testlib import check_golden

INV = "1234abcd-0000-0000-0000-000000000000"
PAYLOAD = {"trigger_kind": "CrashLoopBackOff", "kind": "Deployment",
           "namespace": "inference", "name": "qwen"}


def without_pins(job, packages):
    """The Job with its pip pins replaced by a placeholder. The pins move with
    automated dependency updates, which change only the module constant; the
    golden file pins the Job's shape. The pins must stay exact (`==`) and
    must be the ones the Job installs."""
    assert packages.split() and all("==" in p for p in packages.split()), packages
    text = json.dumps(job)
    assert packages in text, "the Job does not install " + packages
    return json.loads(text.replace(packages, "<pip packages>"))


def test_investigator_job(event_watcher):
    job = event_watcher.build_investigator_job(INV, PAYLOAD)
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "platform-health-agent-reader"
    assert job["spec"]["activeDeadlineSeconds"] == 600
    check_golden("investigator_job.json.golden", without_pins(job, event_watcher.INVESTIGATOR_PIP_PACKAGES))


def test_remediator_job(backend):
    job = backend.build_remediator_job(INV)
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "platform-health-agent-writer"
    assert job["metadata"]["name"] == "remediator-1234abcd"
    check_golden("remediator_job.json.golden", without_pins(job, backend.REMEDIATOR_PIP_PACKAGES))


def test_jobs_share_mounts_and_hardening(event_watcher, backend):
    inv = event_watcher.build_investigator_job(INV, PAYLOAD)["spec"]["template"]["spec"]
    rem = backend.build_remediator_job(INV)["spec"]["template"]["spec"]
    assert inv["volumes"] == rem["volumes"]
    assert inv["containers"][0]["volumeMounts"] == rem["containers"][0]["volumeMounts"]
    for c in inv["containers"] + rem["containers"]:
        sc = c["securityContext"]
        assert sc["runAsNonRoot"] and not sc["allowPrivilegeEscalation"]
