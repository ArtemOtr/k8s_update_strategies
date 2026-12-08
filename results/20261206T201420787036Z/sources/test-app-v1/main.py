import logging

from fastapi import FastAPI
from routers import health_router
from uvicorn import run

def create_app():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app = FastAPI(title="Test APP v1")
    app.include_router(health_router)
    return app

def main():
    app = create_app()
    run(app)
