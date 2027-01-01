"""Remote access to /mcp over OAuth. With `server.oauth` set, a request that arrives for the public hostname (or
through a reverse proxy) reaches only /mcp and the RFC 9728 metadata, and only with a bearer token the configured
identity provider signed. The token's groups pick a role: operators get every tool, the queue role can look and
queue but cannot start a print, waive a check, say the bed is clear or change stock. Requests on the local network
are untouched; they keep the PRINT_WARDEN_TOKEN rule.

With `server.oauth.pages`, the public hostname also serves the pages a person uses (`PAGE_PATHS`) behind a browser
sign-in with the same provider (`BrowserLogin`: authorization code with PKCE and a signed state). Only an account
in an operator group gets a session, an HMAC cookie for `SESSION_S`, and the page then still asks for the operator
password like on the LAN. `/ntfy/tap` is served there too: it carries its own signed one-time token."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from mcp import types
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import OAuthConfig

log = logging.getLogger("print_warden.remote")

SCOPE_KEY = "print_warden.caller"
METADATA_PATH = "/.well-known/oauth-protected-resource"
PROXY_HEADERS = (b"forwarded", b"x-forwarded-for", b"cf-connecting-ip")
ALGORITHMS = ("RS256", "ES256")
PAGE_PATHS = (
    "/status",
    "/history",
    "/health",
    "/inbox",
    "/stage",
    "/spools",
    "/queue",
    "/signin",
    "/signout",
)
CALLBACK = "/oauth/callback"
SESSION = "pw_remote"
LOGIN = "pw_login"
SESSION_S = 8 * 3600
LOGIN_S = 600

QUEUE_TOOLS = frozenset(
    {
        "list_printers", "print_status", "get_events", "get_snapshot", "bed_status", "check_bed", "loaded_material",
        "list_spools", "batch_status", "list_saved_batches", "model_page", "queue", "model_history", "print_history",
        "printer_stats", "list_jobs", "job_status", "plan_week", "weekly_digest", "upkeep_status",
        "send_model", "submit_job", "submit_split", "submit_batch", "save_batch", "queue_saved_batch", "reprint", "request_start",
        "offer_next",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Caller:
    subject: str
    name: str
    role: str  # "operator" or "queue"


class Denied(Exception):
    def __init__(self, status: int, error: str, detail: str):
        super().__init__(detail)
        self.status, self.error, self.detail = status, error, detail


KeyResolver = Callable[[str], Any]


class TokenChecker:
    """Turns a bearer token into a Caller, or raises Denied. The signing key comes from the provider's JWKS."""

    def __init__(self, cfg: OAuthConfig, key_for: KeyResolver | None = None):
        self.cfg = cfg
        self._key_for = key_for
        self._jwks: jwt.PyJWKClient | None = None

    def _signing_key(self, token: str) -> Any:
        if self._key_for:
            return self._key_for(token)
        if self._jwks is None:
            url = self.cfg.jwks_url
            if not url:
                well_known = (
                    self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration"
                )
                with urllib.request.urlopen(well_known, timeout=10) as r:
                    url = json.load(r)["jwks_uri"]
            self._jwks = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)
        return self._jwks.get_signing_key_from_jwt(token).key

    def check(self, token: str) -> Caller:
        try:
            claims = jwt.decode(
                token,
                self._signing_key(token),
                algorithms=list(ALGORITHMS),
                audience=self.cfg.audience,
                issuer=self.cfg.issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as e:
            raise Denied(401, "invalid_token", f"token rejected: {e}") from e
        except Exception as e:
            raise Denied(
                401, "invalid_token", f"could not verify the token: {e}"
            ) from e
        groups = claims.get(self.cfg.groups_claim) or []
        groups = {groups} if isinstance(groups, str) else set(groups)
        if groups & set(self.cfg.operator_groups):
            role = "operator"
        elif groups & set(self.cfg.queue_groups):
            role = "queue"
        else:
            raise Denied(
                403,
                "insufficient_scope",
                "this account is in no group that may use the print warden",
            )
        name = claims.get("preferred_username") or claims.get("name") or claims["sub"]
        return Caller(subject=str(claims["sub"]), name=str(name), role=role)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class BrowserLogin:
    """The browser sign-in for the pages on the public hostname: the provider's authorization code flow with PKCE,
    a state bound to a short-lived signed cookie, and a session cookie for an operator."""

    def __init__(
        self,
        cfg: OAuthConfig,
        checker: TokenChecker,
        key: bytes,
        origin: str,
        client: httpx.AsyncClient | None = None,
        discovery: dict[str, Any] | None = None,
    ):
        self.cfg, self.checker, self.key, self.origin = cfg, checker, key, origin
        self._c = client
        self._discovery = discovery

    def _sign(self, data: dict[str, Any]) -> str:
        body = _b64(json.dumps(data, separators=(",", ":")).encode())
        return (
            body
            + "."
            + _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        )

    def _open(self, value: str | None) -> dict[str, Any] | None:
        body, _, sig = (value or "").partition(".")
        want = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        if not (body and sig and hmac.compare_digest(sig, want)):
            return None
        try:
            data = json.loads(_unb64(body))
        except ValueError:
            return None
        return (
            data
            if isinstance(data, dict) and data.get("exp", 0) >= time.time()
            else None
        )

    def session(self, request: Request) -> Caller | None:
        data = self._open(request.cookies.get(SESSION))
        if not data or data.get("role") != "operator":
            return None
        return Caller(subject=str(data["sub"]), name=str(data["name"]), role="operator")

    def _endpoints(self) -> tuple[str, str]:
        if self.cfg.authorize_url and self.cfg.token_url:
            return self.cfg.authorize_url, self.cfg.token_url
        if self._discovery is None:
            well_known = (
                self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration"
            )
            with urllib.request.urlopen(well_known, timeout=10) as r:
                self._discovery = json.load(r)
        d = self._discovery
        return (
            self.cfg.authorize_url or str(d["authorization_endpoint"]),
            self.cfg.token_url or str(d["token_endpoint"]),
        )

    async def start(self, target: str) -> Response:
        """Send the browser to the provider; it comes back to `CALLBACK` and then to `target`."""
        authorize, _ = await asyncio.to_thread(self._endpoints)
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(24)
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        q = urlencode(
            {
                "response_type": "code",
                "client_id": self.cfg.client_id or "",
                "redirect_uri": self.origin + CALLBACK,
                "scope": " ".join(self.cfg.scopes),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        out = RedirectResponse(f"{authorize}?{q}", status_code=303)
        out.set_cookie(
            LOGIN,
            self._sign(
                {
                    "state": state,
                    "verifier": verifier,
                    "next": target,
                    "exp": time.time() + LOGIN_S,
                }
            ),
            max_age=LOGIN_S,
            httponly=True,
            secure=True,
            samesite="lax",
            path=CALLBACK,
        )
        return out

    async def callback(self, request: Request) -> Response:
        login = self._open(request.cookies.get(LOGIN))
        state = request.query_params.get("state")
        code = request.query_params.get("code")
        if not (
            login and state and code and hmac.compare_digest(state, str(login["state"]))
        ):
            return PlainTextResponse(
                "sign-in expired or not started here; open the page again",
                status_code=400,
            )
        _, token_url = await asyncio.to_thread(self._endpoints)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.origin + CALLBACK,
            "client_id": self.cfg.client_id or "",
            "code_verifier": str(login["verifier"]),
        }
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret
        c = self._c or httpx.AsyncClient(timeout=15)
        try:
            r = await c.post(token_url, data=form)
            r.raise_for_status()
            access = str(r.json().get("access_token") or "")
        except (httpx.HTTPError, ValueError) as e:
            log.warning("browser sign-in: token exchange failed: %s", e)
            return PlainTextResponse(
                "the identity provider did not issue a token", status_code=502
            )
        finally:
            if self._c is None:
                await c.aclose()
        try:
            caller = await asyncio.to_thread(self.checker.check, access)
        except Denied as e:
            return PlainTextResponse(e.detail, status_code=e.status)
        if caller.role != "operator":
            return PlainTextResponse(
                "the pages are for operators only", status_code=403
            )
        target = str(login.get("next") or "/status")
        if not target.startswith("/") or target.startswith("//"):
            target = "/status"
        out = RedirectResponse(target, status_code=303)
        out.set_cookie(
            SESSION,
            self._sign(
                {
                    "sub": caller.subject,
                    "name": caller.name,
                    "role": caller.role,
                    "exp": time.time() + SESSION_S,
                }
            ),
            max_age=SESSION_S,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        out.delete_cookie(LOGIN, path=CALLBACK)
        log.info("browser sign-in on the public hostname: %s", caller.name)
        return out


class RemoteGate:
    """Sends remote requests through the OAuth rules and everything else to `local` unchanged."""

    def __init__(
        self,
        local: ASGIApp,
        app: ASGIApp,
        cfg: OAuthConfig,
        checker: TokenChecker | None = None,
        login: BrowserLogin | None = None,
    ):
        self.local, self.app, self.cfg = local, app, cfg
        self.checker = checker or TokenChecker(cfg)
        self.login = login
        parts = urlsplit(cfg.resource)
        self.host = (parts.hostname or "").lower()
        self.path = parts.path.rstrip("/") or "/mcp"
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.metadata_url = f"{self.origin}{METADATA_PATH}{self.path}"

    def is_remote(self, scope: Scope) -> bool:
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1").split(":")[0].lower()
        return host == self.host or any(h in headers for h in PROXY_HEADERS)

    def metadata(self) -> dict[str, Any]:
        return {
            "resource": self.cfg.resource,
            "authorization_servers": [self.cfg.issuer],
            "scopes_supported": list(self.cfg.scopes),
            "bearer_methods_supported": ["header"],
            "resource_name": "print-warden",
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.is_remote(scope):
            await self.local(scope, receive, send)
            return
        path = scope["path"].rstrip("/")
        if path in (METADATA_PATH, METADATA_PATH + self.path):
            await JSONResponse(
                self.metadata(), headers={"Access-Control-Allow-Origin": "*"}
            )(scope, receive, send)
            return
        if self.login and path != self.path:
            await self._page(scope, receive, send)
            return
        if path != self.path:
            await JSONResponse({"error": "not_found"}, status_code=404)(
                scope, receive, send
            )
            return
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        if not auth.lower().startswith("bearer "):
            await self._deny(
                Denied(401, "", "sign in to use the print warden"), scope, receive, send
            )
            return
        try:
            caller = await asyncio.to_thread(self.checker.check, auth[7:].strip())
        except Denied as e:
            log.warning("remote request refused: %s", e.detail)
            await self._deny(e, scope, receive, send)
            return
        scope[SCOPE_KEY] = caller
        await self.app(scope, receive, send)

    async def _page(self, scope: Scope, receive: Receive, send: Send) -> None:
        """A page on the public hostname: the callback, a tap token, or a page for an operator's browser session."""
        assert self.login
        path = scope["path"]
        request = Request(scope, receive)
        if path == CALLBACK:
            await (await self.login.callback(request))(scope, receive, send)
            return
        if path in (
            "/",
            "/ntfy/tap",
        ):  # "/" only leads to /status, which needs the session
            await self.local(scope, receive, send)
            return
        page = path.startswith("/files/") or any(
            path == p or path.startswith(p + "/") for p in PAGE_PATHS
        )
        if not page:
            await JSONResponse({"error": "not_found"}, status_code=404)(
                scope, receive, send
            )
            return
        caller = self.login.session(request)
        if caller:
            scope[SCOPE_KEY] = caller
            await self.local(scope, receive, send)
            return
        if scope.get("method") == "GET" and not path.startswith("/files/"):
            target = path + (
                f"?{scope['query_string'].decode()}"
                if scope.get("query_string")
                else ""
            )
            await (await self.login.start(target))(scope, receive, send)
            return
        await JSONResponse({"error": "sign in first"}, status_code=401)(
            scope, receive, send
        )

    async def _deny(
        self, e: Denied, scope: Scope, receive: Receive, send: Send
    ) -> None:
        challenge = f'Bearer resource_metadata="{self.metadata_url}"'
        if e.error:
            challenge += f', error="{e.error}", error_description="{e.detail}"'
        body = {"error": e.error or "unauthorized", "error_description": e.detail}
        await JSONResponse(
            body, status_code=e.status, headers={"WWW-Authenticate": challenge}
        )(scope, receive, send)


def install_tool_gate(mcp: FastMCP) -> None:
    """Hide and refuse the tools a remote caller's role does not include. Local callers see everything."""
    server = mcp._mcp_server
    list_tools = server.request_handlers[types.ListToolsRequest]
    call_tool = server.request_handlers[types.CallToolRequest]

    def caller() -> Caller | None:
        try:
            request = server.request_context.request
        except LookupError:
            return None
        found = getattr(request, "scope", {}).get(SCOPE_KEY)
        return found if isinstance(found, Caller) else None

    async def gated_list(req: types.ListToolsRequest) -> types.ServerResult:
        result = await list_tools(req)
        who = caller()
        if (
            who is None
            or who.role == "operator"
            or not isinstance(result.root, types.ListToolsResult)
        ):
            return result
        allowed = [t for t in result.root.tools if t.name in QUEUE_TOOLS]
        return types.ServerResult(result.root.model_copy(update={"tools": allowed}))

    async def gated_call(req: types.CallToolRequest) -> types.ServerResult:
        who = caller()
        if who is not None:
            name = req.params.name
            if who.role != "operator" and name not in QUEUE_TOOLS:
                log.warning("remote %s (%s) was refused %s", who.name, who.role, name)
                text = f"{name} is for the operator. This account can look at printers and jobs and queue prints."
                return types.ServerResult(
                    types.CallToolResult(
                        content=[types.TextContent(type="text", text=text)],
                        isError=True,
                    )
                )
            log.info("remote %s (%s) called %s", who.name, who.role, name)
        return await call_tool(req)

    server.request_handlers[types.ListToolsRequest] = gated_list
    server.request_handlers[types.CallToolRequest] = gated_call
