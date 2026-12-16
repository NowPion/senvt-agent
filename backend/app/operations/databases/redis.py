import asyncio
from contextlib import asynccontextmanager, AsyncExitStack
from datetime import UTC, datetime
import re
import ssl
from time import monotonic

import asyncssh
from redis.asyncio import Connection, ConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError, ResponseError

from .models import CatalogItem, DatabaseConnection, Probe, Session, SlowQuery, Snapshot, version
from .ssh import DatabaseSSHRoute
from .tls import tls_target


_INFO = {
    'uptime_in_seconds': 'uptime_sec', 'connected_clients': 'connections', 'blocked_clients': 'blocked',
    'maxclients': 'max_connections', 'used_memory': 'memory_bytes', 'used_memory_peak': 'peak_bytes',
    'instantaneous_ops_per_sec': 'ops_sec', 'keyspace_hits': 'cache_hits', 'keyspace_misses': 'cache_misses',
    'evicted_keys': 'evictions', 'expired_keys': 'expired',
}
_COMMANDS = frozenset('GET SET DEL UNLINK EXISTS MGET MSET GETSET GETDEL GETEX INCR INCRBY DECR DECRBY '
                      'EXPIRE TTL PTTL SETEX SETNX PSETEX APPEND GETRANGE SETRANGE STRLEN INCRBYFLOAT '
                      'HGET HSET HMGET HMSET HGETALL HDEL HINCRBY HKEYS HLEN HSCAN HVALS HEXISTS '
                      'LPUSH RPUSH LPOP RPOP BLPOP BRPOP LLEN LRANGE LTRIM LREM LINDEX LMOVE '
                      'SADD SREM SCARD SMEMBERS SISMEMBER SSCAN SINTER SUNION SDIFF SPOP '
                      'ZADD ZCARD ZCOUNT ZRANGE ZREVRANGE ZRANGEBYSCORE ZREM ZSCAN ZSCORE ZRANK '
                      'XADD XREAD XREADGROUP XACK XRANGE XLEN XPENDING EVAL EVALSHA EVAL_RO EVALSHA_RO '
                      'FCALL FCALL_RO SCRIPT KEYS SCAN TYPE SORT DUMP RESTORE RENAME MIGRATE COPY '
                      'PUBLISH SUBSCRIBE PSUBSCRIBE MULTI EXEC WATCH UNWATCH FLUSHDB FLUSHALL '
                      'INFO CLIENT PING COMMAND SELECT AUTH SLOWLOG CONFIG DBSIZE SAVE BGSAVE '
                      'JSON.GET JSON.SET FT.SEARCH FT.AGGREGATE'.split())


def command_name(value: bytes | str) -> str:
    if isinstance(value, bytes):
        value = value[:32].decode('ascii', errors='replace')
    verb = value.partition(' ')[0].upper()
    return verb if verb in _COMMANDS else '其他'


def slow_entry(item) -> SlowQuery:
    duration = item['duration'] / 1000
    return SlowQuery(operation=command_name(item['command']), fingerprint=str(item['id']), calls=1,
                     started_at=datetime.fromtimestamp(item['start_time'], UTC),
                     average_ms=duration, maximum_ms=duration, total_ms=duration)


def populate_info(report: Snapshot, info: dict):
    report.version = version(info.get('redis_version', ''))
    report.metrics.update({key: int(info[source]) for source, key in _INFO.items() if source in info})
    for name, data in info.items():
        if re.fullmatch(r'db[0-9]+', name) and isinstance(data, dict):
            report.objects.append(CatalogItem(name=name, count=data['keys'], expires=data.get('expires'),
                                              avg_ttl_ms=data.get('avg_ttl')))
            if len(report.objects) == 100:
                break


class _TunnelConnection(Connection):
    def __init__(self, *, open_socket, context, **kwargs):
        super().__init__(**kwargs)
        self._open_socket = open_socket
        self._context = context

    async def _connect(self):
        # Redis can reconnect between commands. Never reuse a consumed socket or dial the host directly.
        async with asyncio.timeout(self.socket_connect_timeout):
            self._reader, self._writer = await asyncio.open_connection(
                sock=await self._open_socket(), ssl=self._context,
                server_hostname=self.host if self._context else None,
            )


@asynccontextmanager
async def connect(profile: DatabaseConnection, password: str, ssh: DatabaseSSHRoute | None):
    options = dict(port=profile.port, username=profile.username or None, password=password or None,
                   db=int(profile.database), socket_connect_timeout=4, socket_timeout=3, max_connections=1,
                   protocol=2, decode_responses=False, retry=Retry(NoBackoff(), 0))
    async with AsyncExitStack() as stack:
        if ssh or profile.ssh:
            name, context = await asyncio.to_thread(tls_target, profile, ssh)
            open_socket = await stack.enter_async_context(ssh.tunnel(profile))
            pool = ConnectionPool(connection_class=_TunnelConnection, host=name, context=context,
                                  open_socket=open_socket, **options)
            client = Redis(connection_pool=pool)
        else:
            client = Redis(host=profile.host, ssl=profile.tls, ssl_check_hostname=profile.tls,
                           ssl_cert_reqs='required', **options)
        stack.push_async_callback(client.aclose, close_connection_pool=True)
        try:
            yield client
        except RedisConnectionError as exc:
            # redis-py wraps transport errors. Keep the existing sanitized SSH/TLS diagnostics.
            if isinstance(exc.__cause__, (asyncssh.Error, ssl.SSLError)):
                raise exc.__cause__ from None
            raise


async def inspect(profile: DatabaseConnection, password: str, *, full: bool, ssh: DatabaseSSHRoute | None = None,
                  metrics_only: bool = False) -> Probe:
    async with connect(profile, password, ssh) as client:
        start = monotonic()
        await client.ping()
        latency = round((monotonic() - start) * 1000, 2)
        if not full:
            return Probe(latency_ms=latency)
        report = Snapshot(latency_ms=latency)
        try:
            populate_info(report, await client.info())
        except ResponseError:
            report.warnings.append('无法读取版本、运行状态和键空间，请检查 INFO 权限。')
        if metrics_only:
            return report
        # CLIENT LIST has no LIMIT option. Do not request unbounded lists on busy instances.
        if report.metrics.get('connections', 2001) > 2000:
            report.warnings.append('连接超过 2,000 或数量未知，已跳过 CLIENT LIST。')
        else:
            try:
                clients = await client.client_list()
                clients.sort(key=lambda row: int(row['idle']))
                for row in clients[:50]:
                    report.sessions.append(Session(
                        id=int(row['id']), database=f"db{int(row['db'])}",
                        state='阻塞' if 'b' in row['flags'] else '已连接',
                        operation=command_name(row['cmd']), elapsed_ms=int(row['idle']) * 1000,
                    ))
            except ResponseError:
                report.warnings.append('无法读取客户端连接，请检查 CLIENT LIST 权限。')
        try:
            entries = await client.slowlog_get(50)
            report.slow_queries = [slow_entry(item) for item in entries]
        except ResponseError:
            report.warnings.append('无法读取慢日志，请检查 SLOWLOG GET 权限。')
        return report
