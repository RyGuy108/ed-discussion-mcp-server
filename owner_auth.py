"""Single-owner OAuth for the hosted (streamable HTTP) mode.

The server is its own OAuth 2.1 authorization server, built on the MCP SDK's auth routes
(discovery metadata, dynamic client registration, S256 PKCE, token endpoint). The only
person who can approve a sign-in is the owner, who types ED_MCP_OWNER_PASSWORD on the
server's own sign-in page.

Clients, authorization codes and tokens are HMAC-signed and carry their own data, so they
survive restarts and scale-to-zero hosts without a database. The signing key is derived
from the owner password and the public URL: changing the password signs everything out.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from collections import deque
from urllib.parse import urlsplit

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

SCOPE = "ed:read"
LOGIN_PATH = "/login"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
MIN_PASSWORD = 16

REQUEST_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
MAX_FAILURES = 5
LOCKOUT_WINDOW = 15 * 60
MAX_CLIENT_ID = 2048


class OwnerAuthError(Exception):
    """Hosted mode is misconfigured."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def redirect_allowed(uri: str, extra: frozenset[str] = frozenset()) -> bool:
    """Claude's hosted callback, a Claude Code style loopback callback, or an explicit extra."""
    if uri == CLAUDE_CALLBACK or uri in extra:
        return True
    parts = urlsplit(uri)
    host = f"[{parts.hostname}]" if parts.hostname and ":" in parts.hostname else parts.hostname
    return (parts.scheme == "http" and host in LOOPBACK_HOSTS and not parts.username
            and not parts.password and not parts.query and not parts.fragment)


class OwnerOAuthProvider:
    """OAuthAuthorizationServerProvider for one owner, with stateless signed artifacts."""

    def __init__(self, public_url: str, password: str, extra_redirects: frozenset[str] = frozenset(),
                 clock=time.time):
        public_url = public_url.rstrip("/")
        parts = urlsplit(public_url)
        local = parts.hostname in {"localhost", "127.0.0.1"}
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise OwnerAuthError("ED_MCP_PUBLIC_URL must be an https:// URL.")
        if parts.path or parts.query or parts.fragment:
            raise OwnerAuthError("ED_MCP_PUBLIC_URL must be the bare origin, e.g. https://example.run.app")
        if len(password) < MIN_PASSWORD:
            raise OwnerAuthError(f"ED_MCP_OWNER_PASSWORD must be at least {MIN_PASSWORD} characters.")
        self.public_url = public_url
        self.resource = f"{public_url}/mcp"
        self.extra_redirects = extra_redirects
        self._password = hashlib.sha256(password.encode()).digest()
        self._key = hashlib.scrypt(password.encode(), salt=f"ed-mcp:{public_url}".encode(),
                                   n=2**14, r=8, p=1, dklen=32)
        self._clock = clock
        self._used: dict[str, float] = {}
        self._failures: deque[float] = deque()

    # Signed artifacts -------------------------------------------------------------------

    def _sign(self, kind: str, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        mac = hmac.new(self._key, f"{kind}.{body}".encode(), hashlib.sha256).digest()
        return f"{kind}.{body}.{_b64(mac)}"

    def _open(self, kind: str, token: str | None) -> dict | None:
        if not token or len(token) > 8192:
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != kind:
            return None
        try:
            mac = _unb64(parts[2])
            expected = hmac.new(self._key, f"{kind}.{parts[1]}".encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(mac, expected):
                return None
            payload = json.loads(_unb64(parts[1]))
        except (ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        exp = payload.get("exp")
        if exp is not None and (not isinstance(exp, (int, float)) or exp < self._clock()):
            return None
        return payload

    def _once(self, jti: str, exp: float) -> bool:
        """Best-effort single use within this process (codes and rotated refresh tokens)."""
        now = self._clock()
        for key in [k for k, v in self._used.items() if v < now]:
            del self._used[key]
        if jti in self._used:
            return False
        self._used[jti] = exp
        return True

    def _secret_for(self, client_id: str) -> str:
        return _b64(hmac.new(self._key, f"client-secret.{client_id}".encode(), hashlib.sha256).digest())

    # Clients ----------------------------------------------------------------------------

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > 5 or not all(redirect_allowed(u, self.extra_redirects) for u in uris):
            raise RegistrationError("invalid_redirect_uri",
                                    "Only Claude's callback or a loopback callback can register.")
        if client_info.scope and set(client_info.scope.split()) - {SCOPE}:
            raise RegistrationError("invalid_client_metadata", f"The only scope is {SCOPE}.")
        payload = {
            "r": uris,
            "a": client_info.token_endpoint_auth_method or "client_secret_post",
            "g": list(client_info.grant_types),
            "n": (client_info.client_name or "")[:80],
            "iat": int(self._clock()),
        }
        client_id = self._sign("c", payload)
        if len(client_id) > MAX_CLIENT_ID:
            raise RegistrationError("invalid_client_metadata", "Client metadata is too large.")
        client_info.client_id = client_id
        client_info.scope = SCOPE
        client_info.client_secret_expires_at = None
        if payload["a"] != "none":
            client_info.client_secret = self._secret_for(client_id)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        payload = self._open("c", client_id)
        if payload is None:
            return None
        try:
            uris = [str(u) for u in payload["r"]]
            if not all(redirect_allowed(u, self.extra_redirects) for u in uris):
                return None
            return OAuthClientInformationFull(
                client_id=client_id,
                client_secret=None if payload["a"] == "none" else self._secret_for(client_id),
                client_id_issued_at=payload["iat"],
                redirect_uris=uris,
                token_endpoint_auth_method=payload["a"],
                grant_types=payload["g"],
                client_name=payload["n"] or None,
                scope=SCOPE,
            )
        except (KeyError, TypeError, ValueError):
            return None

    # Authorization ----------------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request = self._sign("q", {
            "c": client.client_id,
            "r": str(params.redirect_uri),
            "x": params.redirect_uri_provided_explicitly,
            "pk": params.code_challenge,
            "s": params.state,
            "res": params.resource,
            "exp": int(self._clock()) + REQUEST_TTL,
        })
        return construct_redirect_uri(f"{self.public_url}{LOGIN_PATH}", request=request)

    def _locked(self) -> bool:
        now = self._clock()
        while self._failures and self._failures[0] < now - LOCKOUT_WINDOW:
            self._failures.popleft()
        return len(self._failures) >= MAX_FAILURES

    def _page(self, request_token: str, redirect_uri: str, client_name: str | None,
              message: str = "", status: int = 200) -> HTMLResponse:
        parts = urlsplit(redirect_uri)
        host = parts.netloc
        # The POST answers with a redirect to the client's callback, and browsers
        # apply form-action to that redirect, so the callback origin must be allowed.
        callback_origin = f"{parts.scheme}://{parts.netloc}"
        who = html.escape(client_name or "An MCP client")
        notice = f'<p class="err">{html.escape(message)}</p>' if message else ""
        body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in to Ed Discussion MCP</title>
<style>body{{font:16px system-ui,sans-serif;max-width:28rem;margin:4rem auto;padding:0 1rem}}
input,button{{font:inherit;padding:.5rem;width:100%;box-sizing:border-box;margin-top:.5rem}}
.err{{color:#b00020}}code{{background:#eee;padding:0 .2rem}}</style></head><body>
<h1>Ed Discussion MCP</h1>
<p>{who} wants read-only access to your Ed Discussion data through this server.</p>
<p>After you sign in you go back to <code>{html.escape(host)}</code>. Only continue if you started this.</p>
{notice}
<form method="post" action="{LOGIN_PATH}">
<input type="hidden" name="request" value="{html.escape(request_token)}">
<label>Owner password<input type="password" name="password" autocomplete="current-password" required autofocus></label>
<button type="submit">Allow read-only access</button>
</form></body></html>"""
        return HTMLResponse(body, status_code=status, headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; "
                                        f"form-action 'self' {callback_origin}; frame-ancestors 'none'"),
            "Referrer-Policy": "no-referrer",
        })

    async def login(self, request: Request) -> Response:
        """GET shows the owner sign-in page; POST checks the password and issues a code."""
        if request.method == "GET":
            token = request.query_params.get("request")
            req = self._open("q", token)
            if req is None:
                return HTMLResponse("This sign-in link expired. Start again from your MCP client.",
                                    status_code=400)
            client = await self.get_client(req["c"])
            return self._page(token, req["r"], client.client_name if client else None)

        form = await request.form()
        token = str(form.get("request") or "")
        req = self._open("q", token)
        if req is None:
            return HTMLResponse("This sign-in link expired. Start again from your MCP client.",
                                status_code=400)
        client = await self.get_client(req["c"])
        if client is None:
            return HTMLResponse("Unknown client. Start again from your MCP client.", status_code=400)
        if self._locked():
            return self._page(token, req["r"], client.client_name,
                              "Too many wrong passwords. Try again in 15 minutes.", 429)
        given = hashlib.sha256(str(form.get("password") or "").encode()).digest()
        if not hmac.compare_digest(given, self._password):
            self._failures.append(self._clock())
            return self._page(token, req["r"], client.client_name, "Wrong password.", 401)

        code = self._sign("a", {**req, "j": secrets.token_urlsafe(16),
                                "exp": int(self._clock()) + CODE_TTL})
        return RedirectResponse(construct_redirect_uri(req["r"], code=code, state=req["s"]),
                                status_code=302, headers={"Cache-Control": "no-store"})

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        p = self._open("a", authorization_code)
        if p is None or p.get("c") != client.client_id:
            return None
        return AuthorizationCode(code=authorization_code, scopes=[SCOPE], expires_at=p["exp"],
                                 client_id=p["c"], code_challenge=p["pk"], redirect_uri=AnyUrl(p["r"]),
                                 redirect_uri_provided_explicitly=p["x"], resource=p.get("res"),
                                 subject="owner")

    def _issue(self, client_id: str) -> OAuthToken:
        now = int(self._clock())
        access = self._sign("t", {"c": client_id, "aud": self.resource, "exp": now + ACCESS_TTL})
        refresh = self._sign("r", {"c": client_id, "j": secrets.token_urlsafe(16),
                                   "exp": now + REFRESH_TTL})
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=SCOPE, refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        p = self._open("a", authorization_code.code)
        if p is None or not self._once(p["j"], p["exp"]):
            raise TokenError("invalid_grant", "Authorization code was already used or expired.")
        if p.get("res") not in (None, self.resource):
            raise TokenError("invalid_grant", "Authorization code is for a different resource.")
        return self._issue(client.client_id)

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        p = self._open("r", refresh_token)
        if p is None or p.get("c") != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=p["c"], scopes=[SCOPE],
                            expires_at=p["exp"], subject="owner")

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        p = self._open("r", refresh_token.token)
        if p is None or not self._once(p["j"], p["exp"]):
            raise TokenError("invalid_grant", "Refresh token was already used or expired.")
        if set(scopes) - {SCOPE}:
            raise TokenError("invalid_scope", f"The only scope is {SCOPE}.")
        return self._issue(client.client_id)

    async def load_access_token(self, token: str) -> AccessToken | None:
        p = self._open("t", token)
        if p is None or p.get("aud") != self.resource:
            return None
        return AccessToken(token=token, client_id=p["c"], scopes=[SCOPE], expires_at=p["exp"],
                           resource=self.resource, subject="owner")

    async def revoke_token(self, token) -> None:  # revocation endpoint is not enabled
        return None
