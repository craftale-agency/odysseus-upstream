"""MCP OAuth authorization server: Odysseus login, PKCE, ody_ tokens.

Runs without the full app. Production mint/revoke is swapped for an in-memory fake.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from starlette.applications import Starlette
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routes.mcp_oauth_as import PUBLIC_PATHS, build_routes  # noqa: E402

ISSUER = "https://odysseus.test"
REDIRECT = "https://client.example/cb"


class FakeDeps:
    def __init__(self):
        self.tokens: dict[str, dict] = {}

    def current_user(self, request):
        return request.cookies.get("user") or None

    def issuer(self, request):
        return ISSUER

    def mint(self, request, user, name, scopes):
        raw = "ody_" + secrets.token_urlsafe(18)
        token_id = secrets.token_hex(4)
        self.tokens[token_id] = {
            "raw": raw, "active": True, "user": user, "name": name, "scopes": list(scopes),
        }
        return raw, token_id

    def revoke(self, request, token_id):
        if token_id in self.tokens:
            self.tokens[token_id]["active"] = False

    def token_active(self, request, token_id):
        row = self.tokens.get(token_id)
        return bool(row and row["active"])


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _app(deps: FakeDeps, data_dir: Path) -> Starlette:
    return Starlette(routes=build_routes(deps, data_dir))


def _register(client: TestClient) -> str:
    reg = client.post("/oauth/register", json={
        "redirect_uris": [REDIRECT],
        "client_name": "Roma",
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    })
    assert reg.status_code == 201, reg.text
    return reg.json()["client_id"]


def test_metadata_is_public(tmp_path):
    client = TestClient(_app(FakeDeps(), tmp_path))
    r = client.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["issuer"] == ISSUER
    assert "S256" in body["code_challenge_methods_supported"]
    assert body["registration_endpoint"].endswith("/oauth/register")
    assert body["authorization_endpoint"].endswith("/oauth/authorize")


def test_unsigned_browser_goes_to_login_and_gets_no_code(tmp_path):
    client = TestClient(_app(FakeDeps(), tmp_path))
    client_id = _register(client)
    _, challenge = _pkce()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st",
    }, follow_redirects=False)
    assert auth.status_code == 302
    loc = auth.headers["location"]
    assert loc.startswith("/login?")
    nxt = unquote(parse_qs(urlparse(loc).query)["next"][0])
    assert nxt.startswith("/oauth/continue?txn=")
    assert "code=" not in loc


def test_bad_redirect_is_not_followed(tmp_path):
    client = TestClient(_app(FakeDeps(), tmp_path))
    client_id = _register(client)
    _, challenge = _pkce()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://evil.example/cb",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }, follow_redirects=False)
    assert auth.status_code == 400
    assert "evil.example" not in auth.headers.get("location", "")


def test_consent_pkce_refresh_and_restart(tmp_path):
    deps = FakeDeps()
    client = TestClient(_app(deps, tmp_path))
    client.cookies.set("user", "ppezz")
    client_id = _register(client)
    verifier, challenge = _pkce()
    auth = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "scope": "mcp",
    })
    assert auth.status_code == 200, auth.text
    assert "Allow" in auth.text
    assert "Signed in as <strong>ppezz</strong>" in auth.text
    assert "<strong>" + urlparse(REDIRECT).netloc + "</strong>" in auth.text
    txn = auth.text.split('name="txn" value="', 1)[1].split('"', 1)[0]

    denied = client.post("/oauth/continue", data={"txn": txn, "allow": "no"}, follow_redirects=False)
    assert denied.status_code == 302
    assert "access_denied" in denied.headers["location"]

    auth = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
    })
    txn = auth.text.split('name="txn" value="', 1)[1].split('"', 1)[0]
    ok = client.post("/oauth/continue", data={"txn": txn, "allow": "yes"}, follow_redirects=False)
    assert ok.status_code == 302, ok.text
    qs = parse_qs(urlparse(ok.headers["location"]).query)
    assert qs["state"] == ["xyz"]
    code = qs["code"][0]

    bad = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": client_id,
        "code_verifier": "not-the-verifier-not-the-verifier-not-the-verifier",
    })
    assert bad.status_code == 400

    auth = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
    })
    txn = auth.text.split('name="txn" value="', 1)[1].split('"', 1)[0]
    ok = client.post("/oauth/continue", data={"txn": txn, "allow": "yes"}, follow_redirects=False)
    code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
    tok = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["access_token"].startswith("ody_")
    assert body["token_type"] == "Bearer"
    first = body["access_token"]
    refresh = body["refresh_token"]
    assert sum(1 for row in deps.tokens.values() if row["active"]) == 1

    restarted = TestClient(_app(deps, tmp_path))
    refreshed = restarted.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": client_id,
    })
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["access_token"].startswith("ody_")
    assert refreshed.json()["access_token"] != first
    assert sum(1 for row in deps.tokens.values() if row["active"]) == 1
    again = restarted.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": client_id,
    })
    assert again.status_code == 400


def test_login_page_only_follows_a_local_path():
    html = (ROOT / "static" / "login.html").read_text(encoding="utf-8")
    assert "function oauthNextPath()" in html
    assert "next.startsWith('//')" in html
    assert html.count("oauthNextPath()") >= 3


def test_oauth_paths_are_auth_exempt():
    text = (ROOT / "app.py").read_text(encoding="utf-8")
    for path in PUBLIC_PATHS:
        assert f'"{path}"' in text
