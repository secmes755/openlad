"""
OpenLAD API Service Entry Point
"""
import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager

# Load .env file before any other imports that might read env vars
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# Imported before load_dotenv(): the version constant reads no environment, and
# importing it afterwards would add another E402 to the existing baseline.
from ..version import __version__
from .middleware.security_headers import SecurityHeadersMiddleware

load_dotenv()

from ..config import settings
from ..db.system_db import get_system_db
from ..plugins import get_plugin_registry

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("OpenLAD service starting...")
    # Environment self-check runs BEFORE the try block: a missing dependency
    # must abort startup, not be swallowed by the catch-all below.
    from ..services.env_check import check_environment
    check_environment()
    try:
        # Initialize system database
        system_db = get_system_db()
        system_db.init_schema()
        logger.info("[LIFESPAN] System database initialized")

        # Load industry packages
        registry = get_plugin_registry()
        plugins = registry.list_plugins()
        logger.info(f"[LIFESPAN] Loaded {len(plugins)} industry packages: {list(plugins.keys())}")

        # Auto-initialize built-in admin tenant + admin user.
        # The password requirement is part of the STARTUP CONTRACT: an instance
        # whose built-in admin user was never created is not administrable, so
        # this must abort startup instead of degrading to a log line. The check
        # therefore sits OUTSIDE the best-effort try below — a bare `raise`
        # inside it used to be caught by that try, leaving a service that
        # started healthy with no admin user.
        from ..tenant.auth import get_auth_manager
        from ..tenant.tenant_manager import get_tenant_manager
        tenant_mgr = get_tenant_manager()
        auth_mgr = get_auth_manager()

        try:
            admin_tenant = tenant_mgr.get_tenant("admin")
            if not admin_tenant:
                tenant_mgr.create_tenant(
                    name="System Administrator",
                    description="Built-in admin tenant",
                    tenant_id="admin",
                    storage_quota_mb=10240
                )
                logger.info("[LIFESPAN] Built-in admin tenant created")
        except Exception as e:
            raise RuntimeError(f"admin tenant initialization failed: {e}") from e

        # No default password — require explicit OPENLAD_ADMIN_PASSWORD
        admin_users = auth_mgr.list_users("admin")
        if not any(u.username == "admin" for u in admin_users):
            admin_password = os.environ.get("OPENLAD_ADMIN_PASSWORD")
            if not admin_password:
                raise RuntimeError(
                    "OPENLAD_ADMIN_PASSWORD is required for initial admin creation"
                )
            auth_mgr.create_user(
                tenant_id="admin",
                username="admin",
                password=admin_password,
                role="admin"
            )
            logger.info("[LIFESPAN] Built-in admin user created")
        else:
            logger.info("[LIFESPAN] Built-in admin user already exists")

        # Core components: a service that cannot ingest or retrieve must not
        # start. Swallowing these failures left app.state.query_engine unset,
        # turning every later /query into an opaque 500 while /health kept
        # reporting success.
        try:
            from ..ingestion.builder import DocumentIndexBuilder
            app.state.builder = DocumentIndexBuilder()
            logger.info("[LIFESPAN] Document builder initialization complete")
        except Exception as e:
            raise RuntimeError(f"Document builder initialization failed: {e}") from e

        try:
            from ..retrieval.engine import QueryEngine
            app.state.query_engine = QueryEngine()
            logger.info("[LIFESPAN] Retrieval engine initialization complete")
        except Exception as e:
            raise RuntimeError(f"Retrieval engine initialization failed: {e}") from e

        # Check external model service reachability (do not start processes)
        try:
            from ..services.manager import get_service_manager
            mgr = get_service_manager()
            statuses = mgr.get_status()
            for svc_key, svc in statuses.items():
                if svc.status == "ok":
                    logger.info(f"[LIFESPAN] {svc.name} reachable ({svc.url})")
                else:
                    logger.warning(
                        f"[LIFESPAN] {svc.name} unreachable ({svc.url}): {svc.last_error}. "
                        f"Please verify LLM/Embedding services are running, or set correct OPENLAD_LLM_URL / OPENLAD_EMB_URL"
                    )
        except Exception as e:
            logger.error(f"[LIFESPAN] Service reachability check failed: {e}", exc_info=True)
    except Exception as e:
        # Abort startup — swallowing here would defeat every raise() above.
        logger.error(f"Initialization failed: {e}", exc_info=True)
        raise
    yield
    logger.info("OpenLAD service shutting down...")


app = FastAPI(
    title="OpenLAD - Intelligent Document Analysis System",
    description="Local document intelligent Q&A system with multi-tenant support and industry plugins",
    version=__version__,
    lifespan=lifespan
)

# Register multi-tenant middleware
from .middleware.tenant import TenantMiddleware

app.add_middleware(TenantMiddleware)

# Register rate limiting middleware
from .middleware.rate_limit import RateLimitMiddleware

app.add_middleware(RateLimitMiddleware)

# Security headers sit inside CORS (registered below) so that every
# response — including the 401/403/429 the auth middlewares emit — carries
# them, while CORS stays outermost as the comment below requires.
app.add_middleware(SecurityHeadersMiddleware)

# CORS must be registered LAST: Starlette wraps middleware in reverse
# registration order, so the last added middleware runs outermost. Keeping
# CORS outermost makes every response — including 401/403/429 errors emitted
# by the middlewares above — carry the CORS headers the browser needs.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=(settings.CORS_ORIGINS != ["*"]),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register global exception handlers
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.responses import JSONResponse


@app.exception_handler(FastAPIHTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.detail, "status_code": exc.status_code}
    )


@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    logger.error(f"Uncaught exception: {exc}", exc_info=True)
    debug_mode = os.environ.get("OPENLAD_DEBUG", "").lower() in ("true", "1", "yes")
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "status_code": 500, "detail": str(exc) if debug_mode else None}
    )


# Register routes
from .routes import admin, auth, diagnostic, documents, health, industries, query, skill

app.include_router(health.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(admin.router, prefix="/api/v1/admin")
app.include_router(documents.router, prefix="/api/v1")
app.include_router(query.router, prefix="/api/v1")
app.include_router(skill.router, prefix="/api/v1/skill")
app.include_router(industries.router, prefix="/api/v1")
app.include_router(diagnostic.router, prefix="/api/v1")

# Static files
static_dir = str(settings.STATIC_DIR)
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    logger.info(f"Static file directory mounted: {static_dir}")


@app.get("/")
async def root():
    index_path = os.path.join(static_dir, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return {
        "name": "OpenLAD",
        "version": __version__,
        "description": "OpenLAD Intelligent Document Analysis System"
    }


@app.get("/admin")
async def admin_page():
    admin_path = os.path.join(static_dir, "admin.html")
    if os.path.exists(admin_path):
        return FileResponse(admin_path)
    raise HTTPException(status_code=404, detail="Admin page not found")


# ---------------------------------------------------------------------------
# Tenant-scoped ingestion images (page renders / chart crops)
#
# The retriever emits URLs like /images/{doc_id}_p{N}.png. These files live
# under data/tenants/<tenant_id>/images/, so they must be authenticated and
# resolved per-tenant — a global StaticFiles mount would break tenant
# isolation. The filename whitelist (basename charset) blocks path traversal.
# ---------------------------------------------------------------------------
_IMAGE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:png|jpg|jpeg|webp)$", re.IGNORECASE)
_PAGE_IMAGE_RE = re.compile(r'^(?P<doc_id>[A-Za-z0-9._-]+)_p(?P<page>\d{1,6})\.png$', re.IGNORECASE)
_PAGE_IMAGE_REPAIR_SLOTS = asyncio.Semaphore(2)


async def _repair_tenant_page_image(tenant_id: str, filename: str, image_path) -> bool:
    from ..db.tenant_db import get_tenant_metadata_db
    from ..ingestion.page_images import document_supports_page_images, ensure_page_image

    match = _PAGE_IMAGE_RE.fullmatch(filename)
    if not match:
        return False
    document = get_tenant_metadata_db(tenant_id).get_document(match.group('doc_id'))
    if document is None or not document_supports_page_images(document):
        return False
    source_path = document.get('original_path')
    if not isinstance(source_path, str):
        return False
    return await asyncio.to_thread(
        ensure_page_image, source_path,
        int(match.group('page')), image_path,
    )


@app.get("/images/{filename}")
async def tenant_image(filename: str):
    # Lazy import: module-level imports sit above load_dotenv() by design
    from ..ingestion.page_images import is_placeholder_image
    from ..tenant.context import get_tenant_context
    ctx = get_tenant_context()
    if not ctx:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not _IMAGE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid image filename")
    image_path = settings.get_tenant_data_dir(ctx.tenant_id) / "images" / filename
    if image_path.is_file() and not is_placeholder_image(image_path):
        return FileResponse(image_path, headers={"Cache-Control": "private, max-age=3600"})
    async with _PAGE_IMAGE_REPAIR_SLOTS:
        repaired = await _repair_tenant_page_image(ctx.tenant_id, filename, image_path)
    if repaired:
        # A genuine blank PDF page has the same pixels as a legacy placeholder.
        # A successful fresh render is authoritative and must remain readable.
        return FileResponse(image_path, headers={"Cache-Control": "private, max-age=3600"})
    if not image_path.is_file() or is_placeholder_image(image_path):
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(image_path, headers={"Cache-Control": "private, max-age=3600"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=settings.API_HOST, port=settings.API_PORT)
