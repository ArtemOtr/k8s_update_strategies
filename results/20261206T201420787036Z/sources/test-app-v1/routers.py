from fastapi import APIRouter
from logging import getLogger

health_router = APIRouter()
logger = getLogger("v1_app")


@health_router.get("/health")
async def health_check():
    logger.info("Health check v1 called")
    return {"status": "ok", "version": "v1"}
