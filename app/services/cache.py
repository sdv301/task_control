"""Короткий кэш ответов.

Redis используется, если задан REDIS_URL и сервер отвечает.
Иначе значение живёт в памяти процесса. Ошибка Redis не ломает запрос.
"""
import json
import logging
import os
import threading
import time

logger = logging.getLogger('task_cache')

_lock = threading.Lock()
_memory = {}
_redis = None
_redis_checked = False


def clear():
    """Сбросить клиент и память. Нужно тестам и смене REDIS_URL."""
    global _redis, _redis_checked
    with _lock:
        _memory.clear()
        _redis = None
        _redis_checked = False


def _client():
    global _redis, _redis_checked
    if _redis_checked:
        return _redis
    with _lock:
        if _redis_checked:
            return _redis
        _redis_checked = True
        url = (os.getenv('REDIS_URL') or '').strip()
        if not url:
            return None
        try:
            import redis
            client = redis.Redis.from_url(
                url,
                socket_timeout=0.4,
                socket_connect_timeout=0.4,
                decode_responses=True,
            )
            client.ping()
            _redis = client
        except Exception as exc:
            logger.warning('Redis недоступен, кэш в памяти процесса: %s', exc)
            _redis = None
        return _redis


def cached_json(key, ttl, loader):
    """Вернуть JSON-совместимое значение loader(), повторяя его не дольше ttl секунд."""
    now = time.monotonic()
    cache_key = 'task-app:' + key
    client = _client()
    if client is not None:
        try:
            raw = client.get(cache_key)
            if raw:
                return json.loads(raw)
        except Exception as exc:
            logger.warning('Redis get %s: %s', cache_key, exc)
            client = None
    else:
        with _lock:
            hit = _memory.get(cache_key)
            if hit and hit[0] > now:
                return hit[1]

    value = loader()
    payload = json.dumps(value, ensure_ascii=False)
    if client is not None:
        try:
            client.setex(cache_key, max(int(ttl), 1), payload)
            return value
        except Exception as exc:
            logger.warning('Redis set %s: %s', cache_key, exc)
    with _lock:
        if len(_memory) > 256:
            _memory.clear()
        _memory[cache_key] = (now + ttl, json.loads(payload))
    return json.loads(payload)
