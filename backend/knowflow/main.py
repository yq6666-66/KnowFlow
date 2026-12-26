import os
from contextlib import asynccontextmanager
from threading import Event, Thread
from urllib.parse import urlsplit

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import chat, dispatcher, evaluations, knowledge, management
from .seed import initialize


@asynccontextmanager
async def lifespan(app):
    initialize()
    stop = Event()
    try:
        count = max(1, min(4, int(os.getenv("KF_DISPATCH_WORKERS", "2"))))
    except ValueError:
        count = 1
    threads = [
        Thread(target=dispatcher.loop, args=(stop,), daemon=True) for _ in range(count)
    ]
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        dispatcher.wake.set()
        for thread in threads:
            thread.join(3)


app = FastAPI(title="KnowFlow", version="0.1.0", lifespan=lifespan)
for module in (management, chat, knowledge, evaluations):
    app.include_router(module.router, prefix="/api/v1")
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver", "[::1]"],
)


@app.middleware("http")
async def local_only(request: Request, call_next):
    origin = request.headers.get("origin")
    if (
        request.method not in ("GET", "HEAD", "OPTIONS")
        and origin
        and urlsplit(origin).netloc != request.headers.get("host")
    ):
        return JSONResponse({"detail": "来源不匹配"}, 403)
    result = await call_next(request)
    result.headers["Cache-Control"] = "no-store"
    result.headers["X-Content-Type-Options"] = "nosniff"
    return result


@app.exception_handler(RequestValidationError)
async def validation(request, exc):
    return JSONResponse({"detail": "请检查输入字段、格式和长度"}, 422)


@app.exception_handler(psycopg.IntegrityError)
async def conflict(request, exc):
    return JSONResponse({"detail": "数据重复或关联记录已变化"}, 409)
