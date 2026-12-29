import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from connectors.drive import Drive, Local
from search.index import Index


@asynccontextmanager
async def lifespan(app):
    folder = os.getenv("DRIVE_FOLDER_ID")
    local = os.getenv("LOCAL_FOLDER")
    if bool(folder) == bool(local):
        raise RuntimeError("Set exactly one of DRIVE_FOLDER_ID or LOCAL_FOLDER")
    source = Drive(folder) if folder else Local(local)
    app.state.index = Index(os.getenv("INDEX_DB", "nimbus.sqlite"), source)
    try:
        yield
    finally:
        if isinstance(source, Drive):
            source.session.close()


app = FastAPI(title="Nimbus Drive Q&A", lifespan=lifespan)


class Question(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    query: str = Field(min_length=1, max_length=1500)
    folder: str | None = None
    doc_id: str | None = None


@app.post("/sync-drive")
def sync_drive():
    """Refresh the configured folder. Only a complete inventory can remove files."""
    try:
        return app.state.index.sync()
    except Exception as exc:
        logging.getLogger(__name__).error("Sync failed (%s)", type(exc).__name__)
        raise HTTPException(
            502, "Sync failed. Check folder access and embedding service."
        ) from exc


@app.post("/ask")
def ask(body: Question):
    """Answer using indexed evidence, optionally scoped to a folder or document."""
    try:
        return app.state.index.ask(**body.model_dump())
    except Exception as exc:
        logging.getLogger(__name__).error("Question failed (%s)", type(exc).__name__)
        raise HTTPException(
            502, "Query failed. Check model availability and index."
        ) from exc
