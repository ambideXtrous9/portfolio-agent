"""FastAPI Application Entry Point."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.app.api.router import api_router
from backend.app.config import settings
from backend.app.core.auth_database import auth_db_manager
from backend.app.core.database import db_manager

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO)
    logger.info(
        "🚀 %s FastAPI backend starting up (model=%s, pinecone=%s)",
        settings.PROJECT_NAME, settings.DEFAULT_MODEL, settings.PINECONE_INDEX_NAME,
    )

    # 1. Initialize PostgreSQL Connection Pools in parallel
    results = await asyncio.gather(
        auth_db_manager.initialize(),
        db_manager.initialize(),
        return_exceptions=True,
    )
    for res in results:
        if isinstance(res, Exception):
            logger.warning("⚠️ Database initialization note: %s", res)
    app.state.db_pool = db_manager.pool
    app.state.checkpointer = db_manager.checkpointer
    app.state.auth_db_pool = auth_db_manager.pool

    # 2. Synchronize Hugging Face model checkpoints & preload vision models
    # On serverless cold starts, don't let optional external downloads block startup
    if not os.getenv("VERCEL"):
        try:
            from backend.app.core.hf_models import sync_hf_checkpoints
            sync_hf_checkpoints()
        except Exception as e:
            logger.warning("⚠️ Hugging Face checkpoints sync note: %s", e)

        try:
            from backend.app.api.endpoints.vision import preload_vision_models
            preload_vision_models()
        except Exception as e:
            logger.warning("⚠️ Vision models preloading note: %s", e)

    try:
        from backend.app.core.mcp import get_mcp_client
        get_mcp_client()
        logger.info("🌲 MultiServerMCPClient pre-initialized for Airbnb and Pinecone")
    except Exception as e:
        logger.warning("⚠️ MCP client pre-initialization note: %s", e)

    logger.info("✨ All databases, models, and background services initialized. Backend is ready!")
    yield
    logger.info("🛑 ambideXtrous AI Portfolio FastAPI backend shutting down...")
    try:
        await auth_db_manager.close()
        await db_manager.close()
    except Exception as e:
        logger.warning("⚠️ Shutdown resource cleanup note: %s", e)


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS configuration — explicit origin allowlist (+ optional regex for preview deployments)
cors_kwargs = {
    "allow_origins": settings.CORS_ORIGINS,
    "allow_credentials": True,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
}
if settings.CORS_ORIGIN_REGEX:
    cors_kwargs["allow_origin_regex"] = settings.CORS_ORIGIN_REGEX
app.add_middleware(CORSMiddleware, **cors_kwargs)


@app.middleware("http")
async def ensure_db_initialized(request: Request, call_next):
    """Ensures database connection is initialized on serverless cold starts without blocking unrelated routes."""
    path = request.url.path

    # Fast path: bypass DB checks for static files, pre-flight CORS, and OAuth routes
    # (callback warms Postgres concurrently with the provider exchange after state verification)
    if request.method == "OPTIONS" or path.startswith(("/assets", "/css", "/js", "/favicon.ico")):
        return await call_next(request)
    if "/auth/oauth/" in path:
        return await call_next(request)

    # Initialize auth_db on demand if needed
    if not auth_db_manager._initialized:
        try:
            await auth_db_manager.initialize()
        except Exception:
            pass

    # Only initialize main db_manager (chat checkpointer) for agent/chat routes
    if any(k in path for k in ("/chat", "/tour", "/harry")):
        if not db_manager._initialized:
            try:
                await db_manager.initialize()
            except Exception:
                pass

    return await call_next(request)



# Mount API endpoints (both with and without /api prefix for seamless Vercel Serverless routing)
app.include_router(api_router, prefix=settings.API_V1_STR)
if settings.API_V1_STR != "":
    app.include_router(api_router, prefix="")

# Direct WebSocket route aliases
from backend.app.api.endpoints.harry import websocket_harry
from backend.app.api.endpoints.tour import websocket_tour

app.websocket("/ws/tour")(websocket_tour)
app.websocket("/ws/harry")(websocket_harry)

# Serve Frontend static assets if available
if os.path.exists(FRONTEND_DIR):
    # Serve assets directory if present
    assets_path = os.path.join(FRONTEND_DIR, "assets")
    if os.path.exists(assets_path):
        app.mount("/assets", StaticFiles(directory=assets_path), name="assets")
        
    css_path = os.path.join(FRONTEND_DIR, "css")
    if os.path.exists(css_path):
        app.mount("/css", StaticFiles(directory=css_path), name="css")

    js_path = os.path.join(FRONTEND_DIR, "js")
    if os.path.exists(js_path):
        app.mount("/js", StaticFiles(directory=js_path), name="js")

    @app.get("/", include_in_schema=False)
    async def serve_index():
        index_file = os.path.join(FRONTEND_DIR, "index.html")
        if os.path.exists(index_file):
            return FileResponse(index_file)
        return {"message": "Welcome to ambideXtrous AI Portfolio API. Visit /docs for OpenAPI specifications."}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app.main:app", host="0.0.0.0", port=8000, reload=True)
