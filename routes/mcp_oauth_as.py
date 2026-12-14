"""OAuth 2.1 authorization server for MCP clients.

Sign-in is the instance's own login (session cookie + TOTP on that page).
The access token is an ody_ API token for the signed-in user, so it shows
in the tokens UI and can be revoked there. Clients, codes and refresh
handles live under the data dir and survive a restart.

shortcut: ody_ rows have no expiry column. expires_in tells the client when
to refresh; the row stays valid until refresh rotates it or the user deletes it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

ACCESS_TOKEN_EXPIRES = 60 * 60
REFRESH_TOKEN_EXPIRES = 30 * 24 * 60 * 60
CODE_EXPIRES = 5 * 60
TXN_EXPIRES = 10 * 60
MAX_CLIENTS = 200

# Same surface as the gateway's service token. Not cookbook.
MCP_SCOPES = [
    "chat",
    "todos:read",
    "todos:write",
    "email:read",
    "email:draft",
    "email:send",
    "calendar:read",
    "calendar:write",
    "memory:read",
    "memory:write",
    "documents:read",
]

PUBLIC_PATHS = (
    "/.well-known/oauth-authorization-server",
    "/oauth/register",
    "/oauth/authorize",
    "/oauth/continue",
    "/oauth/token",
)


def _data_dir() -> Path:
    override = os.environ.get("ODYSSEUS_OAUTH_AS_DIR", "").strip()
    if override:
        return Path(override)
    from src.constants import DATA_DIR
    return Path(DATA_DIR) / "mcp_oauth_as"


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def redirect_uri_allowed(uri: str) -> bool:
    parsed = urlparse(uri)
    if parsed.fragment or not parsed.scheme or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}


def _pkce_s256(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge or len(verifier) < 43 or len(verifier) > 128:
        return False
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


def _grant_scopes(requested: str | None) -> list[str] | None:
    if not requested or requested.strip() in {"", "mcp"}:
        return list(MCP_SCOPES)
    wanted = [s for s in requested.split() if s and s != "mcp"]
    if not wanted or any(s not in MCP_SCOPES for s in wanted):
        return None
    return wanted


class Store:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.clients_path = self.dir / "clients.json"
        self.txns_path = self.dir / "txns.json"
        self.codes_path = self.dir / "codes.json"
        self.refresh_path = self.dir / "refresh.json"

    def _update(self, path: Path, default: Any, mutator: Callable[[Any], Any]) -> Any:
        with self._lock:
            current = _read_json(path, default)
            result = mutator(current)
            _atomic_write(path, current)
            return result

    def client(self, client_id: str) -> dict | None:
        return _read_json(self.clients_path, {}).get(client_id)

    def register(self, record: dict) -> bool:
        def mutate(clients: dict) -> bool:
            if len(clients) >= MAX_CLIENTS and record["client_id"] not in clients:
                return False
            clients[record["client_id"]] = record
            return True
        return self._update(self.clients_path, {}, mutate)

    def put_txn(self, txn_id: str, txn: dict) -> None:
        def mutate(txns: dict) -> None:
            now = time.time()
            dead = [k for k, v in txns.items() if v.get("expires_at", 0) < now]
            for k in dead:
                txns.pop(k, None)
            txns[txn_id] = txn
        self._update(self.txns_path, {}, mutate)

    def txn(self, txn_id: str) -> dict | None:
        txn = _read_json(self.txns_path, {}).get(txn_id)
        if not txn or txn.get("expires_at", 0) < time.time():
            return None
        return txn

    def pop_txn(self, txn_id: str) -> None:
        def mutate(txns: dict) -> None:
            txns.pop(txn_id, None)
        self._update(self.txns_path, {}, mutate)

    def put_code(self, code: str, record: dict) -> None:
        def mutate(codes: dict) -> None:
            codes[code] = record
        self._update(self.codes_path, {}, mutate)

    def pop_code(self, code: str) -> dict | None:
        found: dict | None = None

        def mutate(codes: dict) -> None:
            nonlocal found
            found = codes.pop(code, None)
        self._update(self.codes_path, {}, mutate)
        return found

    def put_refresh(self, token: str, record: dict) -> None:
        def mutate(rows: dict) -> None:
            rows[token] = record
        self._update(self.refresh_path, {}, mutate)

    def pop_refresh(self, token: str) -> dict | None:
        found: dict | None = None

        def mutate(rows: dict) -> None:
            nonlocal found
            found = rows.pop(token, None)
        self._update(self.refresh_path, {}, mutate)
        return found


class ProductionDeps:
    def current_user(self, request: Request) -> str | None:
        from routes.auth_routes import SESSION_COOKIE
        mgr = getattr(request.app.state, "auth_manager", None)
        if mgr is None:
            return None
        cookie = request.cookies.get(SESSION_COOKIE)
        if not mgr.validate_token(cookie):
            return None
        user = mgr.get_username_for_token(cookie)
        return user or None

    def issuer(self, request: Request) -> str:
        env = (
            os.environ.get("APP_PUBLIC_URL")
            or os.environ.get("OAUTH_REDIRECT_BASE_URL")
            or ""
        ).strip().rstrip("/")
        if env:
            return env
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https")
        proto = proto.split(",")[0].strip()
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "")
        host = host.split(",")[0].strip()
        return f"{proto}://{host}".rstrip("/")

    def mint(self, request: Request, user: str, name: str, scopes: list[str]) -> tuple[str, str]:
        import bcrypt
        from core.database import ApiToken, get_db_session

        raw = "ody_" + secrets.token_urlsafe(32)
        token_id = str(uuid.uuid4())[:8]
        token_hash = bcrypt.hashpw(raw.encode(), bcrypt.gensalt()).decode()
        with get_db_session() as db:
            db.add(ApiToken(
                id=token_id,
                owner=user,
                name=name[:100],
                token_hash=token_hash,
                token_prefix=raw[:8],
                scopes=",".join(scopes),
                is_active=True,
            ))
        self._invalidate(request)
        return raw, token_id

    def revoke(self, request: Request, token_id: str) -> None:
        from core.database import ApiToken, get_db_session

        with get_db_session() as db:
            row = db.query(ApiToken).filter(ApiToken.id == token_id).first()
            if row is not None:
                db.delete(row)
        self._invalidate(request)

    def token_active(self, request: Request, token_id: str) -> bool:
        from core.database import ApiToken, get_db_session

        with get_db_session() as db:
            row = db.query(ApiToken).filter(ApiToken.id == token_id).first()
            return bool(row is not None and row.is_active)

    def _invalidate(self, request: Request) -> None:
        inv = getattr(request.app.state, "invalidate_token_cache", None)
        if inv:
            inv()


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _consent_html(txn_id: str, client_name: str, user: str = "", redirect_uri: str = "", nonce: str = "") -> str:
    """Consent page in the login page's look: same card, logo, font and saved theme palette."""
    name = html.escape(client_name or "An MCP client")
    txn = html.escape(txn_id)
    who = html.escape(user)
    host = html.escape(urlparse(redirect_uri).netloc)
    n = html.escape(nonce, quote=True)
    account = f'<p class="note">Signed in as <strong>{who}</strong></p>' if who else ""
    returns = f'<p class="note">You will return to <strong>{host}</strong></p>' if host else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Odysseus — Connect</title>
<script nonce="{n}">
try {{
  var t = JSON.parse(localStorage.getItem('odysseus-theme')), s = document.documentElement.style;
  if (t && t.colors) {{
    var c = t.colors, a = c.advanced || {{}};
    ['bg','fg','panel','border','red'].forEach(function(k) {{ if (c[k]) s.setProperty('--' + k, c[k]); }});
    if (a.brandColor) s.setProperty('--brand-color', a.brandColor);
  }}
}} catch (e) {{}}
</script>
<style>
@font-face {{ font-family: 'Fira Code'; font-weight: 400; font-display: swap; src: url('../static/fonts/FiraCode-Regular.woff2') format('woff2'); }}
@font-face {{ font-family: 'Fira Code'; font-weight: 600; font-display: swap; src: url('../static/fonts/FiraCode-SemiBold.woff2') format('woff2'); }}
:root {{ --bg: #282c34; --fg: #9cdef2; --panel: #111; --border: #355a66; --red: #e06c75; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  font-family: 'Fira Code', monospace; background: var(--bg); color: var(--fg);
  display: flex; justify-content: center; align-items: flex-start;
  min-height: 100vh; min-height: 100dvh; padding-top: 15vh;
  background-image: radial-gradient(color-mix(in srgb, var(--fg) 5%, transparent) 1px, transparent 1px);
  background-size: 20px 20px; background-attachment: fixed;
}}
.card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 2rem; width: 360px; max-width: 90vw; }}
.logo {{ text-align: center; margin-bottom: 1.5rem; }}
.logo span {{
  font-size: 2rem; font-weight: 600; letter-spacing: 0.04em;
  background: linear-gradient(135deg, var(--brand-color, var(--red)), color-mix(in srgb, var(--brand-color, var(--red)) 60%, var(--fg)));
  -webkit-background-clip: text; -webkit-text-fill-color: transparent; background-clip: text;
}}
.logo-boat {{ width: 1.6rem; height: 1.6rem; margin-right: 0.4rem; vertical-align: -0.15em; color: var(--red); }}
.ask {{ font-size: 0.95rem; line-height: 1.5; margin-bottom: 1rem; text-align: center; }}
.note {{ color: color-mix(in srgb, var(--fg) 60%, transparent); font-size: 0.8rem; margin-bottom: 0.5rem; text-align: center; }}
.actions {{ display: flex; flex-direction: column; gap: 0.6rem; margin-top: 1.5rem; }}
button {{
  width: 100%; padding: calc(0.7rem + 1px) 0.7rem calc(0.7rem - 1px); border-radius: 6px; font-size: 1rem;
  cursor: pointer; font-weight: 600; font-family: 'Fira Code', monospace;
  border: none; background: color-mix(in srgb, var(--red) 78%, #000); color: #fff;
}}
button:hover {{ background: color-mix(in srgb, var(--red) 66%, black); }}
button.secondary {{ background: transparent; color: var(--fg); border: 1px solid var(--border); }}
button.secondary:hover {{ background: color-mix(in srgb, var(--fg) 8%, transparent); }}
button:focus-visible {{ outline: 2px solid var(--red); outline-offset: 2px; }}
</style></head><body>
<main class="card">
<h1 class="logo"><svg class="logo-boat" viewBox="0 0 32 32" aria-hidden="true" focusable="false"><path d="M16 4L16 22L6 22Z" fill="currentColor"/><path d="M16 8L16 22L24 22Z" fill="currentColor" opacity="0.6"/><path d="M4 24Q10 20 16 24Q22 28 28 24" stroke="currentColor" stroke-width="2.5" fill="none" stroke-linecap="round"/></svg><span>Odysseus</span></h1>
<p class="ask"><strong>{name}</strong> wants to use your Odysseus account.</p>
{account}
{returns}
<form method="POST" action="continue" class="actions">
<input type="hidden" name="txn" value="{txn}">
<button type="submit" name="allow" value="yes" autofocus>Allow</button>
<button type="submit" name="allow" value="no" class="secondary">Deny</button>
</form>
</main>
</body></html>"""


def build_routes(deps: Any | None = None, data_dir: Path | None = None) -> list[Route]:
    deps = deps or ProductionDeps()
    store = Store(data_dir or _data_dir())

    def _login_redirect(request: Request, txn_id: str) -> RedirectResponse:
        # Same prefix rule as core.middleware.with_asgi_root_path. Inlined so
        # this module does not import core (that package loads the whole app).
        root_path = request.scope.get("root_path", "")
        nxt = "/oauth/continue?" + urlencode({"txn": txn_id})
        path = "/login?" + urlencode({"next": nxt})
        if isinstance(root_path, str) and root_path:
            path = f"{root_path.rstrip('/')}{path}"
        return RedirectResponse(path, status_code=302, headers={"Cache-Control": "no-store"})

    def _consent(request: Request, txn_id: str, client: dict, user: str, redirect_uri: str) -> HTMLResponse:
        nonce = getattr(request.state, "csp_nonce", "") or ""
        return HTMLResponse(_consent_html(txn_id, client.get("client_name", ""), user, redirect_uri, nonce))

    async def metadata(request: Request) -> Response:
        issuer = deps.issuer(request).rstrip("/")
        parsed = urlparse(issuer)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            return _oauth_error("server_error", "Public origin is not configured", 500)
        body = {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "registration_endpoint": f"{issuer}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["mcp", *MCP_SCOPES],
        }
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def register(request: Request) -> Response:
        try:
            payload = await request.json()
        except Exception:
            return _oauth_error("invalid_client_metadata", "JSON body required")
        if not isinstance(payload, dict):
            return _oauth_error("invalid_client_metadata", "JSON object required")
        uris = payload.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 8:
            return _oauth_error("invalid_client_metadata", "redirect_uris required")
        if any(not isinstance(u, str) or not redirect_uri_allowed(u) for u in uris):
            return _oauth_error("invalid_redirect_uri", "redirect_uri must be https, or http on localhost")
        method = payload.get("token_endpoint_auth_method") or "none"
        if method != "none":
            return _oauth_error("invalid_client_metadata", "Only public clients (token_endpoint_auth_method none) are accepted")
        name = str(payload.get("client_name") or "MCP client")[:100]
        client_id = secrets.token_urlsafe(24)
        record = {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "client_id_issued_at": int(time.time()),
        }
        if not store.register(record):
            return _oauth_error("invalid_client_metadata", "Client registration limit reached")
        return JSONResponse(record, status_code=201, headers={"Cache-Control": "no-store"})

    async def authorize(request: Request) -> Response:
        client_id = request.query_params.get("client_id", "")
        redirect_uri = request.query_params.get("redirect_uri", "")
        client = store.client(client_id)
        if client is None or redirect_uri not in client.get("redirect_uris", []):
            return _oauth_error("invalid_request", "Unknown client or redirect_uri")
        if request.query_params.get("response_type", "code") != "code":
            return _oauth_error("unsupported_response_type", "Only code is supported")
        method = request.query_params.get("code_challenge_method", "")
        challenge = request.query_params.get("code_challenge", "")
        if method != "S256" or not challenge:
            return _oauth_error("invalid_request", "PKCE S256 is required")
        scopes = _grant_scopes(request.query_params.get("scope"))
        if scopes is None:
            return _oauth_error("invalid_scope", "Unknown scope")
        state = request.query_params.get("state", "")
        if len(state) > 512:
            return _oauth_error("invalid_request", "state is too long")
        txn_id = secrets.token_urlsafe(24)
        store.put_txn(txn_id, {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "scopes": scopes,
            "state": state,
            "resource": request.query_params.get("resource", ""),
            "expires_at": time.time() + TXN_EXPIRES,
        })
        user = deps.current_user(request)
        if not user:
            return _login_redirect(request, txn_id)
        return _consent(request, txn_id, client, user, redirect_uri)

    async def continue_flow(request: Request) -> Response:
        if request.method == "GET":
            txn_id = request.query_params.get("txn", "")
        else:
            form = await request.form()
            txn_id = str(form.get("txn") or "")
        txn = store.txn(txn_id)
        if txn is None:
            return _oauth_error("invalid_request", "Authorization request expired. Start again from the client.")
        user = deps.current_user(request)
        if not user:
            return _login_redirect(request, txn_id)
        client = store.client(txn["client_id"])
        if client is None:
            return _oauth_error("invalid_client", "Client is no longer registered")
        if request.method == "GET":
            return _consent(request, txn_id, client, user, txn["redirect_uri"])
        form = await request.form()
        allow = str(form.get("allow") or "")
        store.pop_txn(txn_id)
        if allow != "yes":
            q = urlencode({"error": "access_denied", "state": txn.get("state", "")})
            return RedirectResponse(f"{txn['redirect_uri']}?{q}", status_code=302,
                                    headers={"Cache-Control": "no-store"})
        code = secrets.token_urlsafe(32)
        store.put_code(code, {
            "client_id": txn["client_id"],
            "redirect_uri": txn["redirect_uri"],
            "code_challenge": txn["code_challenge"],
            "scopes": txn["scopes"],
            "user": user,
            "resource": txn.get("resource") or "",
            "expires_at": time.time() + CODE_EXPIRES,
        })
        q = urlencode({"code": code, "state": txn.get("state", "")})
        return RedirectResponse(f"{txn['redirect_uri']}?{q}", status_code=302,
                                headers={"Cache-Control": "no-store"})

    def _issue(request: Request, user: str, client: dict, scopes: list[str]) -> JSONResponse | None:
        name = f"MCP {client.get('client_name') or 'client'}"
        try:
            raw, token_id = deps.mint(request, user, name, scopes)
        except Exception:
            return _oauth_error("server_error", "Could not issue a token", 500)
        refresh = secrets.token_urlsafe(32)
        store.put_refresh(refresh, {
            "client_id": client["client_id"],
            "token_id": token_id,
            "user": user,
            "scopes": scopes,
            "expires_at": time.time() + REFRESH_TOKEN_EXPIRES,
        })
        return JSONResponse(
            {
                "access_token": raw,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_EXPIRES,
                "refresh_token": refresh,
                "scope": " ".join(scopes),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def token(request: Request) -> Response:
        form = await request.form()
        grant = str(form.get("grant_type") or "")
        client_id = str(form.get("client_id") or "")
        client = store.client(client_id)
        if client is None:
            return _oauth_error("invalid_client", "Unknown client", 401)
        if grant == "authorization_code":
            code = str(form.get("code") or "")
            record = store.pop_code(code)
            if record is None or record.get("expires_at", 0) < time.time():
                return _oauth_error("invalid_grant", "Authorization code is invalid or expired")
            if record["client_id"] != client_id or record["redirect_uri"] != str(form.get("redirect_uri") or ""):
                return _oauth_error("invalid_grant", "Authorization code does not match this client")
            if not _pkce_s256(str(form.get("code_verifier") or ""), record["code_challenge"]):
                return _oauth_error("invalid_grant", "PKCE verification failed")
            issued = _issue(request, record["user"], client, list(record["scopes"]))
            return issued or _oauth_error("server_error", "Could not issue a token", 500)
        if grant == "refresh_token":
            presented = str(form.get("refresh_token") or "")
            row = store.pop_refresh(presented)
            if row is None or row.get("client_id") != client_id or row.get("expires_at", 0) < time.time():
                return _oauth_error("invalid_grant", "Refresh token is invalid or expired")
            if not deps.token_active(request, row["token_id"]):
                return _oauth_error("invalid_grant", "Access token was revoked")
            issued = _issue(request, row["user"], client, list(row["scopes"]))
            if getattr(issued, "status_code", 500) != 200:
                store.put_refresh(presented, row)
                return issued
            deps.revoke(request, row["token_id"])
            return issued
        return _oauth_error("unsupported_grant_type", "unsupported grant_type")

    return [
        Route("/.well-known/oauth-authorization-server", endpoint=metadata, methods=["GET"]),
        Route("/oauth/register", endpoint=register, methods=["POST"]),
        Route("/oauth/authorize", endpoint=authorize, methods=["GET"]),
        Route("/oauth/continue", endpoint=continue_flow, methods=["GET", "POST"]),
        Route("/oauth/token", endpoint=token, methods=["POST"]),
    ]


def install(app, deps: Any | None = None, data_dir: Path | None = None) -> None:
    app.router.routes[:0] = build_routes(deps, data_dir)
