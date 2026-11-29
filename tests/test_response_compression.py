"""Responses are compressed lightly, because compression runs on the event loop."""
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.middleware.gzip import GZipMiddleware

from blocks_genesis._core import api

A = "blocks_genesis._core.api."


def _app():
    app = FastAPI()
    with patch(A + "FastAPIInstrumentor"):
        api.configure_genesis(app)

    @app.get("/public/small")
    async def small():
        return {"ok": True}

    @app.get("/public/large")
    async def large():
        return {"rows": ["abcdefghij" * 10] * 50}

    @app.get("/public/events")
    async def events():
        async def stream():
            for _ in range(20):
                yield b"data: " + b"x" * 200 + b"\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


def _gzip_options(app):
    return next(m.kwargs for m in app.user_middleware if m.cls is GZipMiddleware)


def test_compression_runs_at_the_light_level_with_a_one_kilobyte_floor():
    options = _gzip_options(_app())

    assert options["compresslevel"] == api.GZIP_COMPRESS_LEVEL == 1
    assert options["minimum_size"] == api.GZIP_MINIMUM_SIZE == 1000


def test_a_large_response_is_compressed_and_reads_back_the_same():
    client = TestClient(_app())

    plain = client.get("/public/large", headers={"Accept-Encoding": "identity"})
    packed = client.get("/public/large", headers={"Accept-Encoding": "gzip"})

    assert packed.headers["content-encoding"] == "gzip"
    assert packed.json() == plain.json()
    assert int(packed.headers["content-length"]) < len(plain.content)


def test_a_small_response_is_not_compressed():
    response = TestClient(_app()).get("/public/small", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers


def test_an_event_stream_is_not_compressed():
    response = TestClient(_app()).get("/public/events", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers
