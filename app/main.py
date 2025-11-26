"""
==============================================================================
MAIN APPLICATION - FastAPI Entry Point
==============================================================================
This is the main entry point for the IBKR Trading Bridge application.

STARTUP SEQUENCE:
1. Initialize database tables
2. Configure logging
3. Mount routers
4. Setup session manager with connection pool
5. Serve frontend templates

PRODUCTION DEPLOYMENT:
Run with: uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4

For maximum performance, use uvloop:
pip install uvloop
uvicorn app.main:app --host 0.0.0.0 --port 8000 --loop uvloop
==============================================================================
"""

import os
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from .database import create_db_and_tables, get_sync_session, User, BotSettingsCRUD
from .routers import auth, webhooks, dashboard
from .routers.auth import get_current_user_optional, get_current_user
from .core import get_session_manager, get_pool

# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)


# =============================================================================
# LIFESPAN (Startup/Shutdown)
# =============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan manager.
    
    Handles:
    - Database initialization on startup
    - Resource cleanup on shutdown
    """
    # STARTUP
    logger.info("=" * 60)
    logger.info("IBKR Trading Bridge - Starting Up")
    logger.info("=" * 60)
    
    # Create database tables
    create_db_and_tables()
    logger.info("Database tables initialized")
    
    # Initialize session manager (pre-warm the connection pool)
    session_manager = get_session_manager(use_mock=True)
    logger.info("Session manager initialized (mock mode for development)")
    
    # Get connection pool reference
    pool = get_pool()
    logger.info(f"Connection pool ready (capacity: {pool._max_connections})")
    
    logger.info("=" * 60)
    logger.info("Application ready to accept requests")
    logger.info("=" * 60)
    
    yield
    
    # SHUTDOWN
    logger.info("Shutting down - cleaning up resources...")
    
    # Cleanup all sessions
    await session_manager.cleanup_all()
    await pool.cleanup()
    
    logger.info("Shutdown complete")


# =============================================================================
# APPLICATION INSTANCE
# =============================================================================

app = FastAPI(
    title="IBKR Trading Bridge",
    description="Low-latency bridge from TradingView webhooks to Interactive Brokers",
    version="1.0.0",
    lifespan=lifespan
)


# =============================================================================
# TEMPLATES
# =============================================================================

# Get the directory where templates are stored
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


# =============================================================================
# ROUTERS
# =============================================================================

app.include_router(auth.router)
app.include_router(webhooks.router)
app.include_router(dashboard.router)


# =============================================================================
# HTML PAGES
# =============================================================================

@app.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    current_user: User = Depends(get_current_user_optional)
):
    """
    Home page - redirects to dashboard if logged in, otherwise shows landing.
    """
    if current_user:
        return RedirectResponse(url="/dashboard", status_code=303)
    
    return templates.TemplateResponse(
        "landing.html",
        {"request": request}
    )


@app.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    error: str = None,
    message: str = None,
    next: str = "/dashboard",
    tab: str = "login",
    current_user: User = Depends(get_current_user_optional)
):
    """Login/Signup page."""
    if current_user:
        return RedirectResponse(url="/dashboard", status_code=303)
    
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "error": error,
            "message": message,
            "next": next,
            "active_tab": tab
        }
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    saved: bool = False,
    current_user: User = Depends(get_current_user_optional),
    session: Session = Depends(get_sync_session)
):
    """
    Main dashboard page.
    
    Requires authentication - redirects to login if not authenticated.
    """
    if not current_user:
        return RedirectResponse(url="/login?next=/dashboard", status_code=303)
    
    # Get bot settings
    bot_settings = BotSettingsCRUD.get_by_user_id(session, current_user.id)
    
    # Get session status
    session_manager = get_session_manager(use_mock=True)
    user_session = session_manager.get_session(str(current_user.id))
    
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": current_user,
            "bot_settings": bot_settings,
            "session": user_session,
            "saved": saved
        }
    )


@app.get("/logout")
async def logout(request: Request):
    """Logout and redirect to home."""
    response = RedirectResponse(url="/", status_code=303)
    response.delete_cookie("access_token")
    return response


# =============================================================================
# HEALTH CHECK
# =============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint for monitoring."""
    pool = get_pool()
    stats = pool.get_stats()
    
    return {
        "status": "healthy",
        "pool_stats": stats
    }


# =============================================================================
# ERROR HANDLERS
# =============================================================================

@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    """Custom 404 page."""
    return templates.TemplateResponse(
        "error.html",
        {
            "request": request,
            "error_code": 404,
            "error_message": "Page not found"
        },
        status_code=404
    )


@app.exception_handler(500)
async def server_error_handler(request: Request, exc):
    """Custom 500 page."""
    logger.error(f"Server error: {exc}")
    return templates.TemplateResponse(
        "error.html",
        {
            "request": request,
            "error_code": 500,
            "error_message": "Internal server error"
        },
        status_code=500
    )


# =============================================================================
# DEVELOPMENT SERVER
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    
    # Development settings
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        log_level="info"
    )

