"""Static tests for the SSO/UI login checks (harness/sso.py). No network.

Ported from v1 tests/test_e2e_sso.py. The role expectations must keep matching
the subject's Cognito Terraform and oauth2-proxy config.
"""

import base64
import json
import os
import re

import checks
import sso

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

COGNITO_FORM = """
<form name="cognitoSignInForm" method="post"
      action="/login?client_id=abc&amp;redirect_uri=http%3A%2F%2Flocalhost%3A8080%2Foauth%2Foidc%2Fcallback&amp;response_type=code&amp;scope=openid+email+profile&amp;state=xyz">
  <input name="_csrf" type="hidden" value="csrf-token-1"/>
  <input name="username" type="text"/>
  <input name="password" type="password"/>
  <input name="signInSubmitButton" type="Submit" value="Sign in"/>
</form>
"""


def test_login_form_parser_finds_action_and_hidden_fields():
    p = sso._LoginForm()
    p.feed(COGNITO_FORM)
    form = next(f for f in p.forms if {"username", "password"} <= f["names"])
    assert form["action"].startswith("/login?client_id=abc&redirect_uri=")
    assert form["fields"] == {"_csrf": "csrf-token-1"}


def test_safe_url_encodes_spaces_but_keeps_query_structure():
    u = sso._safe_url("https://x.auth.eu-central-1.amazoncognito.com/login?scope=openid email profile&state=a%2Fb")
    assert " " not in u and "scope=openid%20email%20profile" in u and "state=a%2Fb" in u


def test_jwt_claims_decodes_payload():
    payload = base64.urlsafe_b64encode(json.dumps({"user_role": "proxy_admin"}).encode()).rstrip(b"=").decode()
    assert sso._jwt_claims(f"h.{payload}.s") == {"user_role": "proxy_admin"}


def test_role_maps_match_subject_cognito_config(subject_root):
    with open(os.path.join(subject_root, "terraform/30.eks/30.cluster/cognito.tf"), encoding="utf-8") as fh:
        tf = fh.read()
    for group, role in sso.LITELLM_ROLES.items():
        assert re.search(rf'"{group}"\s*=\s*"{role}"', tf), f"{group}->{role} not in cognito.tf"
    for email, group in sso.SEED_GROUPS.items():
        assert re.search(rf'"{re.escape(email)}"\s*=\s*"{group}"', tf), f"seed user {email} not in cognito.tf"
    with open(os.path.join(subject_root, "platform/services/cluster-dashboard/oauth2-proxy.yaml"), encoding="utf-8") as fh:
        proxy = fh.read()
    assert set(re.findall(r"--allowed-group=(\S+)", proxy)) == sso.DASHBOARD_ALLOWED


def test_ui_callbacks_match_subject_terraform(subject_root):
    with open(os.path.join(subject_root, "terraform/30.eks/30.cluster/cognito.tf"), encoding="utf-8") as fh:
        tf = fh.read()
    for name, (origin, _svc, _port) in sso.UIS.items():
        port = origin.split(":")[1]
        assert f"port = {port}" in tf, f"{name}: localhost:{port} not a registered callback port"


def test_sso_checks_are_registered_and_never_echo_passwords():
    names = {n for _, n, _, _ in checks.CHECKS}
    for n in ("sso-seed-users-provisioned", "sso-login-open-webui", "sso-login-litellm-ui",
              "sso-login-langfuse", "sso-login-dashboard-oauth2-proxy", "sso-wrong-password-rejected",
              "sso-single-sign-on-across-uis", "sso-openwebui-chat-cost-attributed",
              "argocd-ui-identity-center-redirect"):
        assert n in names, n
    with open(os.path.join(ROOT, "harness", "sso.py"), encoding="utf-8") as fh:
        src = fh.read()
    assert not re.search(r"f\"[^\"]*\{(pw|password)[^}]*\}", src)
    assert "verify_mode = ssl.CERT_NONE" not in src and "check_hostname = False" not in src


def test_open_webui_login_returns_the_user_id():
    """Survival compares Open WebUI user ids before and after the upgrade."""
    with open(os.path.join(ROOT, "harness", "sso.py"), encoding="utf-8") as fh:
        assert '"id": u.get("id")' in fh.read()


class _FakeEnv:
    def __init__(self):
        self.opened = 0

    def forwards(self):
        self.opened += 1
        return {}, lambda: None

    def passwords(self):
        return {e: "pw" for e in sso.SEED_GROUPS}


def test_per_user_retries_a_dropped_connection_once_with_fresh_forwards(monkeypatch):
    import http.client
    env, calls = _FakeEnv(), {}

    def flow(_b, email, _pw):
        calls[email] = calls.get(email, 0) + 1
        if email == "user@example.com" and calls[email] == 1:
            raise http.client.RemoteDisconnected("Remote end closed connection without response")
        return {"email": email}

    monkeypatch.setattr(sso.time, "sleep", lambda _s: None)
    ok, detail = sso._per_user(env, flow, lambda e, g, r: (r["email"] == e, "ok"))
    assert ok, detail
    assert calls["user@example.com"] == 2 and calls["admin@example.com"] == 1
    assert env.opened == len(sso.SEED_GROUPS) + 1
    assert "after one retry" in detail


def test_per_user_never_retries_a_wrong_answer(monkeypatch):
    env, calls = _FakeEnv(), {}

    def flow(_b, email, _pw):
        calls[email] = calls.get(email, 0) + 1
        return {"email": email}

    ok, _ = sso._per_user(env, flow, lambda e, g, r: (e != "user@example.com", "role mismatch"))
    assert not ok and calls["user@example.com"] == 1


# --------------------------------------------------------------------------- #
# A failed Langfuse sign-in names NextAuth's reason. NextAuth sends the browser #
# back to the sign-in page with ?error=<code>; the check kept only the path,    #
# so fresh / self-managed of run 48758814655 (2026-12-11) reported "landed on        #
# /auth/sign-in" for two users and nothing said why.                            #
# --------------------------------------------------------------------------- #
class _ScriptedBrowser:
    COGNITO = "https://e2e.auth.eu-central-1.amazoncognito.com/login?client_id=x"

    def __init__(self, landed_on):
        self.landed_on = landed_on

    def request(self, method, url, data=None, headers=None, json_body=None):
        if url.endswith("/api/auth/csrf"):
            return 200, url, json.dumps({"csrfToken": "t"})
        if url.endswith("/api/auth/signin/custom"):
            return 200, url, json.dumps({"url": self.COGNITO})
        if url == self.COGNITO:
            return 200, url, '<form action="/login"><input name="username"><input name="password"></form>'
        if method == "POST":                         # the Cognito form, redirected back to Langfuse
            return 200, self.landed_on, ""
        if url.endswith("/api/auth/session"):
            return 200, url, "{}"
        raise AssertionError(f"unexpected request {method} {url}")


def test_a_failed_langfuse_sign_in_names_the_nextauth_error():
    b = _ScriptedBrowser("http://localhost:3000/auth/sign-in?callbackUrl=http%3A%2F%2Flocalhost%3A3000%2F&error=OAuthCallback")
    try:
        sso.login_langfuse(b, "developer@example.com", "pw")
    except AssertionError as e:
        assert str(e) == "no Langfuse session after callback (landed on /auth/sign-in, NextAuth error OAuthCallback)"
    else:
        raise AssertionError("the sign-in should have failed")


def test_a_failed_langfuse_sign_in_without_an_error_code_reads_as_before():
    try:
        sso.login_langfuse(_ScriptedBrowser("http://localhost:3000/auth/sign-in"), "developer@example.com", "pw")
    except AssertionError as e:
        assert str(e) == "no Langfuse session after callback (landed on /auth/sign-in)"
    else:
        raise AssertionError("the sign-in should have failed")
