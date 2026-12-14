"""Only HTTP transport and authentication live here."""

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, File, Form, Header, Request, UploadFile
from fastapi import Query as Param
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import PoolTimeout
from pydantic import AwareDatetime, BaseModel, ValidationError
from starlette.exceptions import HTTPException

from urag import RAG
from urag.runtime import request_id as trace_id
from urag.runtime import time_budget, uid
from urag.types import (
    Access,
    Document,
    Error,
    Identity,
    Knowledge,
    Name,
    Options,
    Patch,
    Query,
    Rebuild,
    Source,
    Sync,
    Text,
)


class Failure(BaseModel):
    status: Literal["failure"]
    code: str


class Accepted(BaseModel):
    task_id: str


class Ready(BaseModel):
    ready: bool


class Health(Ready):
    database: bool
    models: dict[str, dict]


class KBView(Knowledge):
    partition: Literal["flat", "dedicated", "shared"]
    id: str
    tenant: str
    enabled: bool
    dims: int
    epoch: int
    original_bytes: int
    active_chunks: int
    token_count: int
    created_at: datetime
    published_at: datetime | None


class Registration(BaseModel):
    source_id: str


class SourceView(BaseModel):
    id: str
    kb: str
    spec: Source
    enabled: bool
    blocked: bool
    cursor_value: str | None
    last_success: datetime | None
    last_sync_at: datetime | None
    quarantined_docs: int
    next_run: datetime | None
    last_error: str | None
    created_at: datetime


class Edition(BaseModel):
    id: str
    version: int
    title: str
    link: str | None
    metadata: dict
    format: str
    digest: str
    model: str
    dims: int
    active: bool
    changed_at: datetime | None
    discovered_at: datetime
    published_at: datetime
    retired_at: datetime | None


class DocumentView(BaseModel):
    id: str
    kb: str
    source: str
    external_id: str
    version: int
    acl: list[str]
    deleted: bool
    missing: bool
    task: str
    task_status: str | None
    error: str | None
    changed_at: datetime | None
    discovered_at: datetime
    active: str | None
    searchable: bool
    searchable_version: int | None
    published_at: datetime | None
    title: str | None
    link: str | None
    metadata: dict | None
    format: str | None
    model: str | None
    digest: str | None


class Item(BaseModel):
    external_id: str
    status: Literal["pending", "indexed", "skipped", "failed", "cancelled", "deleted"]
    error: str | None
    attempts: int


class Metrics(BaseModel):
    counts: dict[str, int]
    mean_ms: dict[str, float]
    cache_hit_rate: dict[str, float]
    queue: list[dict[str, str | int]]


class TaskSummary(BaseModel):
    id: str
    kb: str
    source: str | None
    kind: str
    status: Literal["pending", "running", "partial", "failed", "cancelled", "succeeded"]
    attempts: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class TaskView(TaskSummary):
    counts: dict[str, int]
    total: int


class Evidence(BaseModel):
    lexical_coverage: float | None
    missing_terms: list[str]
    kb: str
    document_id: str
    external_id: str
    version: int
    title: str
    source: str
    link: str | None
    text: str
    location: dict
    excerpt_offset: int
    chunk_id: int
    metadata: dict
    score: float
    scoring: Literal["sigmoid", "rrf_confidence", "cosine", "sqrt_coverage"]


class Answer(BaseModel):
    status: Literal["hit", "no_evidence", "degraded"]
    reasons: list[str]
    evidence: list[Evidence]


security = HTTPBearer(auto_error=False)
Limit = Annotated[int, Param(ge=1, le=200)]
Offset = Annotated[int, Param(ge=0)]
Key = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=256)]


async def identity(
    request: Request, auth: Annotated[HTTPAuthorizationCredentials | None, Depends(security)]
):
    if not auth:
        raise Error("unauthorized", 401)
    if request.app.state.authenticate:
        who = await request.app.state.authenticate(auth.credentials)
        if isinstance(who, Identity):
            return who
    else:
        who = request.app.state.identities.get(hashlib.sha256(auth.credentials.encode()).digest())
        if who is not None:
            return who
    raise Error("unauthorized", 401)


User = Annotated[Identity, Depends(identity)]


def failure(code, status):
    return JSONResponse({"status": "failure", "code": code}, status_code=status)


class Limits:
    def __init__(self, app, options):
        self.app = app
        self.opts = options
        self.gate = asyncio.Semaphore(options.http_concurrency)
        self.probes = asyncio.Semaphore(min(4, options.http_concurrency))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        request_id = uid()
        marker = trace_id.set(request_id)
        status = None
        total = 0

        async def respond(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
                msg.setdefault("headers", []).extend(
                    [(b"x-request-id", request_id.encode()), (b"cache-control", b"no-store")]
                )
            await send(msg)

        async def read():
            nonlocal total
            msg = await receive()
            total += len(msg.get("body", b""))
            if total > self.opts.max_request:
                # FastAPI normalizes non-HTTP body reader exceptions to a generic 400.
                raise HTTPException(status_code=413)
            return msg

        try:
            length = dict(scope["headers"]).get(b"content-length", b"0")
            if not length.isdigit() or len(length) > 12 or int(length) > self.opts.max_request:
                return await failure("request_too_large", 413)(scope, receive, respond)
            if scope["path"] == "/live" and scope["method"] == "GET":
                return await self.app(scope, read, respond)
            gate = self.probes if scope["path"] == "/health" and scope["method"] == "GET" else self.gate
            wait = min(self.opts.http_queue_seconds, self.opts.request_seconds / 2)
            if gate.locked() and (not wait or gate is self.probes):
                return await failure("busy", 429)(scope, receive, respond)
            try:
                async with asyncio.timeout(wait or None):
                    await gate.acquire()
            except TimeoutError:
                return await failure("busy", 429)(scope, receive, respond)
            try:
                async with time_budget(self.opts.request_seconds - (time.perf_counter() - started)):
                    await self.app(scope, read, respond)
            finally:
                gate.release()
        except Exception as exc:
            if status is not None:
                raise
            if isinstance(exc, TimeoutError):
                response = failure("timeout", 504)
            elif isinstance(exc, (psycopg.Error, PoolTimeout)):
                response = failure("database_unavailable", 503)
            elif isinstance(exc, Error):
                response = failure(exc.code, exc.status)
            else:
                response = failure("internal_error", 500)
            await response(scope, receive, respond)
        finally:
            service = getattr(scope["app"].state, "sdk", None)
            if service:
                service.stats.event(
                    "request",
                    status=status,
                    route=getattr(scope.get("route"), "name", "unknown"),
                    ms=round((time.perf_counter() - started) * 1000, 2),
                )
            trace_id.reset(marker)


def create_app(sdk=None, *, identities=None, authenticate=None, connectors=None):
    """When a live SDK is injected, its context remains owned by the caller."""
    options = sdk.options if sdk else Options.model_validate_json(os.getenv("RAG_OPTIONS", "{}"))

    @asynccontextmanager
    async def lifespan(app):
        if not app.state.identities and not authenticate:
            raise RuntimeError("RAG_IDENTITIES is required")
        if sdk:
            yield
            return
        logger = logging.getLogger("urag")
        logger.setLevel(logging.INFO)
        service = RAG(options=options, connectors=connectors, close_connectors=True)
        handler: logging.Handler
        if options.log_file:
            service.root.mkdir(exist_ok=True, parents=True)
            handler = TimedRotatingFileHandler(
                service.root / "events.log", when="midnight", utc=True, backupCount=options.log_days
            )
        else:
            handler = logging.StreamHandler()
        logger.addHandler(handler)
        try:
            async with service:
                app.state.sdk = service
                yield
        finally:
            logger.removeHandler(handler)
            handler.close()

    app = FastAPI(
        title="U-RAG",
        version="1.0.0",
        lifespan=lifespan,
        responses={
            n: {"model": Failure}
            for n in (400, 401, 403, 404, 409, 413, 422, 429, 500, 502, 503, 504, 507)
        },
        description="异步知识库管理与原文证据检索。提交返回 task_id，发布后才可检索。",
    )
    app.add_middleware(Limits, options=options)
    app.state.sdk = sdk
    app.state.authenticate = authenticate
    values = identities
    if values is None:
        filename = os.getenv("RAG_IDENTITIES_FILE")
        values = json.loads(
            Path(filename).read_text() if filename else os.getenv("RAG_IDENTITIES", "{}")
        )
    app.state.identities = {
        hashlib.sha256(k.encode()).digest(): Identity.model_validate(v) for k, v in values.items() if k
    }

    @app.exception_handler(HTTPException)
    async def bad_http(request, exc):
        return failure(
            {404: "not_found", 405: "method_not_allowed", 413: "request_too_large"}.get(
                exc.status_code, "invalid_request"
            ),
            exc.status_code,
        )

    @app.exception_handler(Error)
    async def handle_error(request, exc):
        return failure(exc.code, exc.status)

    @app.exception_handler(ValidationError)
    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        if isinstance(exc, RequestValidationError) and any(
            tuple(e["loc"]) in (("query", "limit"), ("query", "offset")) for e in exc.errors()
        ):
            return failure("invalid_page", 400)
        return failure("invalid_request", 422)

    @app.get("/live")
    async def live() -> dict[str, bool]:
        return {"alive": True}

    @app.get("/health", response_model=Health, responses={503: {"model": Health}})
    async def health():
        data = await app.state.sdk.health()
        return JSONResponse(data, status_code=200 if data["ready"] else 503)

    @app.post("/kbs/{kb}/files", status_code=202, response_model=Accepted)
    async def upload(
        actor: User,
        kb: str,
        metadata: Annotated[
            str,
            Form(
                description="Document JSON",
                json_schema_extra={
                    "contentMediaType": "application/json",
                    "contentSchema": Document.model_json_schema(),
                },
            ),
        ],
        file: Annotated[UploadFile, File()],
        key: Key = None,
    ):
        actor.manage()
        doc = Document.model_validate_json(metadata)
        data = await file.read(options.max_bytes + 1)
        return {"task_id": await app.state.sdk.upload(actor, kb, doc, data, key)}

    @app.get("/metrics", response_model=Metrics)
    async def metrics(actor: User):
        return await app.state.sdk.metrics(actor)

    @app.post("/kbs", status_code=201, response_model=KBView)
    async def create(actor: User, body: Knowledge):
        return await app.state.sdk.create(actor, body)

    @app.get("/kbs", response_model=list[KBView])
    async def list_kbs(actor: User, limit: Limit = 50, offset: Offset = 0):
        return await app.state.sdk.list_kbs(actor, limit, offset)

    @app.get("/kbs/{kb}", response_model=KBView)
    async def kb(actor: User, kb: str):
        return await app.state.sdk.kb(actor, kb)

    @app.patch("/kbs/{kb}", response_model=KBView)
    async def update(actor: User, kb: str, body: Patch):
        return await app.state.sdk.update(actor, kb, body)

    @app.delete("/kbs/{kb}", status_code=204)
    async def delete_kb(actor: User, kb: str):
        await app.state.sdk.delete_kb(actor, kb)

    @app.post("/kbs/{kb}/collect", response_model=dict[str, int])
    async def collect(actor: User, kb: str):
        return await app.state.sdk.collect(actor, kb)

    @app.post("/kbs/{kb}/rebuild", status_code=202, response_model=Accepted)
    async def rebuild(actor: User, kb: str, body: Rebuild, key: Key = None):
        return {"task_id": await app.state.sdk.rebuild(actor, kb, body, key)}

    @app.post("/kbs/{kb}/documents", status_code=202, response_model=Accepted)
    async def import_texts(actor: User, kb: str, body: list[Text], key: Key = None):
        return {"task_id": await app.state.sdk.import_texts(actor, kb, body, key)}

    @app.put("/kbs/{kb}/documents/permissions", status_code=202, response_model=Accepted)
    async def permissions(actor: User, kb: str, body: Access, key: Key = None):
        return {"task_id": await app.state.sdk.permissions(actor, kb, body, key)}

    @app.delete("/kbs/{kb}/documents", response_model=dict[str, Literal["deleted", "skipped"]])
    async def withdraw(
        actor: User,
        kb: str,
        external_id: Name,
        version: Annotated[int, Param(gt=0, le=9223372036854775807)],
        changed_at: AwareDatetime | None = None,
    ):
        return {"status": await app.state.sdk.withdraw(actor, kb, external_id, version, changed_at)}

    @app.get("/kbs/{kb}/documents", response_model=list[DocumentView])
    async def documents(
        actor: User, kb: str, limit: Limit = 50, offset: Offset = 0, external_id: str | None = None
    ):
        return await app.state.sdk.documents(actor, kb, limit, offset, external_id)

    @app.get("/kbs/{kb}/documents/{doc}/versions", response_model=list[Edition])
    async def versions(actor: User, kb: str, doc: str, limit: Limit = 50, offset: Offset = 0):
        return await app.state.sdk.versions(actor, kb, doc, limit, offset)

    @app.get("/kbs/{kb}/sources", response_model=list[SourceView])
    async def sources(actor: User, kb: str, limit: Limit = 50, offset: Offset = 0):
        return await app.state.sdk.sources(actor, kb, limit, offset)

    @app.post("/kbs/{kb}/sources", status_code=201, response_model=Registration)
    async def save_source(actor: User, kb: str, body: Source):
        return {"source_id": await app.state.sdk.save_source(actor, kb, body)}

    @app.get("/kbs/{kb}/sources/{source}", response_model=SourceView)
    async def source(actor: User, kb: str, source: str):
        return await app.state.sdk.source(actor, kb, source)

    @app.put("/kbs/{kb}/sources/{source}", response_model=Registration)
    async def configure_source(actor: User, kb: str, source: str, body: Source):
        return {"source_id": await app.state.sdk.save_source(actor, kb, body, source)}

    @app.delete("/kbs/{kb}/sources/{source}", status_code=204)
    async def remove_source(actor: User, kb: str, source: str):
        await app.state.sdk.remove_source(actor, kb, source)

    @app.post("/kbs/{kb}/sources/{source}/test", response_model=Ready)
    async def test_source(actor: User, kb: str, source: str):
        return await app.state.sdk.test_source(actor, kb, source)

    @app.post("/kbs/{kb}/sources/{source}/sync", status_code=202, response_model=Accepted)
    async def sync(actor: User, kb: str, source: str, body: Sync, key: Key = None):
        return {"task_id": await app.state.sdk.sync(actor, kb, source, body, key)}

    @app.post("/kbs/{kb}/sources/{source}/webhook", status_code=202, response_model=Accepted)
    async def webhook(actor: User, kb: str, source: str, body: Sync, key: Key = None):
        return {"task_id": await app.state.sdk.sync(actor, kb, source, body, key, True)}

    @app.get("/kbs/{kb}/tasks", response_model=list[TaskSummary])
    async def history(
        actor: User, kb: str, source: str | None = None, limit: Limit = 50, offset: Offset = 0
    ):
        return await app.state.sdk.history(actor, kb, source, limit, offset)

    @app.get("/tasks/{task}", response_model=TaskView)
    async def task(actor: User, task: str):
        return await app.state.sdk.task(actor, task)

    @app.get("/tasks/{task}/items", response_model=list[Item])
    async def items(
        actor: User, task: str, limit: Limit = 50, offset: Offset = 0, failed: bool = False
    ):
        return await app.state.sdk.items(actor, task, limit, offset, failed)

    @app.post("/tasks/{task}/cancel", response_model=TaskView)
    async def cancel(actor: User, task: str):
        return await app.state.sdk.cancel(actor, task)

    @app.post("/tasks/{task}/retry", status_code=202, response_model=Accepted)
    async def retry(actor: User, task: str):
        return {"task_id": await app.state.sdk.retry(actor, task)}

    @app.post("/search", response_model=Answer)
    async def search(actor: User, body: Query):
        return await app.state.sdk.search(actor, body)

    return app
