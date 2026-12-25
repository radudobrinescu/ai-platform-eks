"""The E2E browser sends Origin with every change, as real browsers do. Without
it Open WebUI 0.14.3 answered 403 "Invalid request origin." to a chat (cycle
v2026.12.4, three of four jobs, 2026-12-25)."""
from __future__ import annotations

import io

import pytest

from harness import sso


class _Reply(io.BytesIO):
    status = 200

    def geturl(self):
        return "http://localhost:8080/"


def _sent(monkeypatch, method, url, **kw):
    seen = {}
    b = sso.Browser({})
    monkeypatch.setattr(b.opener, "open", lambda req, timeout=0: seen.update(req.header_items()) or _Reply(b"{}"))
    b.request(method, url, **kw)
    return {k.lower(): v for k, v in seen.items()}


@pytest.mark.parametrize("url, origin", [("http://localhost:8080/api/chat/completions", "http://localhost:8080"),
                                         ("https://chat.example.com/api/x?y=1", "https://chat.example.com")])
def test_a_change_names_its_origin(monkeypatch, url, origin):
    assert _sent(monkeypatch, "POST", url, json_body={})["origin"] == origin


def test_a_read_does_not(monkeypatch):
    assert "origin" not in _sent(monkeypatch, "GET", "http://localhost:8080/api/models")


def test_the_callers_own_origin_wins(monkeypatch):
    assert _sent(monkeypatch, "POST", "http://localhost:8080/x", headers={"Origin": "http://other"})["origin"] == "http://other"
