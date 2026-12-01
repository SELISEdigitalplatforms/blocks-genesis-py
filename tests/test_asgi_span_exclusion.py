"""One request makes one span, however many chunks it streams."""
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from blocks_genesis._core import api

A = "blocks_genesis._core.api."
CHUNKS = 50


def _streaming_app():
    app = FastAPI()

    @app.get("/stream")
    async def stream():
        async def chunks():
            for _ in range(CHUNKS):
                yield b"x" * 1024

        return StreamingResponse(chunks())

    return app


def _spans_for_a_stream(**instrument_options):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = _streaming_app()
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider, **instrument_options)
    try:
        TestClient(app).get("/stream")
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
    return exporter.get_finished_spans()


def test_the_excluded_spans_cut_a_streamed_response_to_one_span():
    assert len(_spans_for_a_stream(exclude_spans=api.EXCLUDED_ASGI_SPANS)) == 1


def test_without_the_exclusion_each_chunk_adds_a_span():
    assert len(_spans_for_a_stream()) > CHUNKS


def test_configure_genesis_instruments_the_app_with_the_exclusion():
    app = FastAPI()
    with patch(A + "FastAPIInstrumentor") as instrumentor:
        api.configure_genesis(app)

    instrumentor.instrument_app.assert_called_once_with(app, exclude_spans=["receive", "send"])
