#!/usr/bin/env python
# encoding: utf-8
import time
from functools import wraps
from typing import Optional
from fastapi import HTTPException, Request
from utils.logger import logger


def _resolve_trusted_proxy_hops(override: Optional[int]) -> int:
    """Number of trusted reverse-proxy hops in front of the app.

    `override` wins when provided (tests). Otherwise read
    RATE_LIMIT_TRUSTED_PROXY_HOPS from app settings, defaulting to 0 when the
    app isn't built yet (e.g. unit tests) or the field is unset.
    """
    if override is not None:
        return override
    try:
        from app import Application
        hops = getattr(Application.setting, "RATE_LIMIT_TRUSTED_PROXY_HOPS", 0)
        return int(hops) if hops else 0
    except Exception as e:
        # App not built yet (unit tests) or setting unreadable: default to the
        # safe 0-hops behaviour (ignore XFF). Logged at debug so a genuine
        # misconfiguration is still discoverable without noising up the logs.
        logger.debug(
            f"Could not read RATE_LIMIT_TRUSTED_PROXY_HOPS, defaulting to 0 "
            f"({type(e).__name__}: {e})"
        )
        return 0


def _client_ip(request: Request, trusted_proxy_hops: int) -> str:
    """Best-effort client IP used as the rate-limit bucket key.

    With 0 trusted hops the app is assumed directly exposed, so ONLY the
    transport peer (request.client.host) is trusted and X-Forwarded-For is
    ignored — a direct client can set it to anything, and trusting it would
    let an attacker rotate the forged IP to dodge the limit, or pin a victim
    IP to lock them out.

    With N > 0 trusted hops, the real client is the Nth entry from the RIGHT
    of X-Forwarded-For: each trusted proxy appends the address it saw, so the
    Nth-from-right entry is the address the OUTERMOST trusted proxy observed.
    Everything further left is client-supplied and is not trusted. If the
    header has fewer than N entries, we clamp to the leftmost one.
    """
    if trusted_proxy_hops > 0:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                idx = len(parts) - trusted_proxy_hops
                if idx < 0:
                    idx = 0
                return parts[idx]
    return request.client.host if request.client else "unknown"


def rate_limit(max_requests: int = 5, window_seconds: int = 60,
               store: Optional[dict] = None,
               trusted_proxy_hops: Optional[int] = None):
    """Rate limit decorator using Redis, with an in-memory fallback.

    The decorated function must accept `request: Request` as a parameter for
    FastAPI to inject the Request object.

    Window semantics differ by backend (both cap `max_requests` per
    `window_seconds`): the Redis path is a FIXED window (INCR + first-hit
    EXPIRE), while the in-memory fallback is a SLIDING window (timestamp
    list). The fallback is per-process, so under multiple workers the
    effective limit is roughly `max_requests * worker_count` for as long as
    Redis is unavailable.

    Args:
        store: in-memory bucket dict. Defaults to a fresh per-decorator dict.
            The same dict is exposed as `wrapper._rate_limit_store` so tests
            can clear it instead of depending on process-lifetime state.
        trusted_proxy_hops: overrides RATE_LIMIT_TRUSTED_PROXY_HOPS (see
            `_client_ip`). None (default) reads it from app settings per call.
    """
    _MEMORY_STORE_MAX_KEYS = 10000
    _memory_store: dict = store if store is not None else {}

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # Extract Request from FastAPI-injected parameters
            request = kwargs.get("request")
            if request is None:
                for arg in args:
                    if isinstance(arg, Request):
                        request = arg
                        break
            if request is None:
                return await func(*args, **kwargs)

            client_ip = _client_ip(
                request, _resolve_trusted_proxy_hops(trusted_proxy_hops)
            )
            key = f"rate_limit:{func.__name__}:{client_ip}"

            # Try Redis first: atomic INCR + EXPIRE-on-first (single Lua script).
            try:
                from app import Application
                redis_client = Application.redis_client
                if redis_client:
                    count = redis_client.incr_with_expire(key, window_seconds)
                    if count > max_requests:
                        logger.warning(f"Rate limit exceeded for {client_ip} on {func.__name__}")
                        raise HTTPException(
                            status_code=429,
                            detail="Too many requests. Please try again later."
                        )
                    return await func(*args, **kwargs)
            except HTTPException:
                raise
            except Exception as e:
                # Redis is configured but failed. Degrade to the in-memory
                # limiter below, but surface it: silently dropping to a weaker,
                # per-process limiter must be visible to ops.
                logger.warning(
                    f"Rate limit Redis backend unavailable, falling back to "
                    f"in-memory ({type(e).__name__}: {e})"
                )

            # Fallback to in-memory rate limiting (sliding window).
            now = time.time()
            if key not in _memory_store:
                _memory_store[key] = []

            _memory_store[key] = [t for t in _memory_store[key] if now - t < window_seconds]

            if len(_memory_store[key]) >= max_requests:
                logger.warning(f"Rate limit exceeded for {client_ip} on {func.__name__}")
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests. Please try again later."
                )

            _memory_store[key].append(now)

            # Periodically purge expired entries so the store cannot grow unbounded.
            if len(_memory_store) > _MEMORY_STORE_MAX_KEYS:
                for k in list(_memory_store):
                    _memory_store[k] = [t for t in _memory_store[k] if now - t < window_seconds]
                    if not _memory_store[k]:
                        del _memory_store[k]

            return await func(*args, **kwargs)

        # Expose the bucket so tests (and introspection) can clear/inspect it.
        wrapper._rate_limit_store = _memory_store
        return wrapper
    return decorator
