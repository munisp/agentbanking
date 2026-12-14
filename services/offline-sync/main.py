from fastapi import FastAPI

from .config import get_settings, logger
from .models import Base
from .config import engine
from .router import router

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    description="Durable offline sync record service.",
    version="2.0.0",
)

Base.metadata.create_all(bind=engine)
app.include_router(router)


@app.get("/health")
def health_check():
    return {"status": "ok", "service": settings.app_name}


logger.info("offline-sync service initialized with durable sync-record router")
