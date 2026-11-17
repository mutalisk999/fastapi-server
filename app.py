#!/usr/bin/env python
# encoding: utf-8
import asyncio
import weakref

from fastapi import FastAPI, APIRouter, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from config import DevelopmentConfig, ProductionConfig, TestingConfig, configs
from typing import Union, Optional

from controller import mock_router
from controller.user_controller import user_router
from controller.auth_controller import auth_router
from database import database_proxy, ContextVarConnectionState
from database.connector import ReconnectMySQLDatabase, ReconnectPooledMySQLDatabase
from utils.authentication import auth_handler
from utils.crypto_tools import AesGcm
from utils.logger import init_logger, logger

from utils.redis_client import RedisClient

# Number of background task threads started in api_server.thread_run().
# UPDATE THIS when new background threads are added: each one must be
# accounted for so the request gate below leaves the pool enough headroom.
BACKGROUND_THREAD_COUNT = 1
# Extra headroom so concurrent requests + background threads can never fully
# saturate the connection pool
POOL_MARGIN = 4


def _max_concurrent_db_requests(pool_size: int) -> int:
    """Max concurrent request-level DB connections (pool minus bg threads and margin)."""
    return max(pool_size - BACKGROUND_THREAD_COUNT - POOL_MARGIN, 1)


# Per-request DB connection gate, created by create_app(). Limits how many
# requests may hold a pooled connection at once; excess requests queue here
# (await) instead of raising playhouse MaxConnectionsExceeded.
_db_semaphore_capacity: int = 0
# asyncio.Semaphore binds to the event loop it first ran on, so keep one per
# loop (weakly keyed; a fresh loop — e.g. each asyncio.run() in tests — gets
# a fresh semaphore). Production uvicorn uses a single loop.
_db_semaphores = weakref.WeakKeyDictionary()


def _get_db_semaphore() -> Optional[asyncio.Semaphore]:
    if _db_semaphore_capacity <= 0:
        return None
    loop = asyncio.get_running_loop()
    sem = _db_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_db_semaphore_capacity)
        _db_semaphores[loop] = sem
    return sem


async def get_db():
    """Manage the DB connection lifecycle per request, in the request's async context.

    With the contextvars-backed connection state, connect()/close() here bind
    to the request context. The sync handler then runs on any worker thread
    (FastAPI dispatches sync dependencies and handlers as separate threadpool
    calls) and shares this same connection, while teardown deterministically
    returns it to the pool — no leaked pool slots from thread mismatches.

    The semaphore bounds concurrent connection holders below the pool size:
    burst requests wait for a slot instead of failing to acquire a connection.
    """
    sem = _get_db_semaphore()
    if sem is not None:
        await sem.acquire()
    try:
        if database_proxy.is_closed():
            database_proxy.connect()
        try:
            yield
        finally:
            try:
                if not database_proxy.is_closed():
                    if database_proxy.in_transaction():
                        # A transaction left open at request end (manual
                        # transaction misuse, or commit/rollback failure
                        # inside atomic()) makes close() raise — swallowing
                        # that here would permanently leak this pool slot.
                        # Roll back first so close() can return the
                        # connection to the pool.
                        try:
                            database_proxy.rollback()
                        except Exception:
                            pass
                    database_proxy.close()
            except Exception:
                pass
    finally:
        if sem is not None:
            sem.release()


async def error_handler_middleware(request: Request, call_next):
    try:
        response = await call_next(request)
        return response
    except HTTPException as e:
        # Controllers convert unexpected errors to HTTPException(500) inside
        # `except` blocks; without this log the traceback would be lost.
        if e.status_code >= 500:
            logger.error(
                f"{request.method} {request.url.path} -> {e.status_code}: {e.detail}",
                exc_info=e.__context__,
            )
        return JSONResponse(status_code=e.status_code, content={"detail": e.detail})
    except Exception as e:
        logger.exception(
            f"Unhandled exception on {request.method} {request.url.path}: {e}"
        )
        return JSONResponse(
            status_code=500, content={"detail": "Internal server error"}
        )


class Application(object):
    setting: Union[DevelopmentConfig, TestingConfig, ProductionConfig, None] = None
    config_pass: str = ""
    global_stop: bool = False
    redis_client: Union[RedisClient, None] = None

    @staticmethod
    def create_app(config_name: str, config_pass: str):
        setting = configs[config_name]()
        Application.setting = setting
        Application.config_pass = config_pass
        Application.redis_client = RedisClient(
            url=setting.REDIS_URL, max_connections=10
        )

        aes_gcm = AesGcm(Application.config_pass.encode("ascii"))
        database_pass = aes_gcm.decrypt(setting.DATABASE_PASS)

        jwt_secret = aes_gcm.decrypt(setting.JWT_SECRET)
        auth_handler.initialize(jwt_secret)

        if setting.DATABASE_POOL_SIZE <= 1:
            db = ReconnectMySQLDatabase(
                setting.DATABASE_NAME,
                **{
                    "host": setting.DATABASE_HOST,
                    "port": setting.DATABASE_PORT,
                    "user": setting.DATABASE_USER,
                    "password": database_pass,
                    "use_unicode": True,
                    "charset": setting.DATABASE_CHARSET,
                },
            )
            # Context-keyed connection state: see ContextVarConnectionState
            db._state = ContextVarConnectionState()
            database_proxy.initialize(db)
        else:
            db_pool = ReconnectPooledMySQLDatabase(
                setting.DATABASE_NAME,
                max_connections=setting.DATABASE_POOL_SIZE,
                stale_timeout=300,
                **{
                    "host": setting.DATABASE_HOST,
                    "port": setting.DATABASE_PORT,
                    "user": setting.DATABASE_USER,
                    "password": database_pass,
                    "use_unicode": True,
                    "charset": setting.DATABASE_CHARSET,
                },
            )
            # Context-keyed connection state: see ContextVarConnectionState
            db_pool._state = ContextVarConnectionState()
            database_proxy.initialize(db_pool)

        app = FastAPI()
        api_router = APIRouter()
        api_router.include_router(prefix="/mock", router=mock_router, tags=["mock"])
        api_router.include_router(prefix="/users", router=user_router, tags=["users"])
        api_router.include_router(prefix="/auth", router=auth_router, tags=["auth"])
        app.include_router(prefix="/api", router=api_router, dependencies=[Depends(get_db)])
        app.add_middleware(
            CORSMiddleware,
            allow_origins=setting.CORS_ORIGINS,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "Authorization"],
        )
        # Only the error handler middleware is needed: the per-request DB
        # connection lifecycle AND the stray-transaction rollback both live
        # in the get_db dependency (see above). Last-registered middleware
        # runs outermost in Starlette, so register it LAST to sit outside
        # CORS and see exceptions from everything inner.
        app.middleware("http")(error_handler_middleware)

        # Per-request DB connection gate: see get_db()
        global _db_semaphore_capacity
        _db_semaphore_capacity = _max_concurrent_db_requests(
            setting.DATABASE_POOL_SIZE
        )

        @app.on_event("startup")
        async def align_threadpool_with_db_pool():
            """Cap the sync-request threadpool below the DB connection pool size.

            Sync endpoints each hold one pooled DB connection for the duration
            of the request. Capping concurrent sync requests below
            DATABASE_POOL_SIZE (minus background threads and a margin) means
            the pool can never be exhausted: excess requests queue instead of
            failing with playhouse MaxConnectionsExceeded.
            """
            import anyio

            capacity = _max_concurrent_db_requests(setting.DATABASE_POOL_SIZE)
            limiter = anyio.to_thread.current_default_thread_limiter()
            # Newer anyio renamed total_tokens -> capacity; older versions
            # (as shipped in some venvs) only have total_tokens.
            attr = "capacity" if hasattr(limiter, "capacity") else "total_tokens"
            setattr(limiter, attr, capacity)
            logger.info(
                f"Sync threadpool capacity set to {capacity} "
                f"(db pool: {setting.DATABASE_POOL_SIZE}, background threads: {BACKGROUND_THREAD_COUNT})"
            )

        # Reinitialize logger with config parameters
        init_logger()
        logger.info(
            f"Logger initialized with config: file={Application.setting.LOG_FILE_NAME}, level={Application.setting.LOG_LEVEL}"
        )

        return app
