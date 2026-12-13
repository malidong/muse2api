from fastapi import APIRouter

from . import admin, chat, dashboard, health, images, mcp, media, models, responses, videos


def build_router() -> APIRouter:
    router = APIRouter()
    for module in (health, models, chat, responses, images, videos, media, mcp, admin, dashboard):
        router.include_router(module.router)
    return router
