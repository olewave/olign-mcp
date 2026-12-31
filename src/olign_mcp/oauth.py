"""Sign-in for the chat apps (claude.ai, ChatGPT), which add a remote MCP server only through OAuth.

It is OAuth 2.1 with PKCE, where the sign-in page asks for the caller's Olign API key and checks
it for free. The access token is that key sealed with the server's secret (Fernet), so the server
still stores no keys. A token works until its key is deleted in the dashboard, and a new
OLIGN_MCP_OAUTH_SECRET signs everyone out. Only the apps' registrations (client id, name and
redirect URIs) are kept, under OLIGN_MCP_CACHE/oauth.

The SDK's handlers do the protocol: discovery, registration, the authorize checks, and the
token endpoint with its PKCE, expiry and redirect checks. They sit under the issuer's path
here, so nothing claims the root of api.olewave.com.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken,
                                      RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.routes import build_metadata, cors_middleware, create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

CODE_S = 300  # an authorization code is good for 5 minutes, once
SIGNIN_S = 900  # the sign-in page is good for 15
# Where an app may be sent back to after sign-in: the chat apps, and loopback for CLI and desktop
# clients. A redirect anywhere else is refused at registration, so a sign-in link made by
# someone else cannot send a key's code to their own site.
REDIRECT_HOSTS = {h.strip() for h in os.environ.get(
    "OLIGN_MCP_OAUTH_REDIRECT_HOSTS", "claude.ai,claude.com,chatgpt.com").split(",") if h.strip()}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
SAFE_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _redirect_ok(uri: str) -> bool:
    u = urlsplit(uri)
    return (u.scheme == "https" and u.hostname in REDIRECT_HOSTS) or (u.scheme == "http" and u.hostname in LOOPBACK)


class Provider:
    """The SDK's OAuthAuthorizationServerProvider, stateless except for app registrations."""

    def __init__(self, secret: str, issuer: str, store: Path, check_key: Callable[[str], Awaitable[None]]):
        self.fernet = Fernet(secret.encode())
        self.issuer = issuer.rstrip("/")
        self.store = store
        self.check_key = check_key

    def seal(self, kind: str, **data: Any) -> str:
        return self.fernet.encrypt(json.dumps({"t": kind, **data}).encode()).decode()

    def unseal(self, token: str, kind: str, ttl: int | None = None) -> dict[str, Any] | None:
        try:
            data = json.loads(self.fernet.decrypt(token.encode(), ttl=ttl))
        except (InvalidToken, ValueError):
            return None
        return data if data.get("t") == kind else None

    def _client_file(self, client_id: str) -> Path:
        return self.store / "clients" / f"{hashlib.sha256(client_id.encode()).hexdigest()[:32]}.json"

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        p = self._client_file(client_id)
        return OAuthClientInformationFull.model_validate_json(p.read_text()) if p.exists() else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not _redirect_ok(str(uri)):
                raise RegistrationError("invalid_redirect_uri", f"redirect_uri not allowed here: {uri}")
        # No refresh tokens are issued, so a client that asks for that grant (or takes the SDK's default)
        # still registers, without it. The SDK returns this same object, so the reply says so too.
        client_info.grant_types = [g for g in client_info.grant_types if g != "refresh_token"]
        p = self._client_file(client_info.client_id or "")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(client_info.model_dump_json())

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        r = self.seal("signin", c=client.client_id, p=params.model_dump(mode="json"))
        return f"{self.issuer}/signin?{urlencode({'r': r})}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        d = self.unseal(authorization_code, "code", CODE_S)
        if not d or d["c"] != client.client_id:
            return None
        p = d["p"]
        return AuthorizationCode(code=authorization_code, client_id=d["c"], expires_at=d["x"],
                                 scopes=p["scopes"] or [], code_challenge=p["code_challenge"],
                                 redirect_uri=p["redirect_uri"],
                                 redirect_uri_provided_explicitly=p["redirect_uri_provided_explicitly"],
                                 resource=p.get("resource"))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        used = self.store / "used-codes"
        used.mkdir(parents=True, exist_ok=True)
        for f in used.iterdir():  # a mark only matters while its code is still valid
            if time.time() - f.stat().st_mtime > CODE_S:
                f.unlink(missing_ok=True)
        try:
            (used / hashlib.sha256(authorization_code.code.encode()).hexdigest()).touch(exist_ok=False)
        except FileExistsError:
            raise TokenError("invalid_grant", "authorization code already used") from None
        d = self.unseal(authorization_code.code, "code", CODE_S)
        if not d:
            raise TokenError("invalid_grant", "authorization code expired")
        # ponytail: no expiry and no refresh token; deleting the key in the dashboard ends the token.
        # Add both if a policy ever wants tokens to lapse on their own.
        return OAuthToken(access_token=self.seal("access", k=d["k"], c=client.client_id),
                          scope=" ".join(authorization_code.scopes) or None)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        return None

    async def exchange_refresh_token(self, client, refresh_token, scopes):  # never reached: none are issued
        raise TokenError("invalid_grant", "this server issues no refresh tokens")

    async def load_access_token(self, token: str) -> AccessToken | None:
        """A sealed token from the sign-in, or a plain Olign API key as Claude Code and the APIs send it.
        A plain key is passed on as it is: the gateway decides, exactly as before."""
        d = self.unseal(token, "access")
        if not d and token.startswith("gAAAA"):  # one of ours that no longer opens: ask the app to sign in again
            return None
        key, client_id = (d["k"], d["c"]) if d else (token, "api-key")
        return AccessToken(token=token, client_id=client_id, scopes=[], claims={"olign_key": key},
                           subject=hashlib.sha256(key.encode()).hexdigest()[:16])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        pass  # revocation is not advertised

    async def verify_token(self, token: str) -> AccessToken | None:  # the SDK's TokenVerifier
        return await self.load_access_token(token)

    async def signin(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        r = str(form.get("r") or request.query_params.get("r", ""))
        s = self.unseal(r, "signin", SIGNIN_S)
        client = s and await self.get_client(s["c"])
        if not s or not client:
            return _page("This sign-in link has expired. Start again from your app.", status=400)
        p = s["p"]
        back = urlsplit(p["redirect_uri"]).hostname or ""
        name = client.client_name or back
        if request.method == "GET":
            return _page(None, name, back, r)
        key = str(form.get("key", "")).strip()
        try:
            if not key:
                raise ValueError("no key given")
            await self.check_key(key)
        except Exception as e:  # a bad key comes back from the gateway as 401
            return _page(f"Olign did not accept that key ({e}).", name, back, r, status=400)
        code = self.seal("code", k=key, c=s["c"], p=p, x=time.time() + CODE_S)
        return RedirectResponse(construct_redirect_uri(p["redirect_uri"], code=code, state=p.get("state"),
                                                       iss=self.issuer), 302, headers=SAFE_HEADERS)

    def routes(self) -> list[Route]:
        """The SDK's authorization-server routes, moved under the issuer's path, and the sign-in page.
        Discovery answers both where RFC 8414 puts it and where older clients look."""
        issuer = AnyHttpUrl(self.issuer)
        path = urlsplit(self.issuer).path
        options = ClientRegistrationOptions(enabled=True)
        metadata = build_metadata(issuer, None, options, RevocationOptions())
        metadata.authorization_response_iss_parameter_supported = True  # the redirect carries iss
        metadata.grant_types_supported = ["authorization_code"]  # no refresh tokens (see exchange_authorization_code)
        metadata.token_endpoint_auth_methods_supported = ["client_secret_post", "client_secret_basic", "none"]
        discovery = cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"])
        out = [Route(f"/.well-known/oauth-authorization-server{path}", discovery, methods=["GET", "OPTIONS"]),
               Route(f"{path}/.well-known/oauth-authorization-server", discovery, methods=["GET", "OPTIONS"]),
               Route(f"{path}/signin", self.signin, methods=["GET", "POST"])]
        for route in create_auth_routes(self, issuer, client_registration_options=options):
            if not route.path.startswith("/.well-known"):
                out.append(Route(path + route.path, route.endpoint, methods=route.methods))
        return out


def _page(error: str | None, name: str = "", back: str = "", r: str = "", status: int = 200) -> HTMLResponse:
    e = f'<p class="err">{html.escape(error)}</p>' if error else ""
    form = "" if not r else f"""
<p><b>{html.escape(name)}</b> wants to use Olign with your account. Paste an Olign API key. You can make one
under Profile, then API keys, at <a href="https://dashboard.olewave.com">dashboard.olewave.com</a>.</p>
<form method="post"><input type="hidden" name="r" value="{html.escape(r)}">
<input name="key" type="password" autocomplete="off" placeholder="gvk_..." required autofocus>
<button type="submit">Connect</button></form>
<p class="small">After you connect, you go back to {html.escape(back)}. Each alignment is billed to this key.
Delete the key in the dashboard to disconnect.</p>"""
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Connect to Olign</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;color:#1a1a1a}}
h1{{color:#0074DA;font-size:1.5rem}}input{{width:100%;padding:.6rem;font:inherit;box-sizing:border-box;margin:.5rem 0}}
button{{background:#0074DA;color:#fff;border:0;padding:.6rem 1.4rem;font:inherit;border-radius:4px;cursor:pointer}}
.err{{color:#b00020}}.small{{font-size:.875rem;color:#555}}</style></head>
<body><h1>Connect to Olign</h1>{e}{form}</body></html>""", status, headers=SAFE_HEADERS)
