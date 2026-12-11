"""Owner-only web version: session cookie, static UI and security headers.

The UI is served by the same FastAPI app as the API and, like the API, is bound to localhost
on the VPS: open it through an SSH tunnel. Sign-in uses ADMIN_API_KEY, or a one-time link the
bot sends to the owner (/web, valid 10 minutes). The browser then keeps only an HttpOnly,
SameSite=Strict cookie holding an expiry signed with that key, so rotating ADMIN_API_KEY signs
every browser out. API calls authenticated by the cookie must also carry the X-JobRadar-Web
header, which cross-site pages cannot send without CORS.
"""

import asyncio
import hashlib
import hmac
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse

from jobradar.schemas import WebLogin

SESSION_COOKIE = "jobradar_session"
WEB_HEADER = "X-JobRadar-Web"
SESSION_TTL_SECONDS = 7 * 24 * 3600
LOGIN_TTL_SECONDS = 600
USED_LOGINS_KEY = "web_login_tokens_used"
FAILED_LOGIN_DELAY_SECONDS = 1.0
STATIC = Path(__file__).with_name("static")
ASSETS = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
}
UI_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _signature(secret: str, expires: int) -> str:
    message = f"jobradar-web-session:{expires}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def issue_session(secret: str, now: float | None = None) -> str:
    expires = int((time.time() if now is None else now) + SESSION_TTL_SECONDS)
    return f"{expires}.{_signature(secret, expires)}"


def valid_session(token: str | None, secret: str, now: float | None = None) -> bool:
    if not token or len(token) > 100:
        return False
    expires, _, signature = token.partition(".")
    if not expires.isdigit() or len(expires) > 12:
        return False
    current = time.time() if now is None else now
    if not current < int(expires) <= current + SESSION_TTL_SECONDS + 60:
        return False
    return hmac.compare_digest(signature, _signature(secret, int(expires)))


def _login_signature(secret: str, expires: int, nonce: str) -> str:
    message = f"jobradar-web-login:{expires}:{nonce}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def issue_login_token(secret: str, now: float | None = None) -> str:
    """A short-lived sign-in token for the owner's Telegram chat (single use, see login)."""
    expires = int((time.time() if now is None else now) + LOGIN_TTL_SECONDS)
    nonce = secrets.token_urlsafe(12)
    return f"{expires}.{nonce}.{_login_signature(secret, expires, nonce)}"


def login_token_nonce(token: str, secret: str, now: float | None = None) -> tuple[str, int] | None:
    """(nonce, expiry) of a valid, unexpired token; None otherwise."""
    if len(token) > 200:
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[0].isdigit() or len(parts[0]) > 12:
        return None
    expires, nonce, signature = int(parts[0]), parts[1], parts[2]
    current = time.time() if now is None else now
    if not current < expires <= current + LOGIN_TTL_SECONDS + 60:
        return None
    if not hmac.compare_digest(signature, _login_signature(secret, expires, nonce)):
        return None
    return nonce, expires


def web_request(request: Request, secret: str) -> bool:
    """A same-origin UI request with a valid session cookie."""
    return request.headers.get(WEB_HEADER) == "1" and valid_session(
        request.cookies.get(SESSION_COOKIE), secret
    )


def install(app: FastAPI, admin_key, repository) -> None:
    """Add the UI routes; admin_key(request) and repository(request) give app resources."""

    async def redeem(request: Request, token: str, secret: str) -> bool:
        found = login_token_nonce(token, secret)
        if found is None:
            return False
        nonce, expires = found
        repo = repository(request)
        now = int(time.time())
        used = {
            k: v
            for k, v in (await repo.setting(USED_LOGINS_KEY, {}) or {}).items()
            if isinstance(v, int) and v > now
        }
        if nonce in used:
            return False
        used[nonce] = expires
        await repo.set_setting(USED_LOGINS_KEY, used)
        return True

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if path == "/" or path.startswith("/static/"):
            response.headers["Content-Security-Policy"] = UI_CSP
            response.headers["Cache-Control"] = "no-cache"
        elif path.startswith(("/api/", "/web/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/static/{name}", include_in_schema=False)
    async def asset(name: str) -> FileResponse:
        if name not in ASSETS:
            raise HTTPException(404, "Not found")
        return FileResponse(STATIC / name, media_type=ASSETS[name])

    @app.get("/web/session", include_in_schema=False)
    async def session(request: Request) -> dict:
        return {
            "authenticated": valid_session(request.cookies.get(SESSION_COOKIE), admin_key(request))
        }

    @app.post("/web/login", status_code=204, include_in_schema=False)
    async def login(body: WebLogin, request: Request, response: Response) -> None:
        if request.headers.get(WEB_HEADER) != "1":
            raise HTTPException(403, "Use the JobRadar web page to sign in")
        secret = admin_key(request)
        if body.token:
            accepted = await redeem(request, body.token, secret)
        else:
            accepted = bool(body.key) and secrets.compare_digest(body.key.encode(), secret.encode())
        if not accepted:
            await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)
            raise HTTPException(401, "Invalid key or expired link")
        response.set_cookie(
            SESSION_COOKIE,
            issue_session(secret),
            max_age=SESSION_TTL_SECONDS,
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )

    @app.post("/web/logout", status_code=204, include_in_schema=False)
    async def logout(response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
