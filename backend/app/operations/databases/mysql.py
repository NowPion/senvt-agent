import asyncio
from contextlib import asynccontextmanager, AsyncExitStack
import ssl
import struct
import sys
from time import monotonic

import aiomysql
from pymysql.charset import charset_by_name
from pymysql.connections import MAX_PACKET_LEN
from pymysql.constants import CLIENT
from pymysql.err import MySQLError

from .models import CatalogItem, DatabaseConnection, Probe, Session, SlowQuery, Snapshot, label, sql_operation, version
from .ssh import DatabaseSSHRoute
from .tls import tls_target


class MonitorConnection(aiomysql.Connection):
    async def connect_socket(self, sock):
        # aiomysql's TCP connector opens its own socket. For an SSH channel start at
        # the equivalent handshake step, retaining the configured host for TLS.
        self._reader, self._writer = await asyncio.open_connection(sock=sock)
        self._next_seq_id = 0
        await self._get_server_information()
        await self._request_authentication()
        self.connected_time = self._loop.time()
        await self.autocommit(True)

    # aiomysql normally continues without TLS when the server lacks CLIENT.SSL.
    # Check the server handshake before handing over authentication to the driver.
    async def _request_authentication(self):
        if self._ssl_context and not self.server_capabilities & CLIENT.SSL:
            raise ssl.SSLError('TLS required')
        if not self._ssl_context and self._server_auth_plugin == 'mysql_clear_password':
            raise ssl.SSLError('TLS required')
        if self._ssl_context and sys.platform == 'win32' and isinstance(self._loop, asyncio.ProactorEventLoop):
            # IOCP cannot register aiomysql's duplicated socket. Upgrade the same stream before auth.
            self.client_flag |= CLIENT.MULTI_RESULTS
            self.write_packet(struct.pack('<IIB23x', self.client_flag, MAX_PACKET_LEN, charset_by_name(self.charset).id))
            await self._writer.start_tls(self._ssl_context, server_hostname=self.host)
            self._secure = True
            # Only suppress the driver's second SSLRequest. Keep CLIENT.SSL in the client response.
            self.server_capabilities &= ~CLIENT.SSL
            try:
                return await super()._request_authentication()
            finally:
                self.server_capabilities |= CLIENT.SSL
        await super()._request_authentication()

    async def _process_auth(self, plugin_name, auth_packet):
        if not self._ssl_context and plugin_name == b'mysql_clear_password':
            raise ssl.SSLError('TLS required')
        await super()._process_auth(plugin_name, auth_packet)


@asynccontextmanager
async def connect(profile: DatabaseConnection, password: str, *, ssh: DatabaseSSHRoute | None = None):
    tls_name, context = await asyncio.to_thread(tls_target, profile, ssh)
    connection = MonitorConnection(
        host=tls_name, port=profile.port, user=profile.username, db=profile.database or None,
        # aiomysql encodes passwords as latin1 independently of the connection charset.
        password=password.encode().decode('latin1') if not password.isascii() else password,
        connect_timeout=4, charset='utf8mb4', autocommit=True,
        cursorclass=aiomysql.DictCursor, ssl=context,
    )
    async with AsyncExitStack() as stack:
        open_socket = await stack.enter_async_context(ssh.tunnel(profile)) if ssh else None
        stack.callback(connection.close)
        if open_socket:
            sock = await open_socket()
            async with asyncio.timeout(6):
                await connection.connect_socket(sock)
        else:
            await connection._connect()
        async with connection.cursor() as cursor:
            yield cursor


async def inspect(profile: DatabaseConnection, password: str, *, full: bool, ssh: DatabaseSSHRoute | None = None) -> Probe:
    start = monotonic()
    async with connect(profile, password, ssh=ssh) as cursor:
        await cursor.execute('SELECT VERSION() AS server_version')
        result = await cursor.fetchone()
        latency = round((monotonic() - start) * 1000, 2)
        if not full:
            return Probe(latency_ms=latency)
        report = Snapshot(latency_ms=latency, version=version(result['server_version']))
        await collect(cursor, report)
        return report


_STATUS = {
    'Threads_connected': 'connections', 'Threads_running': 'running', 'Uptime': 'uptime_sec',
    'Queries': 'queries', 'Slow_queries': 'slow_count', 'Aborted_connects': 'failed_connections',
    'Innodb_buffer_pool_read_requests': 'buffer_requests', 'Innodb_buffer_pool_reads': 'disk_reads',
}


async def collect(cursor, report: Snapshot):
    try:
        await cursor.execute('''
            SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected', 'Threads_running', 'Uptime',
            'Queries', 'Slow_queries', 'Aborted_connects', 'Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads')
        ''')
        for row in await cursor.fetchall():
            if key := _STATUS.get(row['Variable_name']):
                report.metrics[key] = int(row['Value'])
        await cursor.execute('SELECT @@global.max_connections AS max_connections')
        report.metrics['max_connections'] = (await cursor.fetchone())['max_connections']
    except MySQLError:
        report.warnings.append('无法读取全局状态，请检查 SHOW GLOBAL STATUS 权限。')
    try:
        await cursor.execute('''
            SELECT s.SCHEMA_NAME AS db_name, SUM(t.DATA_LENGTH + t.INDEX_LENGTH) AS size_bytes,
                   COUNT(t.TABLE_NAME) AS table_count
            FROM information_schema.SCHEMATA s LEFT JOIN information_schema.TABLES t
              ON t.TABLE_SCHEMA = s.SCHEMA_NAME AND t.TABLE_TYPE = 'BASE TABLE'
            WHERE s.SCHEMA_NAME NOT IN ('sys','mysql','information_schema','performance_schema')
            GROUP BY s.SCHEMA_NAME ORDER BY size_bytes DESC LIMIT 100
        ''')
        report.databases = [CatalogItem(name=label(row['db_name']), count=row['table_count'], size_bytes=row['size_bytes'])
                            for row in await cursor.fetchall()]
        await cursor.execute('''
            SELECT TABLE_SCHEMA AS db_name, TABLE_NAME AS table_name, TABLE_ROWS AS row_estimate,
                   DATA_LENGTH + INDEX_LENGTH AS size_bytes FROM information_schema.TABLES
            WHERE TABLE_TYPE = 'BASE TABLE' AND (DATABASE() IS NULL OR TABLE_SCHEMA = DATABASE())
              AND TABLE_SCHEMA NOT IN ('sys','mysql','information_schema','performance_schema')
            ORDER BY size_bytes DESC LIMIT 100
        ''')
        report.objects = [CatalogItem(name=label(row['table_name']), schema_name=label(row['db_name']),
                                      count=row['row_estimate'], size_bytes=row['size_bytes'])
                          for row in await cursor.fetchall()]
    except MySQLError:
        report.warnings.append('无法读取库表容量，请检查 information_schema 可见范围。')
    try:
        await cursor.execute('''
            SELECT ID AS session_id, DB AS db_name, USER AS account, COMMAND AS cmd, TIME AS seconds,
                   LEFT(SUBSTRING_INDEX(TRIM(INFO), ' ', 1), 12) AS operation
            FROM information_schema.PROCESSLIST WHERE ID <> CONNECTION_ID() AND COMMAND <> 'Sleep'
            ORDER BY TIME DESC LIMIT 50
        ''')
        report.sessions = [Session(id=row['session_id'], database=label(row['db_name']), username=label(row['account']),
                                   state=row['cmd'], operation=sql_operation(row['operation']),
                                   elapsed_ms=max(0, row['seconds']) * 1000)
                           for row in await cursor.fetchall()]
    except MySQLError:
        report.warnings.append('无法读取活动连接，请检查 PROCESSLIST 权限。')
    try:
        await cursor.execute('''
            SELECT LEFT(SUBSTRING_INDEX(DIGEST_TEXT, ' ', 1), 12) AS operation, DIGEST AS fingerprint,
                   COUNT_STAR AS calls, AVG_TIMER_WAIT AS average_ps, MAX_TIMER_WAIT AS maximum_ps,
                   SUM_TIMER_WAIT AS total_ps, SUM_ROWS_EXAMINED AS rows_count
            FROM performance_schema.events_statements_summary_by_digest
            WHERE DIGEST IS NOT NULL AND COUNT_STAR > 0 AND (DATABASE() IS NULL OR SCHEMA_NAME = DATABASE())
            ORDER BY AVG_TIMER_WAIT DESC LIMIT 50
        ''')
        report.slow_queries = [statement(row) for row in await cursor.fetchall()]
        if not report.slow_queries:
            report.warnings.append('performance_schema 暂无语句摘要，请检查 statements_digest 采集开关或等待业务查询。')
    except MySQLError:
        report.warnings.append('无法读取慢查询，请检查 performance_schema 是否开启及语句摘要表的 SELECT 权限。')


def statement(row) -> SlowQuery:
    # performance_schema statement timers are in picoseconds.
    return SlowQuery(operation=sql_operation(row['operation']), fingerprint=row['fingerprint'], calls=row['calls'],
                     average_ms=row['average_ps'] / 1_000_000_000, maximum_ms=row['maximum_ps'] / 1_000_000_000,
                     total_ms=row['total_ps'] / 1_000_000_000, rows_count=row['rows_count'])
