"""Vercel Serverless entrypoint for the FastAPI backend (with optional proxy).

By default, Vercel routes API paths (/auth/*, /translation/*, /vocab/*,
/text/*, /feedback/*, /ocr, /ai/*, /health) via frontend/vercel.json rewrites
to ``/api/index?__path=...``.

- When ``BACKEND_URL`` is unset (default), this handler runs the FastAPI ASGI
  application directly inside Vercel's Python serverless runtime.
- When ``BACKEND_URL`` is set (for example to an external Hugging Face Space
  hosting Opus-MT), this handler proxies requests to that backend while keeping
  cookies same-origin.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

import httpx
from fastapi import FastAPI

_API_DIR = Path(__file__).resolve().parent
_FRONTEND_DIR = _API_DIR.parent
_SYNCED_BACKEND = _FRONTEND_DIR / "backend_app"
_LEGACY_SYNCED = _API_DIR / "_backend"
_REPO_BACKEND = _FRONTEND_DIR.parent / "backend"

for _candidate in (_SYNCED_BACKEND, _LEGACY_SYNCED, _REPO_BACKEND):
    if (_candidate / "app" / "main.py").exists() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

ALLOWED_PATH = re.compile(
    r"^/(?:(?:translation|text|feedback|ocr|ai|vocab|auth)(?:/|$)|health$)"
)
REQUEST_HEADERS = (
    b"accept",
    b"content-type",
    b"cookie",
    b"origin",
    b"user-agent",
    b"x-requested-with",
)
RESPONSE_HEADERS = (
    "content-type",
    "cache-control",
    "www-authenticate",
    "retry-after",
    "location",
)
MAX_BACKEND_REDIRECTS = 3
_BACKEND_HEALTH_CACHE: Dict[str, Tuple[float, bool]] = {}
_BACKEND_HEALTH_TTL_SECONDS = 120.0


async def _external_backend_healthy(backend: str) -> bool:
    """Probe ``BACKEND_URL/health`` briefly; fall back in-process if dead/503."""
    parsed = urlparse(backend)
    if not parsed.scheme or not parsed.netloc:
        return False
    if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
        return False

    now = time.monotonic()
    cached = _BACKEND_HEALTH_CACHE.get(backend)
    if cached is not None and cached[0] > now:
        return cached[1]

    health_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/health"
    healthy = False
    try:
        async with httpx.AsyncClient(timeout=2.5, follow_redirects=False) as client:
            resp = await client.get(health_url)
        ctype = resp.headers.get("content-type", "").lower()
        if resp.status_code == 200 and "json" in ctype:
            healthy = resp.json().get("status") == "ok"
    except Exception:
        healthy = False

    _BACKEND_HEALTH_CACHE[backend] = (now + _BACKEND_HEALTH_TTL_SECONDS, healthy)
    return healthy


async def _send_json(send: Callable, status: int, body: dict) -> None:
    payload = json.dumps(body).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload, "more_body": False})


def _extract_route(scope: Dict[str, Any]) -> Tuple[str, bytes, bool]:
    """Extract the original API path and clean query string."""
    raw_query = (scope.get("query_string") or b"").decode("latin-1")
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    target_from_query = ""
    kept: List[Tuple[str, str]] = []
    for key, value in pairs:
        if key == "__path" and not target_from_query:
            target_from_query = value
        else:
            kept.append((key, value))
    cleaned_query = urlencode(kept, doseq=True).encode("latin-1")

    raw_path = scope.get("path") or "/"
    if raw_path in ("/api/index", "/api/index.py"):
        if not target_from_query:
            return "", cleaned_query, False
        effective = (
            target_from_query
            if target_from_query.startswith("/")
            else f"/{target_from_query}"
        )
    else:
        effective = raw_path

    if effective in ("/translation", "/feedback"):
        effective = f"{effective}/"

    if not ALLOWED_PATH.match(effective):
        return effective, cleaned_query, False
    return effective, cleaned_query, True


async def _read_body(receive: Callable) -> bytes:
    chunks: List[bytes] = []
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            break
        body = message.get("body") or b""
        if body:
            chunks.append(body)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


async def _proxy_request(
    backend: str,
    effective_path: str,
    cleaned_query: bytes,
    scope: Dict[str, Any],
    receive: Callable,
    send: Callable,
) -> None:
    try:
        parsed = urlparse(backend)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("BACKEND_URL is invalid.")
        if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError("BACKEND_URL must use HTTPS outside localhost.")
    except ValueError as exc:
        await _send_json(send, 500, {"detail": str(exc)})
        return

    base_path = parsed.path.rstrip("/")
    query_str = cleaned_query.decode("latin-1")
    target = f"{parsed.scheme}://{parsed.netloc}{base_path}{effective_path}"
    if query_str:
        target = f"{target}?{query_str}"

    incoming_headers: Dict[bytes, bytes] = {}
    for k, v in scope.get("headers") or []:
        lk = k.lower()
        if lk not in incoming_headers:
            incoming_headers[lk] = v

    headers: Dict[str, str] = {}
    for name in REQUEST_HEADERS:
        if name in incoming_headers:
            headers[name.decode("ascii")] = incoming_headers[name].decode("latin-1")

    forwarded_host = incoming_headers.get(b"x-forwarded-host") or incoming_headers.get(b"host") or b""
    headers["x-forwarded-host"] = forwarded_host.decode("latin-1")
    headers["x-forwarded-proto"] = "https"
    if b"x-forwarded-for" in incoming_headers:
        headers["x-forwarded-for"] = incoming_headers[b"x-forwarded-for"].decode("latin-1")

    method = (scope.get("method") or "GET").upper()
    body = None if method in ("GET", "HEAD") else await _read_body(receive)

    try:
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=False) as client:
            current_target = target
            upstream = None
            for hop in range(MAX_BACKEND_REDIRECTS + 1):
                upstream = await client.request(
                    method,
                    current_target,
                    headers=headers,
                    content=body,
                )
                location = upstream.headers.get("location")
                if (
                    hop < MAX_BACKEND_REDIRECTS
                    and upstream.status_code in (307, 308)
                    and location
                ):
                    nxt = urlparse(urljoin(current_target, location))
                    if nxt.netloc == parsed.netloc:
                        current_target = (
                            f"{parsed.scheme}://{parsed.netloc}{nxt.path}"
                            + (f"?{nxt.query}" if nxt.query else "")
                        )
                        continue
                break
    except Exception:
        await _send_json(
            send,
            502,
            {"detail": "Could not reach the API backend. Check BACKEND_URL and backend availability."},
        )
        return

    content_type = upstream.headers.get("content-type", "")
    if upstream.status_code >= 400 and "json" not in content_type.lower():
        await _send_json(
            send,
            502 if upstream.status_code >= 500 else upstream.status_code,
            {
                "detail": (
                    f"The API backend answered HTTP {upstream.status_code} without a JSON body. "
                    "It may be waking up or BACKEND_URL may be wrong. Try again in a minute."
                )
            },
        )
        return

    out_headers: List[Tuple[bytes, bytes]] = []
    for name in RESPONSE_HEADERS:
        value = upstream.headers.get(name)
        if value:
            out_headers.append((name.encode("ascii"), value.encode("latin-1")))
    for cookie in upstream.headers.get_list("set-cookie"):
        out_headers.append((b"set-cookie", cookie.encode("latin-1")))

    await send(
        {
            "type": "http.response.start",
            "status": upstream.status_code,
            "headers": out_headers,
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": upstream.content,
            "more_body": False,
        }
    )


class VercelRoutingAndProxyMiddleware:
    """ASGI middleware restoring the rewritten API path and optional proxy."""

    def __init__(self, asgi_app: Callable) -> None:
        self.asgi_app = asgi_app

    async def __call__(self, scope: Dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.asgi_app(scope, receive, send)
            return

        effective_path, cleaned_query, allowed = _extract_route(scope)
        if not allowed:
            await _send_json(send, 404, {"detail": "Not found"})
            return

        backend = re.split(
            r"[\s(#;]+", (os.environ.get("BACKEND_URL") or "").strip(), maxsplit=1
        )[0].rstrip("/")
        strict = (os.environ.get("PROXY_STRICT") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if backend and (strict or await _external_backend_healthy(backend)):
            await _proxy_request(backend, effective_path, cleaned_query, scope, receive, send)
            return

        forwarded_scope = dict(scope)
        forwarded_scope["path"] = effective_path
        forwarded_scope["raw_path"] = effective_path.encode("utf-8")
        forwarded_scope["query_string"] = cleaned_query

        started = False

        async def _guarded_send(message: Dict[str, Any]) -> None:
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        # Guard ASGI dispatch so unhandled exceptions before headers are sent
        # return structured JSON instead of an opaque FUNCTION_INVOCATION_FAILED.
        try:
            await self.asgi_app(forwarded_scope, receive, _guarded_send)
        except Exception as exc:  # pragma: no cover - surface runtime failures cleanly
            traceback.print_exc()
            if not started:
                await _send_json(
                    send,
                    500,
                    {"detail": f"Request error ({type(exc).__name__}): {exc}"},
                )


def _build_app() -> FastAPI:
    try:
        from app.main import app as _fastapi_app

        _fastapi_app.add_middleware(VercelRoutingAndProxyMiddleware)
        return _fastapi_app
    except Exception as _startup_exc:  # pragma: no cover - diagnostic fallback on serverless
        traceback.print_exc()
        _err_detail = f"Backend startup failed ({type(_startup_exc).__name__}): {_startup_exc}"
        fallback = FastAPI()

        @fallback.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
        async def _startup_error(full_path: str = ""):
            from fastapi.responses import JSONResponse

            return JSONResponse({"detail": _err_detail}, status_code=500)

        return fallback


app = _build_app()
