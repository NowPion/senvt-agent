import asyncio
from contextlib import asynccontextmanager, AsyncExitStack
from time import monotonic

import asyncpg

from .models import CatalogItem, DatabaseConnection, Probe, Session, SlowQuery, Snapshot, label, sql_operation, version
from .ssh import DatabaseSSHRoute
from .tls import tls_target


class _SocketLoop:
    """Keep asyncpg's SSLRequest/start_tls and route even CancelRequest through SSH."""

    def __init__(self, open_socket, host: str, port: int):
        self._loop = asyncio.get_running_loop()
        self._open_socket = open_socket
        self._address = (host, port)

    def __getattr__(self, name):
        return getattr(self._loop, name)

    async def create_connection(self, protocol_factory, host, port, **kwargs):
        if (host, port) != self._address or 'sock' in kwargs:
            raise ValueError('Unexpected PostgreSQL endpoint')
        if kwargs.get('ssl'):
            kwargs['server_hostname'] = host
        return await self._loop.create_connection(protocol_factory, sock=await self._open_socket(), **kwargs)


@asynccontextmanager
async def connect(profile: DatabaseConnection, password: str, *, ssh: DatabaseSSHRoute | None = None):
    host, context = await asyncio.to_thread(tls_target, profile, ssh)
    async with AsyncExitStack() as stack:
        loop = None
        if ssh:
            open_socket = await stack.enter_async_context(ssh.tunnel(profile))
            loop = _SocketLoop(open_socket, host, profile.port)
        connection = await asyncpg.connect(
            host=host, port=profile.port, user=profile.username, password=password, loop=loop,
            database=profile.database, ssl=context or False, direct_tls=False if ssh else None,
            timeout=4, command_timeout=4,
            server_settings={'application_name': 'senvt-monitor', 'default_transaction_read_only': 'on',
                             'search_path': 'pg_catalog', 'statement_timeout': '3000'},
        )
        try:
            yield connection
        finally:
            await connection.close(timeout=1)


async def inspect(profile: DatabaseConnection, password: str, *, full: bool, ssh: DatabaseSSHRoute | None = None) -> Probe:
    start = monotonic()
    async with connect(profile, password, ssh=ssh) as connection:
        server = await connection.fetchval('SHOW server_version')
        latency = round((monotonic() - start) * 1000, 2)
        if not full:
            return Probe(latency_ms=latency)
        report = Snapshot(latency_ms=latency, version=version(server))
        await collect(connection, report)
        return report


async def collect(connection: asyncpg.Connection, report: Snapshot):
    stats = await connection.fetchrow('''
        SELECT (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS connections,
               current_setting('max_connections')::int AS max_connections,
               extract(epoch FROM now() - pg_postmaster_start_time())::bigint AS uptime_sec,
               xact_commit AS commits, xact_rollback AS rollbacks, deadlocks,
               blks_hit AS cache_hits, blks_read AS disk_reads,
               pg_has_role(current_user, 'pg_read_all_stats', 'USAGE') AS all_stats
        FROM pg_stat_database WHERE datname = current_database()
    ''')
    report.metrics.update({key: value for key, value in stats.items() if key != 'all_stats' and value is not None})
    if not stats['all_stats']:
        report.warnings.append('当前账号没有 pg_read_all_stats 权限，部分会话和查询统计不可见。')
    try:
        rows = await connection.fetch('''
            SELECT datname, pg_database_size(oid) AS bytes FROM pg_database
            WHERE datallowconn AND has_database_privilege(oid, 'CONNECT')
            ORDER BY datname LIMIT 100
        ''')
        report.databases = [CatalogItem(name=label(row['datname']), size_bytes=row['bytes']) for row in rows]
    except asyncpg.PostgresError:
        report.warnings.append('无法读取数据库容量，请检查 CONNECT 权限或稍后重试。')
    try:
        rows = await connection.fetch('''
            SELECT schemaname, relname, n_live_tup, pg_total_relation_size(relid) AS bytes
            FROM pg_stat_user_tables WHERE has_table_privilege(relid, 'SELECT')
            ORDER BY bytes DESC NULLS LAST LIMIT 100
        ''')
        report.objects = [CatalogItem(name=label(row['relname']), schema_name=label(row['schemaname']),
                                      count=row['n_live_tup'], size_bytes=row['bytes']) for row in rows]
    except asyncpg.PostgresError:
        report.warnings.append('读取表统计失败，请检查 pg_stat_user_tables 权限或表数量。')
    try:
        rows = await connection.fetch('''
            SELECT pid, datname, usename, state, wait_event_type,
                   substring(ltrim(query) FROM '^[a-zA-Z]{1,12}') AS operation,
                   to_jsonb(a)->>'query_id' AS fingerprint,
                   extract(epoch FROM clock_timestamp() - query_start)::float8 * 1000 AS elapsed_ms
            FROM pg_stat_activity a WHERE backend_type = 'client backend'
              AND pid <> pg_backend_pid() AND state <> 'idle'
            ORDER BY query_start NULLS LAST LIMIT 50
        ''')
        report.sessions = [Session(
            id=row['pid'], database=label(row['datname']), username=label(row['usename']),
            state=' · '.join(filter(None, (row['state'], row['wait_event_type']))),
            operation=sql_operation(row['operation']), elapsed_ms=row['elapsed_ms'], fingerprint=row['fingerprint'],
        ) for row in rows]
    except asyncpg.PostgresError:
        report.warnings.append('无法读取活动会话，请检查 pg_stat_activity 权限。')
    try:
        # Resolve only the installed extension's namespace. No identifier is interpolated into SQL.
        installed = await connection.fetchval('''
            SELECT set_config('search_path', 'pg_catalog,' || quote_ident(n.nspname), false)
            FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname = 'pg_stat_statements'
        ''')
        if not installed:
            report.warnings.append('当前库未安装 pg_stat_statements，仍可查看活动连接中的长查询。')
            return
        try:
            rows = await connection.fetch('''
                SELECT substring(ltrim(query) FROM '^[a-zA-Z]{1,12}') AS operation,
                       queryid::text AS fingerprint, calls, rows AS rows_count,
                       mean_exec_time AS average_ms, max_exec_time AS maximum_ms, total_exec_time AS total_ms
                FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                  AND queryid IS NOT NULL AND calls > 0 ORDER BY mean_exec_time DESC LIMIT 50
            ''')
        except asyncpg.UndefinedColumnError:
            # Before extension 1.8, planning and execution were not reported separately.
            rows = await connection.fetch('''
                SELECT substring(ltrim(query) FROM '^[a-zA-Z]{1,12}') AS operation,
                       queryid::text AS fingerprint, calls, rows AS rows_count,
                       mean_time AS average_ms, max_time AS maximum_ms, total_time AS total_ms
                FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                  AND queryid IS NOT NULL AND calls > 0 ORDER BY mean_time DESC LIMIT 50
            ''')
        report.slow_queries = [statement(row) for row in rows]
        if not rows:
            report.warnings.append('pg_stat_statements 暂无可见统计，请检查统计开关或等待业务查询。')
    except asyncpg.PostgresError:
        report.warnings.append('无法读取 pg_stat_statements，请检查预加载、扩展版本及读取权限。')


def statement(row) -> SlowQuery:
    return SlowQuery(operation=sql_operation(row['operation']), fingerprint=row['fingerprint'], calls=row['calls'],
                     average_ms=row['average_ms'], maximum_ms=row['maximum_ms'], total_ms=row['total_ms'],
                     rows_count=row['rows_count'])
