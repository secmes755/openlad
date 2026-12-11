"""
Security response headers
Baseline hardening for a browser-facing API: no framing, no MIME sniffing,
no referrer leakage, and a Content-Security-Policy that keeps the app from
loading code from anywhere but this origin.
"""
import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

logger = logging.getLogger(__name__)

# The frontend is shipped as plain HTML/CSS/JS with no build step and still
# uses inline <style> blocks, style="" attributes and onclick="" handlers, so
# 'unsafe-inline' cannot be dropped without a frontend refactor. The policy
# still buys the parts that matter for a LAN deployment: nothing may be loaded
# from a third-party origin, and the pages cannot be framed.
# HSTS is deliberately absent — this service is commonly served over plain
# HTTP on a LAN, where a forced-upgrade header would lock operators out.
CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach security headers to every response (including 401/403/429)."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # setdefault: an endpoint that already sets a header (e.g. its own
        # Cache-Control) keeps control of it.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy", CSP)
        return response
