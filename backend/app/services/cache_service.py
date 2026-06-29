"""
Shared Redis-backed cache service with in-process fallback.

This gives the platform one centralized cache abstraction for expensive query
responses. When Redis/ElastiCache is configured, responses are shared across
all backend tasks. If Redis is unavailable, the service falls back to a local
in-memory cache so the application still works safely.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Callable, Dict, Optional, Tuple

from app.core.config import settings

logger = logging.getLogger(__name__)

try:
    import redis
except Exception:  # nosec B110
    redis = None


class CacheService:
    def __init__(self):
        self._lock = Lock()
        self._memory: Dict[str, Tuple[datetime, Any]] = {}
        self._redis_client = self._build_client()
        self._prefix = (settings.REDIS_PREFIX or "msp-assistant").strip() or "msp-assistant"

    def _build_client(self):
        if redis is None:
            return None
        try:
            if settings.REDIS_URL:
                client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
            elif settings.REDIS_HOST:
                client = redis.Redis(
                    host=settings.REDIS_HOST,
                    port=settings.REDIS_PORT,
                    db=settings.REDIS_DB,
                    password=settings.REDIS_PASSWORD or None,
                    decode_responses=True,
                )
            else:
                return None
            client.ping()
            logger.info("Shared Redis cache connected successfully.")
            return client
        except Exception as exc:  # nosec B110
            logger.warning("Redis cache unavailable; using local fallback cache: %s", exc)
            return None

    @property
    def using_redis(self) -> bool:
        return self._redis_client is not None

    def namespaced_key(self, namespace: str, key: str) -> str:
        return f"{self._prefix}:{namespace}:{key}"

    def get(self, namespace: str, key: str) -> Optional[Any]:
        namespaced = self.namespaced_key(namespace, key)
        if self._redis_client:
            try:
                payload = self._redis_client.get(namespaced)
                if payload:
                    return json.loads(payload)
            except Exception as exc:  # nosec B110
                logger.warning("Redis cache get failed for %s: %s", namespaced, exc)
        with self._lock:
            entry = self._memory.get(namespaced)
            if not entry:
                return None
            expires_at, value = entry
            if datetime.now(UTC) >= expires_at:
                self._memory.pop(namespaced, None)
                return None
            return value

    def set(self, namespace: str, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        ttl = int(ttl_seconds or settings.CACHE_DEFAULT_TTL_SECONDS or 3600)
        namespaced = self.namespaced_key(namespace, key)
        serialized = json.dumps(value, default=str)
        if self._redis_client:
            try:
                self._redis_client.setex(namespaced, ttl, serialized)
            except Exception as exc:  # nosec B110
                logger.warning("Redis cache set failed for %s: %s", namespaced, exc)
        with self._lock:
            self._memory[namespaced] = (datetime.now(UTC) + timedelta(seconds=ttl), value)

    def delete(self, namespace: str, key: str) -> None:
        namespaced = self.namespaced_key(namespace, key)
        if self._redis_client:
            try:
                self._redis_client.delete(namespaced)
            except Exception as exc:  # nosec B110
                logger.warning("Redis cache delete failed for %s: %s", namespaced, exc)
        with self._lock:
            self._memory.pop(namespaced, None)

    def get_or_set(
        self,
        namespace: str,
        key: str,
        fetcher: Callable[[], Any],
        ttl_seconds: Optional[int] = None,
    ) -> Any:
        cached = self.get(namespace, key)
        if cached is not None:
            return cached
        value = fetcher()
        self.set(namespace, key, value, ttl_seconds=ttl_seconds)
        return value

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": True,
            "backend": "redis" if self._redis_client else "memory-fallback",
            "prefix": self._prefix,
            "default_ttl_seconds": int(settings.CACHE_DEFAULT_TTL_SECONDS or 3600),
        }


_cache_service: Optional[CacheService] = None


def get_cache_service() -> CacheService:
    global _cache_service
    if _cache_service is None:
        _cache_service = CacheService()
    return _cache_service
