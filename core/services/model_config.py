"""Runtime model-backend configuration (LLM + Embedding).

Unified local/cloud story: any OpenAI-compatible endpoint is just
(url, api_key, model). Local backends typically ignore the key, so an
unset key resolves to "123" — a well-formed header is always sent and
no special local branch is needed anywhere.

Resolution order per field:
    1. Explicit value stored in system DB   (admin UI "save")
    2. Environment variable                 (.env / docker, bootstrap path)
    3. Built-in default                     (localhost llama.cpp ports)

Values are cached by ModelClient at construction; writes go through
update_model_settings() which persists and triggers reload_model_client()
so the next request hits the new backend without a process restart.

DB keys are namespaced `model_<field>` in the existing system_config
table (plaintext by design for this LAN-deployed tool; documented).
"""
import logging
import os
import threading

logger = logging.getLogger(__name__)

_FIELDS = (
    "llm_url", "llm_api_key", "llm_model",
    "emb_url", "emb_api_key", "emb_model",
    # Dedicated OCR/vision-transcription endpoint (e.g. a small OCR model
    # served by llama.cpp). Empty ocr_url means "not configured": visual
    # page transcription falls back to the main LLM endpoint (VLM path).
    "ocr_url", "ocr_api_key", "ocr_model",
)
_DB_PREFIX = "model_"
_DEFAULT_KEY = "123"

_lock = threading.Lock()


def _env_fallbacks() -> dict:
    """Field -> env-var -> built-in default, captured from config/env."""
    from ..config import settings
    return {
        "llm_url": (os.environ.get("OPENLAD_LLM_URL"), settings.LLM_BASE_URL),
        "llm_api_key": (os.environ.get("OPENLAD_LLM_API_KEY"), _DEFAULT_KEY),
        "llm_model": (os.environ.get("OPENLAD_LLM_MODEL"), ""),
        "emb_url": (os.environ.get("OPENLAD_EMB_URL"), settings.EMBEDDING_API_BASE),
        "emb_api_key": (os.environ.get("OPENLAD_EMB_API_KEY"), _DEFAULT_KEY),
        "emb_model": (os.environ.get("OPENLAD_EMB_MODEL"), ""),
        "ocr_url": (os.environ.get("OPENLAD_OCR_URL"), ""),
        "ocr_api_key": (os.environ.get("OPENLAD_OCR_API_KEY"), _DEFAULT_KEY),
        "ocr_model": (os.environ.get("OPENLAD_OCR_MODEL"), ""),
    }


def _db_get(field: str) -> str | None:
    try:
        from ..db.system_db import get_system_db
        val = get_system_db().get_config(_DB_PREFIX + field)
    except Exception as e:
        logger.debug(f"[MODEL_CFG] db read failed for {field} (non-fatal): {e}")
        return None
    return val if val not in (None, "") else None


def get_model_settings() -> dict[str, str]:
    """Resolve all six fields through the priority chain."""
    fb = _env_fallbacks()
    out = {}
    for f in _FIELDS:
        env_val, default = fb[f]
        out[f] = _db_get(f) or env_val or default
    return out


def mask_key(key: str | None) -> dict:
    """API-key wire shape: never return the full secret."""
    if not key:
        return {"set": False, "hint": ""}
    return {"set": True, "hint": ("..." + key[-4:]) if len(key) > 4 else "..."}


def public_view(resolved: dict) -> dict:
    """Resolved settings shaped for the admin UI (keys masked)."""
    return {
        "llm_url": resolved["llm_url"],
        "llm_model": resolved["llm_model"],
        "llm_api_key": mask_key(resolved["llm_api_key"]),
        "emb_url": resolved["emb_url"],
        "emb_model": resolved["emb_model"],
        "emb_api_key": mask_key(resolved["emb_api_key"]),
        "ocr_url": resolved["ocr_url"],
        "ocr_model": resolved["ocr_model"],
        "ocr_api_key": mask_key(resolved["ocr_api_key"]),
    }


_UPDATABLE = set(_FIELDS)

# Model endpoints are fetched by the server with the configured API key, so a
# URL must not be able to reach cloud metadata or other link-local services.
# Loopback and LAN stay allowed: a llama-server on 127.0.0.1 or 192.168.x.x is
# the normal deployment for this product. Set OPENLAD_MODEL_ENDPOINTS_PUBLIC_ONLY=1
# on an internet-facing install to accept public hosts only.
_PUBLIC_ONLY_ENV = "OPENLAD_MODEL_ENDPOINTS_PUBLIC_ONLY"


def _public_only() -> bool:
    return os.environ.get(_PUBLIC_ONLY_ENV, "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _validate_endpoint_url(url: str) -> str | None:
    """Return an error string when *url* must not be used as a model endpoint.

    The server fetches this URL with the stored model API key attached and
    echoes the first 200 characters of a failed response back to the caller —
    without a target check that is both an SSRF primitive (cloud metadata at
    169.254.169.254, link-local services) and a way to hand a stored secret to
    a host of the caller's choosing.

    Link-local, multicast, reserved and unspecified addresses are always
    rejected. Loopback and RFC1918 stay allowed because the model server
    normally runs beside OpenLAD or on the same LAN; PUBLIC_ONLY tightens that
    for internet-facing installs. Resolution failures are not rejections — an
    air-gapped box may legitimately use a name this host cannot resolve.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "URL must start with http:// or https://"
    host = parsed.hostname
    if not host:
        return "URL must include a hostname"

    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        logger.debug(f"[MODEL_CFG] cannot resolve {host} ({e}); skipping address check")
        return None

    public_only = _public_only()
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback:
            continue
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            return (
                f"Endpoint host {host} resolves to {ip}, a link-local or "
                "multicast address that is never a model endpoint."
            )
        if public_only and (ip.is_private or ip.is_reserved):
            return (
                f"Endpoint host {host} resolves to private address {ip}; "
                f"{_PUBLIC_ONLY_ENV}=1 accepts public hosts only."
            )
    return None


def update_model_settings(updates: dict) -> dict:
    """Persist provided fields (empty string clears -> falls back to env),
    then hot-reload the model client. Returns the new public view."""
    clean = {}
    for k, v in (updates or {}).items():
        if k in _UPDATABLE and isinstance(v, str):
            clean[k] = v.strip()
        elif k in _UPDATABLE and v is None:
            clean[k] = ""
    # Same gate as probe_endpoint: a URL must not be persistable just because
    # it skipped the "test" button.
    for k, v in clean.items():
        if k.endswith("_url") and v:
            err = _validate_endpoint_url(v)
            if err:
                raise ValueError(err)
    from ..db.system_db import get_system_db
    db = get_system_db()
    with _lock:
        for k, v in clean.items():
            if v == "":
                # Clearing stores empty which _db_get treats as unset, so a
                # tombstone write keeps an admin "clear" durable while the
                # read path falls back to env/default identically.
                db.set_config(_DB_PREFIX + k, "")
            else:
                db.set_config(_DB_PREFIX + k, v)
        resolved = get_model_settings()
    # Hot-reload outside the DB transaction but inside request handling;
    # query serialization lock on the API side makes attr swaps safe.
    from ..models.client import reload_model_client
    reload_model_client()
    logger.info(
        "[MODEL_CFG] updated: llm=%s model=%r emb=%s model=%r ocr=%s model=%r (keys %s/%s/%s)",
        resolved["llm_url"], resolved["llm_model"],
        resolved["emb_url"], resolved["emb_model"],
        resolved["ocr_url"] or "(disabled)", resolved["ocr_model"],
        "set" if clean.get("llm_api_key") else "kept",
        "set" if clean.get("emb_api_key") else "kept",
        "set" if clean.get("ocr_api_key") else "kept",
    )
    return public_view(resolved)


def probe_endpoint(url: str, api_key: str = "", timeout: float = 8.0) -> dict:
    """Reachability probe usable BEFORE saving: lists model ids so the
    operator can copy the exact model name an OpenAI-compatible endpoint
    registered under."""
    import requests
    url = (url or "").rstrip("/")
    err = _validate_endpoint_url(url)
    if err:
        return {"ok": False, "error": err}
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = requests.get(f"{url}/models", headers=headers, timeout=timeout)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if resp.status_code != 200:
        return {"ok": False, "status_code": resp.status_code,
                "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
    models = []
    try:
        data = resp.json().get("data", [])
        models = [m.get("id", "") for m in data if isinstance(m, dict)]
    except Exception:
        pass
    return {"ok": True, "status_code": 200, "models": models[:20]}
