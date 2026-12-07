import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import init_engine
from app.routers import campaigns, contacts, dashboard, inbound, meetings, messaging, whatsapp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_engine()
    yield


app = FastAPI(title="MERVA - Prospecção", version="0.1.0", lifespan=lifespan)
app.include_router(contacts.router)
app.include_router(messaging.router)
app.include_router(inbound.router)
app.include_router(meetings.router)
app.include_router(dashboard.router)
app.include_router(whatsapp.router)
app.include_router(whatsapp.automation_router)
app.include_router(campaigns.router)
