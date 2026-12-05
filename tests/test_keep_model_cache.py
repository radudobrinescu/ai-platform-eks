"""The S3 model cache outlives a teardown unless the operator deletes it.

Its bucket was created with force_destroy, so `platformctl down` deleted every
model copied into it: Ergo's 626 GB took an hour to copy (Stockholm,
2026-12-04). Now `down` asks (default: keep) and keeps it by taking the bucket
out of the Terraform state; the next `up` of the environment adopts it again
with import blocks. PLATFORM_DELETE_MODEL_CACHE=1 / =0 decides without asking.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CAP = ROOT / "terraform/30.eks/30.cluster/capabilities.tf"


def _function(name: str) -> str:
    text = (ROOT / "platformctl").read_text(encoding="utf-8")
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, flags=re.S | re.M)
    assert m, name
    return m.group(0)


def _addrs() -> list[str]:
    text = (ROOT / "platformctl").read_text(encoding="utf-8")
    block = re.search(r"^MODEL_CACHE_TF_ADDRS=\(\n(.*?)^\)", text, flags=re.S | re.M).group(1)
    return re.findall(r"'([^']+)'", block)


class TestTerraform:
    def test_a_kept_bucket_is_imported_back_into_every_address_down_removes(self):
        text = CAP.read_text(encoding="utf-8")
        imports = re.findall(r"import \{\n(.*?)\n\}", text, flags=re.S)
        targets = sorted(re.search(r"to\s*=\s*(\S+)", b).group(1) for b in imports)
        assert targets == sorted(_addrs())
        for b in imports:
            assert "var.adopt_model_cache_bucket" in b, "only when platformctl up asks"

    def test_terraform_supports_conditional_imports(self):
        providers = (ROOT / "terraform/30.eks/30.cluster/providers.tf").read_text(encoding="utf-8")
        assert 'required_version = ">= 1.7.0"' in providers


def _run(script: str, env: dict, tty: bool = False) -> subprocess.CompletedProcess:
    pre = ('set -uo pipefail\nlog(){ echo "LOG $*"; }\nwarn(){ echo "WARN $*"; }\nok(){ echo "OK $*"; }\n'
           'cluster_of(){ echo ai-platform-dev; }\n'
           # Fake Terraform: `state show` prints the bucket while it is in the state.
           '_cluster_tf(){ shift; case "$1" in show) [ -n "${IN_STATE:-}" ] && printf "  bucket = \\"%s\\"\\n" '
           '"$IN_STATE"; return 0 ;; state) if [ "$2" = show ]; then [ -n "${IN_STATE:-}" ] && printf '
           '"  bucket = \\"%s\\"\\n" "$IN_STATE"; return 0; fi; echo "STATE $*" >> "$CALLS" ;; esac; }\n'
           'aws(){ case "$*" in "sts get-caller-identity"*) echo 123456789012 ;; "s3 ls"*) '
           'printf "Total Objects: 79\\nTotal Size: 1126100593396\\n" ;; "s3api head-bucket"*) '
           '[ -n "${EXISTS:-}" ] ;; esac; }\n')
    text = (ROOT / "platformctl").read_text(encoding="utf-8")
    arr = re.search(r"^MODEL_CACHE_TF_ADDRS=\(\n.*?^\)\n", text, flags=re.S | re.M).group(0)
    full = pre + arr + _function("_state_model_cache_bucket") + _function("_down_model_cache") \
        + _function("_up_adopt_model_cache") + script
    e = {k: v for k, v in os.environ.items() if k not in ("PLATFORM_DELETE_MODEL_CACHE", "TF_VAR_adopt_model_cache_bucket")}
    e.update(env)
    import tempfile
    with tempfile.NamedTemporaryFile("r", suffix=".calls") as calls:
        e["CALLS"] = calls.name
        r = subprocess.run(["bash", "-c", full], capture_output=True, text=True, env=e,
                           stdin=subprocess.DEVNULL, timeout=30)
        r.stdout += Path(calls.name).read_text()
    return r


class TestDown:
    def test_without_a_terminal_the_cache_is_kept(self):
        r = _run('_down_model_cache dev\n', {"IN_STATE": "ai-platform-dev-123456789012-model-cache"})
        removed = re.findall(r"STATE state rm (\S+)", r.stdout)
        assert removed == _addrs(), r.stdout + r.stderr
        assert "Keeping the model cache" in r.stdout and "1126.1 GB" in r.stdout

    @pytest.mark.parametrize("value, kept", [("1", False), ("yes", False), ("0", True)])
    def test_the_variable_decides(self, value, kept):
        r = _run('_down_model_cache dev\n', {"IN_STATE": "b", "PLATFORM_DELETE_MODEL_CACHE": value})
        assert ("STATE state rm" in r.stdout) is kept, r.stdout

    def test_no_bucket_in_the_state_nothing_to_decide(self):
        r = _run('_down_model_cache dev\n', {})
        assert r.stdout.strip() == ""


class TestUp:
    def test_a_kept_bucket_is_adopted(self):
        r = _run('_up_adopt_model_cache dev; echo "VAR=${TF_VAR_adopt_model_cache_bucket:-}"\n', {"EXISTS": "1"})
        assert "VAR=true" in r.stdout and "Adopting the model cache s3://ai-platform-dev-123456789012-model-cache" in r.stdout

    def test_a_bucket_still_in_the_state_is_not_imported_again(self):
        r = _run('_up_adopt_model_cache dev; echo "VAR=${TF_VAR_adopt_model_cache_bucket:-}"\n',
                 {"EXISTS": "1", "IN_STATE": "ai-platform-dev-123456789012-model-cache"})
        assert "VAR=\n" in r.stdout or r.stdout.rstrip().endswith("VAR=")

    def test_no_bucket_nothing_to_adopt(self):
        r = _run('_up_adopt_model_cache dev; echo "VAR=${TF_VAR_adopt_model_cache_bucket:-}"\n', {})
        assert r.stdout.rstrip().endswith("VAR=")


def test_down_decides_before_anything_is_destroyed():
    down = _function("cmd_down")
    assert down.index("_down_model_cache") < down.index("_predown_drain") < down.index("destroy-all")
    up = _function("cmd_up")
    assert up.index("_up_adopt_model_cache") < up.index("apply-all")
