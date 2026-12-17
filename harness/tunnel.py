"""`./platformctl tunnel` as a forker runs it: every UI answers on its local port.

The product's tunnel forwards localhost ports to the UIs' ClusterIPs over SSM
(ops/lib/tunnel.sh). With EKS Managed Capabilities Argo CD runs in the AWS
control plane: no argocd-server Service, so no :8090 forward; the tunnel names
the managed UI's URL (the Terraform output argocd_url) instead. v2026.12.2's
tunnel looked that Service up under `set -e` and stopped before forwarding
anything; no E2E check ran the tunnel, so it shipped.

Any HTTP status counts as an answer: the dashboard (oauth2-proxy) and Argo CD
redirect to their sign-in, which proves the forward reaches the service.
"""
from __future__ import annotations

import os
import signal
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

# UI -> (local port, scheme), as tunnel.sh forwards them.
UI_PORTS = {"Open WebUI": (8080, "http"), "LiteLLM": (4000, "http"), "Langfuse": (3000, "http"),
            "Dashboard": (9090, "http")}
ARGOCD_PORT = (8090, "https")
MANAGED_PROFILE = "eks-capabilities"
MANAGED_HINT = "argocd_url"          # what the tunnel prints instead of the :8090 forward
TIMEOUT_S = 180                      # SSM sessions start in ~5-20 s each
POLL_S = 5
STOP_GRACE_S = 15


def expected_ports(profile: str) -> dict[str, tuple[int, str]]:
    return dict(UI_PORTS) if profile == MANAGED_PROFILE else {**UI_PORTS, "ArgoCD": ARGOCD_PORT}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):    # a 302 to Cognito is the answer, not a hop
        return None


def probe(port: int, scheme: str) -> int | None:
    """The HTTP status localhost:`port` answers with, or None (nothing listening, no answer)."""
    context = ssl._create_unverified_context()      # Argo CD's own self-signed certificate
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(f"{scheme}://localhost:{port}/", timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


class Started:
    """The tunnel process, in its own process group (its SSM sessions are its children)."""

    def __init__(self, root: str, env: str, environ: dict):
        self._log = tempfile.NamedTemporaryFile("w+", suffix=".tunnel.log", delete=False)
        self._proc = subprocess.Popen(["./platformctl", "tunnel", env], cwd=root, env=environ,
                                      stdout=self._log, stderr=subprocess.STDOUT, text=True,
                                      start_new_session=True)

    def poll(self) -> int | None:
        return self._proc.poll()

    def output(self) -> str:
        with open(self._log.name, encoding="utf-8", errors="replace") as fh:
            return fh.read()

    def stop(self) -> None:
        for sig, wait in ((signal.SIGTERM, STOP_GRACE_S), (signal.SIGKILL, 5)):
            if self._proc.poll() is not None:
                break
            try:
                os.killpg(self._proc.pid, sig)
                self._proc.wait(timeout=wait)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        os.unlink(self._log.name)


def start(c) -> Started:
    return Started(c.subject.root, c.env, c.subject._env())


def _tail(text: str, lines: int = 6) -> str:
    return " | ".join(ln.strip() for ln in text.strip().splitlines()[-lines:])


def wait_answers(tunnel, ports: dict, *, probe, sleep, clock) -> tuple[dict, str | None]:
    """Poll until every port answered or the time is up: (answers so far, why it stopped early)."""
    answered: dict[str, int] = {}
    deadline = clock() + TIMEOUT_S
    while True:
        code = tunnel.poll()
        if code is not None:
            return answered, f"platformctl tunnel exited ({code}): {_tail(tunnel.output())}"
        for ui, (port, scheme) in ports.items():
            if ui not in answered and (status := probe(port, scheme)) is not None:
                answered[ui] = status
        if len(answered) == len(ports) or clock() >= deadline:
            return answered, None
        sleep(POLL_S)


def chk_platformctl_tunnel(c, *, start=start, probe=probe, sleep=time.sleep, clock=time.monotonic):
    ports = expected_ports(c.profile)
    tunnel = start(c)
    try:
        answered, early = wait_answers(tunnel, ports, probe=probe, sleep=sleep, clock=clock)
        output = tunnel.output()
    finally:
        tunnel.stop()
    if early:
        return False, early
    missing = [f"{ui} :{ports[ui][0]}" for ui in ports if ui not in answered]
    if missing:
        return False, f"no answer within {TIMEOUT_S} s from {', '.join(missing)}; tunnel: {_tail(output)}"
    shown = ", ".join(f"{ui} :{ports[ui][0]} HTTP {code}" for ui, code in answered.items())
    if c.profile == MANAGED_PROFILE:
        if MANAGED_HINT not in output:
            return False, f"{shown}; but the tunnel does not say where the managed Argo CD UI is ({MANAGED_HINT})"
        return True, f"{shown}; Argo CD is managed by EKS: the tunnel names {MANAGED_HINT}"
    return True, shown


def only_working_tunnel(c) -> str | None:
    """Managed Argo CD needs a tunnel that does not look for argocd-server (v2026.12.3 on)."""
    if c.profile != MANAGED_PROFILE:
        return None
    try:
        handles = MANAGED_HINT in c.subject.read("ops/lib/tunnel.sh")
    except OSError:
        handles = False
    return None if handles else "this release's tunnel needs the argocd-server Service (managed Argo CD has none)"
