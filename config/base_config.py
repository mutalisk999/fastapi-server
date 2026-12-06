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
    # REDIS_MODE selects the client topology: standalone | sentinel | cluster.
    #   standalone (default): single node via REDIS_URL (backward compatible).
    #   sentinel: REDIS_SENTINELS ("host:port,host:port") + REDIS_SENTINEL_MASTER.
    #     Passwords are SEPARATE: REDIS_PASSWORD authenticates to the data master,
    #     REDIS_SENTINEL_PASSWORD authenticates to the sentinels themselves.
    #   cluster: REDIS_CLUSTER_NODES ("host:port,host:port") + REDIS_PASSWORD.
    REDIS_MODE: Optional[str] = "standalone"
    REDIS_URL: Optional[str] = "redis://localhost:6379/0"
    REDIS_PASSWORD: Optional[str] = None
    REDIS_SENTINELS: Optional[str] = None
    REDIS_SENTINEL_MASTER: Optional[str] = None
    REDIS_SENTINEL_PASSWORD: Optional[str] = None
    REDIS_CLUSTER_NODES: Optional[str] = None

    # etcd configuration (service registry / keepalive / pub-sub via lease+watch).
    # ETCD_ENABLED defaults False: the client is opt-in and startup is unaffected
    # until wired in and enabled.
    ETCD_ENABLED: bool = False
    ETCD_HOST: Optional[str] = "127.0.0.1"
    ETCD_PORT: int = 2379
    ETCD_PROTOCOL: Optional[str] = "http"
    ETCD_USERNAME: Optional[str] = None
    ETCD_PASSWORD: Optional[str] = None
    ETCD_TIMEOUT: Optional[int] = None
    # Default lease TTL (seconds) for register()/publish(); keepalive refreshes
    # at roughly TTL/3 so a single missed refresh does not expire the key.
    ETCD_LEASE_TTL: int = 10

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
