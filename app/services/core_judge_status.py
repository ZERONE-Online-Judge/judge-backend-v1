"""Share the relay's latest eligible Core agent count with Contest API workers."""

from redis import RedisError

from app.services.result_cache import _client
from app.settings import settings

RELAY_NODE_NAME = "core-contest-dispatcher"
_KEY = "zoj:judge:v1:core-contest-online-nodes"
_TTL_SECONDS = 30


def record_online_nodes(count: int) -> None:
    if not settings.redis_url or type(count) is not int or count < 0:
        return
    try:
        _client(settings.redis_url).set(_KEY, count, ex=_TTL_SECONDS)
    except RedisError:
        pass


def read_online_nodes() -> int | None:
    if not settings.redis_url:
        return None
    try:
        value = _client(settings.redis_url).get(_KEY)
        return int(value) if value is not None and value.isdecimal() else None
    except RedisError:
        return None
