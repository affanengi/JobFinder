from contextlib import asynccontextmanager
import asyncio
import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.ai.hub.orchestrator import ai_orchestrator
from app.api.v1.router import api_router
from app.core.config import settings
from app.services.action_recovery_service import action_recovery_service
from app.services.playwright_autofill_engine import playwright_autofill_engine

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Existing Playwright Autofill Zombie Cleanup
    zombies_cleaned = playwright_autofill_engine.cleanup_zombies_on_startup()
    if zombies_cleaned > 0:
        logging.getLogger("jobFinder.main").info(f"Purged {zombies_cleaned} orphaned autofill sessions/processes.")

    # 2. Phase 3 Action Vault Startup Crash Recovery Scanner
    try:
        healed = await action_recovery_service.run_startup_recovery()
        if healed > 0:
            logging.getLogger("jobFinder.main").info(f"Startup crash recovery healed {healed} orphaned action leases.")
    except Exception as e:
        logging.getLogger("jobFinder.main").error(f"Error during Action Vault startup recovery: {e}")

    # 3. Phase 3 Periodic Background Recovery Sweeper (60s interval)
    sweeper_task = asyncio.create_task(action_recovery_service.start_periodic_sweeper())

    yield

    # 4. Clean Shutdown: Stop periodic background sweeper task & close pooled AI HTTP clients
    sweeper_task.cancel()
    try:
        await sweeper_task
    except asyncio.CancelledError:
        pass
    try:
        await ai_orchestrator.aclose()
    except Exception as e:
        logging.getLogger("jobFinder.main").warning(f"Error closing pooled AI adapter clients: {e}")

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_PREFIX}/openapi.json",
    docs_url=f"{settings.API_V1_PREFIX}/docs",
    redoc_url=f"{settings.API_V1_PREFIX}/redoc",
    lifespan=lifespan,
)

# CORS Middleware
cors_origins = list(settings.CORS_ORIGINS)
if getattr(settings, "ALLOWED_EXTENSION_IDS", None):
    cors_origins.extend([f"chrome-extension://{ext_id}" for ext_id in settings.ALLOWED_EXTENSION_IDS])

cors_origin_regex = (
    r"^chrome-extension://[a-z]{32}$"
    if settings.ENVIRONMENT == "development"
    else None
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount API Routers
app.include_router(api_router, prefix=settings.API_V1_PREFIX)


@app.get("/")
async def root():
    return {
        "message": "Welcome to the Personal AI Job Agent API",
        "docs": f"{settings.API_V1_PREFIX}/docs",
        "health": f"{settings.API_V1_PREFIX}/health",
    }
