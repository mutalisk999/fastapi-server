#!/usr/bin/env python
# encoding: utf-8
from pydantic_settings import BaseSettings
from typing import Optional, List


class BaseConfig(BaseSettings):
    model_config = {"case_sensitive": True}
    # JWT configuration
    JWT_SECRET: Optional[str] = None

    # Database configuration
    DATABASE_USER: Optional[str] = None
    DATABASE_PASS: Optional[str] = None
    DATABASE_HOST: Optional[str] = "localhost"
    DATABASE_PORT: int = 3306
    DATABASE_NAME: Optional[str] = None
    DATABASE_CHARSET: Optional[str] = "utf8mb4"
    DATABASE_POOL_SIZE: int = 5

    # Redis configuration
    REDIS_URL: Optional[str] = "redis://localhost:6379/0"

    # CORS configuration
    CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # Server configuration
    SERVER_HOST: str = "0.0.0.0"
    SERVER_PORT: int = 7788

    # Rate limiting: number of trusted reverse-proxy hops in front of the app.
    # 0 (default) = the app is directly exposed; only the transport peer is
    # trusted and X-Forwarded-For is ignored (a direct client can forge it).
    # N > 0 = the app sits behind N trusted proxies; the client IP is taken as
    # the Nth entry from the right of X-Forwarded-For. Set this to EXACTLY the
    # number of proxies you control, no more: an overestimate trusts a
    # client-supplied hop. See utils.rate_limit._client_ip.
    RATE_LIMIT_TRUSTED_PROXY_HOPS: int = 0

    # Mock authentication (dev/testing only). When False, the login endpoint
    # rejects all users until a real user store is wired in.
    MOCK_AUTH_ENABLED: bool = True

    # Logger configuration
    LOG_FILE_NAME: Optional[str] = "app.log"
    LOG_LEVEL: Optional[str] = "INFO"
    LOG_FILE_SIZE: int = 10*1024*1024
    LOG_BACKUP_COUNT: int = 5
