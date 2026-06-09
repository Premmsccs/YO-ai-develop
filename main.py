import time
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
import uvicorn

from app.core.config import settings
from app.core.logger import get_logger
from app.db.session import connect_db
from app.routers.chat import router as chat_router
from app.routers.alerts import router as alert_router
from app.routers.currency import router as currency_router

logger = get_logger("main")

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
)

# ================================
#    MIDDLEWARE
# ================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log every HTTP request with method, path, status and duration."""
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - start) * 1000)
    logger.info(
        f"[REQUEST] {request.method} {request.url.path} → {response.status_code} ({elapsed_ms}ms)"
    )
    return response


# ================================
#    DATABASE CONNECTION
# ================================
@app.on_event("startup")
async def startup_event():
    logger.info("Starting G-Nani AI Backend...")
    try:
        connect_db()
    except Exception as err:
        logger.warning(f"DB connection failed at startup (will retry on first request): {err}")


# API V1 Routes
app.include_router(chat_router,     prefix=f"{settings.API_V1_STR}/chat",     tags=["chat"])
app.include_router(alert_router,    prefix=f"{settings.API_V1_STR}/alerts",   tags=["alerts"])
app.include_router(currency_router, prefix=f"{settings.API_V1_STR}/currency", tags=["currency"])

# Root Legacy Routes (for compatibility)
app.include_router(chat_router,     prefix="/chat",     tags=["chat"])
app.include_router(alert_router,    prefix="/alerts",   tags=["alerts"])
app.include_router(currency_router, prefix="/currency", tags=["currency"])


# ================================
#    HEALTH CHECK
# ================================
@app.get("/")
def health_check():
    return PlainTextResponse("[OK] AI Backend Running...")


# ================================
#    START SERVER
# ================================
if __name__ == "__main__":
    # Reload trigger comment
    PORT = settings.PORT
    logger.info(f"Server starting on http://localhost:{PORT}")
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=True)
