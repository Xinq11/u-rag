"""Opt-in OpenTelemetry hooks. No SDK registration, exporters, database changes or global patches."""

from __future__ import annotations

from contextlib import contextmanager

from opentelemetry.trace import SpanKind, StatusCode, get_current_span, get_tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .client import RAG
from .search import Search


@contextmanager
def operation(name, fields=None, *, kind=SpanKind.INTERNAL, parent=None):
    tracer = get_tracer("urag")
    with tracer.start_as_current_span(
        name,
        context=parent,
        kind=kind,
        attributes={k: v for k, v in (fields or {}).items() if v is not None},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except Exception:
            span.set_status(StatusCode.ERROR)
            raise


class _Search(Search):
    async def keyword(self, p, q):
        with operation("urag.keyword"):
            hits = await super().keyword(p, q)
            get_current_span().set_attributes({"urag.hits": len(hits)})
            return hits

    async def dense(self, p, model, q):
        with operation("urag.vector"):
            hits = await super().dense(p, model, q)
            get_current_span().set_attributes({"urag.hits": len(hits)})
            return hits


class _Model:
    """Observe actual inference, including cache misses and excluding cache hits."""

    def __init__(self, model):
        self._model = model

    def __getattr__(self, name):
        return getattr(self._model, name)

    async def embed(self, texts, *, background):
        with operation(
            "urag.embed",
            {
                "gen_ai.request.model": self.embedding,
                "urag.batch": len(texts),
                "urag.dimensions": self.dimension,
            },
            kind=SpanKind.CLIENT,
        ):
            return await self._model.embed(texts, background=background)

    async def rerank(self, query, texts):
        with operation(
            "urag.rerank",
            {"gen_ai.request.model": self.reranker, "urag.candidates": len(texts)},
            kind=SpanKind.CLIENT,
        ):
            return await self._model.rerank(query, texts)


class InstrumentedRAG(RAG):
    """Identical RAG lifecycle. Instrument this instance only, never the caller's model objects."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.searcher = _Search(self)
        self.inference.models = {key: _Model(model) for key, model in self.inference.models.items()}

    async def search(self, actor, query):
        with operation("urag.search", {"urag.mode": query.mode, "urag.top_k": query.top_k}):
            result = await super().search(actor, query)
            get_current_span().set_attributes(
                {"urag.hits": len(result["evidence"]), "urag.outcome": result["status"]}
            )
            return result


class _SearchServerSpan:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/search" or scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        # FastAPI native instrumentation or an outer OTel ASGI middleware already owns this span.
        if getattr(get_current_span(), "kind", None) == SpanKind.SERVER:
            return await self.app(scope, receive, send)
        headers = {
            key.decode("latin1"): value.decode("latin1")
            for key, value in scope.get("headers", ())
            if key.lower() in (b"traceparent", b"tracestate")
        }
        parent = TraceContextTextMapPropagator().extract(headers)
        with operation(
            "POST /search",
            {"http.request.method": "POST", "http.route": "/search"},
            kind=SpanKind.SERVER,
            parent=parent,
        ) as active:

            async def observed_send(message):
                if message["type"] == "http.response.start":
                    active.set_attribute("http.response.status_code", message["status"])
                await send(message)

            return await self.app(scope, receive, observed_send)


def instrument_search(app, *, trust_parent=False):
    """Wrap the whole ASGI app so trace headers are filtered before FastAPI extracts them."""
    app.add_middleware(_SearchServerSpan)

    async def boundary(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            deny = {b"baggage"}
            if not trust_parent:
                deny.update((b"traceparent", b"tracestate"))
            headers = [(k, v) for k, v in scope.get("headers", ()) if k.lower() not in deny]
            scope = {**scope, "headers": headers}
        return await app(scope, receive, send)

    return boundary
