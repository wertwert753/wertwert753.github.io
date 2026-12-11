"""Password authentication for the single-process StockTrader dashboard."""
import hashlib
import os
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse


COOKIE = "stocktrader_session"
LOGIN = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>StockTrader sign in</title>
<style>body{font:1rem system-ui;background:#101820;color:#eef4f8}main{max-width:22rem;margin:16vh auto;padding:2rem}
label,input,button{display:block}input,button{font:inherit;padding:.65rem;margin:.6rem 0 1rem}input{width:90%}</style>
<main><h1>StockTrader</h1><form method="post" action="/login">
<label for="password">Dashboard password</label><input type="password" id="password" name="password"
autocomplete="current-password" required autofocus><button>Sign in</button></form>{message}</main></html>"""


def install(app):
    sessions = {}
    attempts = {}

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        now = time.monotonic()
        for store in (sessions, attempts):
            for key in [k for k, (_, expires) in store.items() if expires <= now]:
                del store[key]
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin:
                parsed = urlsplit(origin)
                if parsed.netloc != request.headers.get("host") or parsed.scheme != request.url.scheme:
                    return JSONResponse({"detail": "Cross-site request denied."}, 403)
        token = request.cookies.get(COOKIE, "")
        if path == "/login":
            message = ""
            status = 200
            if request.method == "POST":
                peer = request.client.host if request.client else ""
                count, until = attempts.get(peer, (0, now + 300))
                configured = os.getenv("STOCKTRADER_PASSWORD", "")
                if not configured:
                    status, message = 503, "Set the dashboard password on the server."
                elif count >= 10:
                    status, message = 429, "Too many attempts. Try again in five minutes."
                else:
                    fields = parse_qs((await request.body()).decode("utf-8", errors="replace"))
                    password = fields.get("password", [""])[0]
                    if secrets.compare_digest(hashlib.sha256(password.encode()).digest(),
                                              hashlib.sha256(configured.encode()).digest()):
                        attempts.pop(peer, None)
                        sessions.pop(token, None)
                        token = secrets.token_urlsafe(32)
                        sessions[token] = (True, now + 43200)
                        result = RedirectResponse("/", 303)
                        result.set_cookie(COOKIE, token, max_age=43200, httponly=True,
                                          secure=request.url.scheme == "https", samesite="strict")
                        return result
                    attempts[peer] = (count + 1, until)
                    status, message = 401, "Incorrect password."
            return HTMLResponse(LOGIN.replace("{message}", message), status, headers={"Cache-Control": "no-store"})
        if path == "/logout" and request.method == "POST":
            sessions.pop(token, None)
            result = RedirectResponse("/login", 303)
            result.delete_cookie(COOKIE)
            return result
        if token not in sessions:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Sign in to StockTrader."}, 401)
            return RedirectResponse("/login", 303)
        request.state.authenticated = True
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
