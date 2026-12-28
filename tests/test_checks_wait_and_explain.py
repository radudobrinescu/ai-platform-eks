"""Two checks that failed E2E runs of v2026.12.4 without saying why (2026-12-25/26):
an add-on read once while it recovered, and a sign-in without its error."""
from __future__ import annotations

import json
import types

from harness import checks, common, sso


def _addons(monkeypatch, states):
    calls = iter(states)
    monkeypatch.setattr(common.time, "sleep", lambda *_: None)

    def sh(cmd, **_):
        if "list-addons" in cmd:
            return types.SimpleNamespace(stdout='{"addons": ["kube-proxy"]}')
        st = next(calls, states[-1])
        issues = [] if st == "ACTIVE" else [{"code": "InsufficientNumberOfReplicas", "message": "1 of 5 unavailable"}]
        return types.SimpleNamespace(stdout=json.dumps({"addon": {"status": st, "health": {"issues": issues}}}))
    monkeypatch.setattr(checks, "sh", sh)
    return checks.chk_addons_active(types.SimpleNamespace(cluster="c"))


def test_an_addon_may_recover_and_the_report_says_so(monkeypatch):
    ok, detail = _addons(monkeypatch, ["DEGRADED", "ACTIVE"])
    assert ok and "recovered: kube-proxy=DEGRADED (InsufficientNumberOfReplicas" in detail


def test_an_addon_that_stays_degraded_fails_with_the_reason(monkeypatch):
    monkeypatch.setattr(checks, "ADDON_RECOVERY_S", 0.05)
    ok, detail = _addons(monkeypatch, ["DEGRADED"])
    assert not ok and "1 of 5 unavailable" in detail


class _Browser:
    def __init__(self, session):
        self.session = session

    def request(self, method, url, **_):
        if url.endswith("/csrf"):
            return 200, url, '{"csrfToken": "t"}'
        if "/signin/custom" in url:
            return 200, url, '{"url": "http://localhost:3000/go"}'
        if url.endswith("/session"):
            return 200, url, json.dumps(self.session)
        return 200, "http://localhost:3000/auth/sign-in?error=OAuthCallback", ""


def test_a_failed_sign_in_names_its_error():
    assert sso._langfuse_with_session(_Browser({})) == (
        None, "no session: landed on /auth/sign-in (HTTP 200), NextAuth error OAuthCallback")


def test_a_sign_in_that_works():
    assert sso._langfuse_with_session(_Browser({"user": {"email": "a@b.c"}})) == ("a@b.c", "")
