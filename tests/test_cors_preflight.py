"""CORS preflight vs. authentication boundary.

A browser preflight (OPTIONS) never carries an Authorization header, so the
auth middlewares must let it pass and CORS must sit outermost so the preflight
— and every error response — carries the CORS headers the browser needs.

The second half of this file is the regression guard: fixing CORS must not
open the door for ordinary unauthenticated data requests.
"""
from fastapi.testclient import TestClient

from core.api.main import app
from core.config import settings

client = TestClient(app)


def _allowed_origin() -> str:
    origins = settings.CORS_ORIGINS
    return "*" if origins == ["*"] else origins[0]


def _preflight_headers() -> dict:
    return {
        "Origin": _allowed_origin(),
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    }


def test_cors_preflight_without_bearer_is_not_401():
    resp = client.options("/api/v1/documents", headers=_preflight_headers())

    assert resp.status_code != 401
    assert resp.status_code < 400
    assert resp.headers.get("access-control-allow-origin") in (
        _allowed_origin(),
        "*",
    )


def test_unauthenticated_non_options_get_is_still_rejected():
    resp = client.get("/api/v1/documents")

    assert resp.status_code in (401, 403)


def test_unauthenticated_get_keeps_auth_but_gets_cors_headers():
    # CORS outermost must decorate the auth error without weakening auth.
    resp = client.get(
        "/api/v1/documents",
        headers={"Origin": _allowed_origin()},
    )

    assert resp.status_code in (401, 403)
    assert resp.headers.get("access-control-allow-origin") in (
        _allowed_origin(),
        "*",
    )
