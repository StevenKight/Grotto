"""
API Routes

Central route registration system. All sub-routers are combined into a single
root router that can be included in the FastAPI application.

Example:
    from fastapi import FastAPI
    from app.routes import router

    app = FastAPI()
    app.include_router(router, prefix="/api")
"""

from fastapi import APIRouter

from app.routes import auth, browse, health, me, media, play, search, titles
from app.routes import requests as requests_routes

# Create root router and include all sub-routers
router = APIRouter()
router.include_router(auth.router)
router.include_router(browse.router)
router.include_router(health.router)
router.include_router(me.router)
router.include_router(media.router)
router.include_router(play.router)
router.include_router(requests_routes.router)
router.include_router(search.router)
router.include_router(titles.router)

__all__ = ["router"]
