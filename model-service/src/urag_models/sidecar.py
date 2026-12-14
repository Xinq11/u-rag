"""One inference lane per process. Online work goes first between batches."""

import hmac
import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from .local import Busy, Local
from .weights import GTE

Text = Annotated[str, StringConstraints(min_length=1, max_length=4096)]
Batch = Annotated[list[Text], Field(min_length=1, max_length=128)]


class Encode(BaseModel):
    texts: Batch
    background: bool = False


class Rank(BaseModel):
    query: Text
    texts: Batch


@asynccontextmanager
async def lifespan(app):
    async with Local() as model:
        app.state.model = model
        yield


app = FastAPI(title="U-RAG Models", version="1.0.0", lifespan=lifespan)


@app.exception_handler(Busy)
async def busy(request, exc):
    return JSONResponse({"code": "busy"}, 429)


@app.exception_handler(RuntimeError)
async def failed(request, exc):
    return JSONResponse({"code": "inference_failed"}, 503)


@app.middleware("http")
async def authenticate(request: Request, call_next):
    key = os.getenv("MODEL_TOKEN")
    if key and not hmac.compare_digest(
        request.headers.get("authorization", "").encode(), f"Bearer {key}".encode()
    ):
        return JSONResponse({"code": "unauthorized"}, 401)
    if request.method == "POST":
        size = request.headers.get("content-length", "")
        if not size.isdecimal() or int(size) > 3_000_000:
            return JSONResponse({"code": "invalid_size"}, 413)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def bad_request(request, exc):
    return JSONResponse({"code": "invalid_request"}, 422)


@app.get("/health")
async def health():
    return await app.state.model.health()


@app.post("/embed")
async def embed(body: Encode):
    return {
        "model": GTE,
        "vectors": await app.state.model.embed(body.texts, background=body.background),
    }


@app.post("/rerank")
async def rerank(body: Rank):
    return {
        "model": app.state.model.reranker,
        "scores": await app.state.model.rerank(body.query, body.texts),
    }
