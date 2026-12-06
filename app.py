#!/usr/bin/env python
# encoding: utf-8
import asyncio
import weakref
from contextlib import asynccontextmanager

from fastapi import FastAPI, APIRouter, Depends, HTTPException
from fastapi.exception_handlers import http_exception_handler as default_http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from config import DevelopmentConfig, ProductionConfig, TestingConfig, configs
from typing import Union, Optional

from controller import mock_router
from controller.user_controller import user_router
from controller.auth_controller import auth_router
from database import database_proxy, ContextVarConnectionState, shutdown_database
from database.connector import ReconnectMySQLDatabase, ReconnectPooledMySQLDatabase
from thread_task import thread_manager
from utils.authentication import auth_handler
from utils.crypto_tools import AesGcm
from utils.logger import init_logger, logger

from utils.redis_client import RedisClient
from utils.etcd_client import EtcdClient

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
            except Exception as e:
                # A failing close() means this pool slot is never returned;
                # surface it instead of leaking silently.
                logger.error(
                    f"Failed to release DB connection in get_db teardown "
                    f"({type(e).__name__}: {e})"
                )
    finally:
        if sem is not None:
            sem.release()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: cap the sync-request threadpool below the DB connection pool
    # size. Sync endpoints each hold one pooled DB connection for the duration
    # of the request. Capping concurrent sync requests below
    # DATABASE_POOL_SIZE (minus background threads and a margin) means the
    # pool can never be exhausted: excess requests queue instead of failing
    # with playhouse MaxConnectionsExceeded. (The per-request get_db
    # semaphore is the primary gate; this aligns anyio's threadpool with it.)
    import anyio

    capacity = _max_concurrent_db_requests(Application.setting.DATABASE_POOL_SIZE)
    limiter = anyio.to_thread.current_default_thread_limiter()
    # Newer anyio renamed total_tokens -> capacity; older versions
    # (as shipped in some venvs) only have total_tokens.
    attr = "capacity" if hasattr(limiter, "capacity") else "total_tokens"
    setattr(limiter, attr, capacity)
    logger.info(
        f"Sync threadpool capacity set to {capacity} "
        f"(db pool: {Application.setting.DATABASE_POOL_SIZE}, "
        f"background threads: {BACKGROUND_THREAD_COUNT})"
    )

    yield

    # Graceful shutdown: tell background threads to stop and wait for them.
    # Runs via uvicorn's lifespan when the server stops (Ctrl+C / SIGTERM).
    Application.global_stop = True
    # Stop etcd watchers and keepalive threads first (before stop_all_threads).
    # close() is idempotent and its keepalive threads are also covered by
    # stop_all_threads below; doing it here lets watchers unwind cleanly while
    # the thread machinery is still fully up.
    if Application.etcd_client is not None:
        try:
            await asyncio.to_thread(Application.etcd_client.close)
        except Exception as e:
            logger.error(f"Error closing etcd client during shutdown: {e}")
    try:
        await asyncio.to_thread(thread_manager.stop_all_threads)
    except Exception as e:
        logger.error(f"Error stopping threads during shutdown: {e}")
    # Drain the database connection pool (closes idle and in-use connections).
    # Wrapped in to_thread because closing sockets is blocking network I/O.
    try:
        await asyncio.to_thread(shutdown_database)
    except Exception as e:
        logger.error(f"Error closing database connections during shutdown: {e}")
    # Close the Redis client (mode-agnostic: standalone pool, or sentinel/
    # cluster client). client_pool only exists in standalone mode, so go
    # through close() instead of touching it directly.
    if Application.redis_client is not None:
        try:
            await asyncio.to_thread(Application.redis_client.close)
        except Exception as e:
            logger.error(f"Error closing Redis connections during shutdown: {e}")


async def _log_http_exception(request: Request, exc: HTTPException) -> None:
    """Log HTTPException(>=500) with the ORIGINAL traceback.

    Controllers convert unexpected errors to HTTPException(500) inside their
    own `except` blocks, which makes `raise HTTPException(...)` the outermost
    frame. Without exc_info (the original cause), the traceback would be
    lost and production 500s would be undebuggable.
    """
    logger.error(
        f"{request.method} {request.url.path} -> {exc.status_code}: {exc.detail}",
        exc_info=exc.__context__,
    )


async def http_exception_logger_handler(request: Request, exc: HTTPException):
    """Exception HANDLER for HTTPException(>=500) that logs, then defers the
    actual response to FastAPI's default handler.

    This must be an exception HANDLER (app.exception_handler), NOT a
    middleware branch: Starlette's ExceptionMiddleware sits INSIDE all user
    middleware and converts HTTPException to a response before user
    middleware can see it — a middleware `except HTTPException` never fires
    (verified against fastapi 0.139.0). Handlers run inside that layer,
    where the exception is still alive.

    Responses are behaviorally identical to FastAPI's default (same JSON
    body, status code, and headers) — only the logging is added.
    """
    if exc.status_code >= 500:
        await _log_http_exception(request, exc)
    return await default_http_exception_handler(request, exc)


async def error_handler_middleware(request: Request, call_next):
    try:
        response = await call_next(request)
        return response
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
    etcd_client: Union[EtcdClient, None] = None

    @staticmethod
    def create_app(config_name: str, config_pass: str):
        setting = configs[config_name]()
        Application.setting = setting
        Application.config_pass = config_pass
        Application.redis_client = RedisClient(
            url=setting.REDIS_URL, max_connections=10,
            mode=getattr(setting, "REDIS_MODE", "standalone") or "standalone",
            password=setting.REDIS_PASSWORD,
            sentinels=setting.REDIS_SENTINELS,
            sentinel_master=setting.REDIS_SENTINEL_MASTER,
            sentinel_password=setting.REDIS_SENTINEL_PASSWORD,
            cluster_nodes=setting.REDIS_CLUSTER_NODES,
        )

        # etcd is opt-in (ETCD_ENABLED). Its _connect() never raises, so a down
        # etcd at startup won't crash the app — operations no-op until it
        # recovers (mirrors RedisClient's lazy-connection behavior).
        if getattr(setting, "ETCD_ENABLED", False):
            Application.etcd_client = EtcdClient(
                host=setting.ETCD_HOST,
                port=setting.ETCD_PORT,
                protocol=setting.ETCD_PROTOCOL,
                username=setting.ETCD_USERNAME,
                password=setting.ETCD_PASSWORD,
                timeout=setting.ETCD_TIMEOUT,
                default_lease_ttl=setting.ETCD_LEASE_TTL,
            )

        aes_gcm = AesGcm(Application.config_pass.encode("utf-8"))

        # Validate required secrets before decrypting, so a missing or non-hex
        # value fails startup with a clear message instead of a cryptic error.
        if not setting.DATABASE_PASS:
            raise ValueError("DATABASE_PASS is not set in the environment")
        if not setting.JWT_SECRET:
            raise ValueError("JWT_SECRET is not set in the environment")
        try:
            database_pass = aes_gcm.decrypt(setting.DATABASE_PASS)
        except Exception as e:
            # Includes ValueError (bad hex) and cryptography InvalidTag (wrong
            # config password) - fail startup with a clear, actionable message.
            raise ValueError(
                "Cannot decrypt DATABASE_PASS - check the config password and "
                f"that the env value is AES-256-GCM encrypted hex. ({type(e).__name__}: {e})"
            )
        try:
            jwt_secret = aes_gcm.decrypt(setting.JWT_SECRET)
        except Exception as e:
            raise ValueError(
                "Cannot decrypt JWT_SECRET - check the config password and "
                f"that the env value is AES-256-GCM encrypted hex. ({type(e).__name__}: {e})"
            )
        auth_handler.initialize(jwt_secret)
        if len(jwt_secret.encode("utf-8")) < 32:
            logger.warning(
                "JWT_SECRET is shorter than 32 bytes - HMAC-SHA256 keys should be at least 32 bytes."
            )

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

        app = FastAPI(lifespan=lifespan)
        api_router = APIRouter()
        api_router.include_router(prefix="/mock", router=mock_router, tags=["mock"])
        api_router.include_router(prefix="/users", router=user_router, tags=["users"])
        api_router.include_router(prefix="/auth", router=auth_router, tags=["auth"])
        app.include_router(prefix="/api", router=api_router, dependencies=[Depends(get_db)])
        # Log HTTPException(>=500) with the original traceback (controllers
        # convert unexpected errors to HTTPException inside `except` blocks,
        # so the cause must be recovered from __context__). Registered as an
        # exception HANDLER — see http_exception_logger_handler for why this
        # cannot be done in middleware. Replaces FastAPI's default handler;
        # responses stay identical. Registered under BOTH classes: FastAPI
        # registers its default under starlette.exceptions.HTTPException
        # (which our own registration there replaces), while this app's
        # code and dependencies raise fastapi.HTTPException — the MRO lookup
        # must find the logging handler for either.
        app.exception_handler(HTTPException)(http_exception_logger_handler)
        app.exception_handler(StarletteHTTPException)(http_exception_logger_handler)
        # Only the error handler middleware is needed: the per-request DB
        # connection lifecycle AND the stray-transaction rollback both live
        # in the get_db dependency (see above).
        # Middleware order (outer → inner): CORS → error_handler. Both
        # registration calls insert at index 0 in Starlette, so CORS (added
        # last) ends up outermost: a route exception is first converted to a
        # JSON response by error_handler, then gets CORS headers from CORS.
        # That keeps error responses usable from allowed browser origins.
        app.middleware("http")(error_handler_middleware)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=setting.CORS_ORIGINS,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "Authorization"],
        )

        # Per-request DB connection gate: see get_db()
        global _db_semaphore_capacity
        _db_semaphore_capacity = _max_concurrent_db_requests(
            setting.DATABASE_POOL_SIZE
        )

        # Reinitialize logger with config parameters
        init_logger()
        logger.info(
            f"Logger initialized with config: file={Application.setting.LOG_FILE_NAME}, level={Application.setting.LOG_LEVEL}"
        )

        return app
