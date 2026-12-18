"""Bounded, single-table reads. Only catalog identifiers and closed sets of operators become SQL."""
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, OnErrorOmit, TypeAdapter

from app.security.vault import scrub_sensitive_text
from . import mysql, postgres
from .models import DatabaseConnection, valid_public_text
from .ssh import DatabaseSSHRoute


_NAME = r'^[\p{L}_][\p{L}\p{N}_$]{0,63}$'
_SCHEMA_NAME = r'^[\p{L}\p{N}_][\p{L}\p{N}_$-]{0,63}$'
Name = Annotated[str, Field(pattern=_NAME)]
SchemaName = Annotated[str, Field(pattern=_SCHEMA_NAME)]
_SENSITIVE = re.compile(r'passw|passwd|pwd|secret|credential|token|cookie|session|auth|encrypted|private|api_?key|'
                        r'access_?key|signing|salt|hash|mobile|phone|email|身份证|密码|密钥|令牌|手机|邮箱', re.I)
_OPS = {'eq': '=', 'ne': '<>', 'gt': '>', 'lt': '<', 'ge': '>=', 'le': '<='}
_NUMERIC = {'integer', 'int', 'bigint', 'smallint', 'tinyint', 'mediumint', 'numeric', 'decimal', 'float',
            'real', 'double', 'double precision'}
_ALLOWED = _NUMERIC | {'text', 'varchar', 'character varying', 'char', 'character', 'date', 'timestamp',
                       'timestamp with time zone', 'timestamp without time zone', 'datetime', 'time', 'uuid',
                       'boolean', 'longtext', 'mediumtext', 'tinytext'}


class Request(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class Search(Request):
    search: str = Field(default='', max_length=80, pattern=r'^[^\x00]*$')


class Table(Request):
    schema_name: SchemaName
    table: Name


class Condition(Request):
    field: Name
    op: Literal['eq', 'ne', 'gt', 'lt', 'ge', 'le', 'null', 'not_null', 'contains']
    value: str = Field(default='', max_length=200, pattern=r'^[^\x00]*$')


class Count(Table):
    condition: Condition | None = None


class Query(Table):
    columns: list[Name] = Field(min_length=1, max_length=20)
    condition: Condition | None = None
    order: Name | None = None
    descending: bool = False
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10000)
    explain: bool = False


_PG_TABLES = """SELECT schemaname AS schema_name, tablename AS name FROM pg_tables
    WHERE schemaname !~ '^pg_' AND schemaname <> 'information_schema'
      AND has_table_privilege(format('%I.%I',schemaname,tablename), 'SELECT')
      AND strpos(lower(schemaname || '.' || tablename), lower($1)) > 0 ORDER BY 1, 2 LIMIT 201"""
_MY_TABLES = """SELECT TABLE_SCHEMA AS schema_name, TABLE_NAME AS name FROM information_schema.TABLES
    WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_SCHEMA = DATABASE()
      AND TABLE_SCHEMA NOT IN ('sys','mysql','information_schema','performance_schema')
      AND LOCATE(LOWER(%s), LOWER(CONCAT(TABLE_SCHEMA,'.',TABLE_NAME))) > 0 ORDER BY 1, 2 LIMIT 201"""
_PG_FIELDS = """SELECT c.column_name AS name, c.data_type AS kind
    FROM information_schema.columns c JOIN pg_tables t ON t.schemaname=c.table_schema AND t.tablename=c.table_name
    WHERE c.table_schema = $1 AND c.table_name = $2 AND c.table_schema !~ '^pg_' AND c.table_schema <> 'information_schema'
      AND c.domain_name IS NULL AND has_table_privilege(format('%I.%I',t.schemaname,t.tablename), 'SELECT')
    ORDER BY c.ordinal_position LIMIT 512"""
_MY_FIELDS = """SELECT c.COLUMN_NAME AS name, c.DATA_TYPE AS kind FROM information_schema.COLUMNS c
    JOIN information_schema.TABLES t USING (TABLE_SCHEMA, TABLE_NAME) WHERE t.TABLE_TYPE='BASE TABLE'
    AND c.TABLE_SCHEMA = %s AND c.TABLE_NAME = %s AND c.TABLE_SCHEMA = DATABASE()
    AND c.TABLE_SCHEMA NOT IN ('sys','mysql','information_schema','performance_schema')
    ORDER BY c.ORDINAL_POSITION LIMIT 512"""
_PG_KEYS = """SELECT idx.relname AS name, i.indisprimary AS pk, i.indisunique AS is_unique, a.attname AS col
    FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace
    JOIN pg_class idx ON idx.oid = i.indexrelid CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(num, seq)
    JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.num
    WHERE n.nspname=$1 AND t.relname=$2 AND k.seq <= i.indnkeyatts ORDER BY i.indisprimary DESC, idx.relname, k.seq LIMIT 512"""
_MY_KEYS = """SELECT INDEX_NAME AS name, INDEX_NAME='PRIMARY' AS pk, NON_UNIQUE=0 AS is_unique, COLUMN_NAME AS col
    FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME IS NOT NULL
    ORDER BY pk DESC, INDEX_NAME, SEQ_IN_INDEX LIMIT 512"""


_DATABASE_NAMES = TypeAdapter(list[OnErrorOmit[SchemaName]])
_MY_SYSTEM_DATABASES = {'mysql', 'information_schema', 'performance_schema', 'sys'}


async def database_names(profile: DatabaseConnection, password: str, *, ssh: DatabaseSSHRoute | None = None) -> list[str]:
    if profile.engine == 'postgresql':
        async with postgres.connect(profile, password, ssh=ssh) as conn:
            rows = await conn.fetch('''
                SELECT datname AS name FROM pg_database
                WHERE datallowconn AND NOT datistemplate AND has_database_privilege(oid, 'CONNECT')
                ORDER BY datname LIMIT 201
            ''')
    elif profile.engine == 'mysql':
        async with mysql.connect(profile, password, ssh=ssh) as cursor:
            await cursor.execute('''
                SELECT SCHEMA_NAME AS name FROM information_schema.SCHEMATA
                WHERE SCHEMA_NAME NOT IN ('sys','mysql','information_schema','performance_schema')
                ORDER BY SCHEMA_NAME LIMIT 201
            ''')
            rows = await cursor.fetchall()
    else:
        raise HTTPException(422, '仅 MySQL 和 PostgreSQL 连接支持同步库名')
    if len(rows) > 200:
        raise HTTPException(422, '可见数据库超过 200 个，请缩小只读账号的授权范围后重试')
    if profile.engine == 'postgresql':
        # Passed as a connection parameter, never interpolated into SQL identifiers.
        return sorted({name for row in rows if (name := row['name']) and len(name) <= 128 and valid_public_text(name)})
    names = _DATABASE_NAMES.validate_python([row['name'] for row in rows])
    return sorted({name for name in names if name.lower() not in _MY_SYSTEM_DATABASES and scrub_sensitive_text(name) == name})


async def read(profile: DatabaseConnection, password: str, body: Search | Table, *, ssh: DatabaseSSHRoute | None = None) -> dict:
    if profile.engine not in ('postgresql', 'mysql') or not profile.database:
        raise HTTPException(422, '只读查询需要指定 MySQL 或 PostgreSQL 数据库名')
    if profile.engine == 'postgresql':
        async with postgres.connect(profile, password, ssh=ssh) as conn, conn.transaction(readonly=True):
            return await _run(conn.fetch, body, pg=True)
    if isinstance(body, Table) and body.schema_name != profile.database:
        raise HTTPException(422, '只能查询当前选定的 MySQL 数据库')
    connection = mysql.connect(profile, password, ssh=ssh) if ssh else mysql.connect(profile, password)
    async with connection as cursor:
        # EXPLAIN emits a Note with the expanded statement, including filter values.
        await cursor.execute('SET SESSION MAX_EXECUTION_TIME=3000, SESSION sql_notes=0')
        await cursor.execute('START TRANSACTION READ ONLY')

        async def fetch(sql, *args):
            await cursor.execute(sql, args or None)
            return await cursor.fetchall()

        return await _run(fetch, body, pg=False)


async def _run(fetch: Callable[..., Awaitable], body: Search | Table, *, pg: bool) -> dict:
    if isinstance(body, Search):
        rows = await fetch(_PG_TABLES if pg else _MY_TABLES, body.search)
        return {'tables': [{'schema_name': row['schema_name'], 'table': row['name']} for row in rows[:200]],
                'more': len(rows) > 200}
    fields = await fetch(_PG_FIELDS if pg else _MY_FIELDS, body.schema_name, body.table)
    if not fields:
        raise HTTPException(404, '表不存在或账号没有读取权限，请刷新表列表')
    columns = [{'name': f['name'], 'type': f['kind'], 'restricted': bool(_SENSITIVE.search(f['name']))
                or f['kind'] not in _ALLOWED or not f['name'].replace('$', '_').isidentifier()} for f in fields]
    keys = await fetch(_PG_KEYS if pg else _MY_KEYS, body.schema_name, body.table)
    indexes = {}
    primary = []
    for row in keys:
        index = indexes.setdefault(row['name'], {'name': row['name'], 'unique': bool(row['is_unique']), 'columns': []})
        index['columns'].append(row['col'])
        if row['pk']:
            primary.append(row['col'])
    if not isinstance(body, (Count, Query)):
        return {'columns': columns, 'indexes': list(indexes.values()), 'primary_key': primary}
    allowed = {c['name']: c['type'] for c in columns if not c['restricted']}
    requested = set()
    if isinstance(body, Query):
        requested.update(body.columns)
        if len(requested) != len(body.columns):
            raise HTTPException(422, '查询字段不能重复')
        if body.order:
            requested.add(body.order)
    if body.condition:
        requested.add(body.condition.field)
    if not requested <= allowed.keys():
        raise HTTPException(422, '不支持读取、筛选或排序所选字段，请核对权限和字段类型')
    quote = '"' if pg else '`'
    cast = 'text' if pg else 'char'

    def identifier(name):
        return f'{quote}{name}{quote}'

    def display(name):
        return f'CAST({identifier(name)} AS {cast})'

    select = 'COUNT(*) AS total' if isinstance(body, Count) else ', '.join(
        f'LEFT({display(name)}, 513) AS c{i}' for i, name in enumerate(body.columns)
    )
    statement = f'SELECT {select} FROM {identifier(body.schema_name)}.{identifier(body.table)}'
    params = []
    if cond := body.condition:
        field = identifier(cond.field)
        marker = '$1' if pg else '%s'
        if cond.op in ('null', 'not_null'):
            clause = f'{field} IS ' + ('NULL' if cond.op == 'null' else 'NOT NULL')
        elif cond.op == 'contains':
            clause = f'POSITION({marker} IN {display(cond.field)}) > 0'
            params.append(cond.value)
        else:
            kind = allowed[cond.field]
            if kind in _NUMERIC:
                try:
                    number = Decimal(cond.value)
                except InvalidOperation:
                    number = None
                if number is None or not number.is_finite() or abs(number.adjusted()) > 308:
                    raise HTTPException(422, '筛选值须为有效数值')
                params.append(number)
                if pg:
                    marker += '::numeric'
            else:
                params.append(cond.value)
                if pg and kind not in {'character varying', 'text', 'character'}:
                    marker = f'CAST({marker}::text AS {kind})'
            clause = f'{field} {_OPS[cond.op]} {marker}'
        statement += f' WHERE {clause}'
    if isinstance(body, Count):
        return {'count': (await fetch(statement, *params))[0]['total']}
    order = [body.order] if body.order else []
    order.extend(name for name in primary if name in allowed and name not in order)
    if not order:
        order = [body.columns[0]]
    direction = 'DESC' if body.descending else 'ASC'
    if pg and body.descending:
        direction += ' NULLS LAST'
    statement += ' ORDER BY ' + ', '.join(f'{identifier(col)} {direction}' for col in order)
    statement += f' LIMIT {body.limit + 1} OFFSET {body.offset}'
    result = {'statement': statement, 'plan': [], 'rows': [], 'more': False, 'truncated': False}
    if body.explain:
        plan = await fetch(('EXPLAIN (FORMAT JSON) ' if pg else 'EXPLAIN ') + statement, *params)
        # Raw optimizer predicates can reproduce bound values. Keep the access method and estimates only.
        if pg:
            nodes = [json.loads(plan[0][0])[0]['Plan']]
            while nodes and len(result['plan']) < 40:
                node = nodes.pop()
                result['plan'].append(f"{node['Node Type']} · 预计 {node['Plan Rows']} 行 · 成本 {node['Total Cost']}")
                nodes.extend(reversed(node.get('Plans', [])))
        else:
            result['plan'] = [f"{row['type']} · 预计 {row['rows']} 行 · 索引 {row['key'] or '无'}" for row in plan[:40]]
        return result
    data = await fetch(statement, *params)
    result['more'] = len(data) > body.limit
    for row in data[:body.limit]:
        values = []
        for value in row.values():
            if value is not None and len(value) > 512:
                value = value[:512] + '…'
                result['truncated'] = True
            values.append(scrub_sensitive_text(value) if value else value)
        result['rows'].append(values)
    return result
