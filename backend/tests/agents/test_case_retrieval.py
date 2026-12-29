"""Offline retrieval evaluation. The labels below are independent of the matcher."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import update

from app.copilot.knowledge import retrieve
from app.copilot.models import CopilotMemory, CopilotMessage, CopilotSession
from app.db import utcnow


CASES = {
    'disk': ('磁盘空间告警', '历史上日志归档占满根分区'),
    'inode': ('inode 耗尽', '小文件过多，磁盘容量尚有剩余'),
    'oom': ('容器内存超限', '曾发生 OOMKilled'),
    'restart': ('容器反复重启', '进程启动后立即退出'),
    'api503': ('订单接口 HTTP 503', '应用连接池耗尽'),
    'api502': ('订单接口 HTTP 502', '上游网关返回错误'),
    'db': ('数据库连接耗尽', 'PostgreSQL 连接池已满'),
    'dns': ('DNS 解析失败', '应用无法解析域名'),
    'api': ('API 请求超时', '历史上是后端响应慢'),
}


@pytest.fixture
async def corpus(db_session):
    host = uuid4()
    scope = f'ops:{host}:None:None'
    chat = CopilotSession(title='合成评测', host_id=None)
    db_session.add(chat)
    await db_session.flush()
    source = CopilotMessage(session_id=chat.id, role='assistant', content='不读取历史对话原文')
    db_session.add(source)
    await db_session.flush()
    for i, (name, (topic, detail)) in enumerate(CASES.items()):
        db_session.add(CopilotMemory(session_id=chat.id, source_id=source.id, kind='case', topic=topic, detail=detail,
            scope=scope, target_label='演示', slot='case:' + name, updated_at=utcnow() + timedelta(seconds=i)))
    for kind in ('note', 'correction', 'term'):
        db_session.add(CopilotMemory(session_id=chat.id, source_id=source.id, kind=kind, topic='磁盘空间不够',
            detail='非经验不使用模糊匹配', scope=scope, slot=kind + ':other', target_label='演示'))
    await db_session.commit()
    return dict(target=scope, memory_label='演示')


@pytest.mark.parametrize(('question', 'expected'), [
    ('磁盘空间告警', 'disk'), ('请检查根分区快满了', 'disk'), ('No space left on device', 'disk'),
    ('磁盘还有空间但 inode 用光了', 'inode'), ('容器因为 OOM 被杀了', 'oom'),
    ('Pod 报 OOMKilled', 'oom'), ('docker 一直重启怎么办', 'restart'),
    ('订单接口返回 503', 'api503'), ('HTTP 502 订单服务请求失败', 'api502'),
    ('订单接口状态码：503', 'api503'), ('订单接口 HTTP: 502', 'api502'),
    ('Postgres 连接数已达上限', 'db'), ('域名解析不出来', 'dns'), ('接口响应超时', 'api'),
])
async def test_rank_the_expected_case_first_without_fuzzy_matching_other_kinds(db_session, corpus, question, expected):
    rows = await retrieve(db_session, corpus, question, None)
    assert rows and rows[0].topic == CASES[expected][0]
    assert all(r.kind == 'case' for r in rows)
    if expected in ('api502', 'api503'):
        assert len(rows) == 1


@pytest.mark.parametrize('question', [
    '排查告警异常', '服务有问题', '检查订单接口 HTTP 404', '网络告警', '最近的重启次数是多少',
    'capital 请求失败', 'PostgreSQL 有多少张表', '磁盘读写速度如何', '查看容器列表',
    '磁盘 I/O 延迟告警', '容器的 CPU 负载告警', '数据库连接慢告警', '订单请求正常，端口 503 在监听吗',
])
async def test_no_spurious_match_from_generic_words_or_wrong_status(db_session, corpus, question):
    assert await retrieve(db_session, corpus, question, None) == []


async def test_similar_case_never_crosses_targets(db_session, corpus):
    foreign = dict(corpus, target=f'ops:{uuid4()}:None:None')
    assert not await retrieve(db_session, foreign, '容器因为 OOM 被杀了', None)


@pytest.fixture
async def glossary(db_session):
    chat = CopilotSession()
    db_session.add(chat)
    await db_session.flush()
    source = CopilotMessage(session_id=chat.id, role='assistant', content='原始回复')
    db_session.add(source)
    await db_session.flush()
    profile = uuid4()
    meta = dict(database_id=str(profile), target=f'investigate:{uuid4()}:None:None:sales', memory_label='销售')
    route = f'db:{profile}:sales'
    mixed = f'db:{profile}:{meta["target"]}'
    now = utcnow()

    def add(index, kind='term', *, scope=None, table=None, column='amount', age=0):
        topic = f'金额{index}'
        row = CopilotMemory(id=UUID(int=index), session_id=chat.id, source_id=source.id, kind=kind, topic=topic,
            detail='结算金额', scope=scope or (route if kind == 'term' else mixed), target_label='销售',
            slot=f'{kind}:{topic}', updated_at=now - timedelta(seconds=age),
            schema_name='public' if kind == 'term' else None, table=table, column=column if kind == 'term' else None)
        db_session.add(row)
        return row

    return meta, route, add


async def test_stale_top_five_refill_from_the_right_scope_in_stable_order(db_session, glossary):
    meta, route, add = glossary
    for i in range(1, 6):
        add(i, table=f'old_{i}', age=i)
    add(6, table='orders', age=6)
    for i in (11, 9, 8, 7, 10):
        add(i, 'note', age=7)
    add(12, 'correction', scope=route)
    add(13, scope=route + '_other', table='foreign_orders')
    await db_session.commit()

    async def query(body):
        assert body.table != 'foreign_orders'
        return {'columns': [dict(name='amount', restricted=body.table != 'orders')]}

    database = SimpleNamespace(reader=SimpleNamespace(query=query))
    question = '、'.join(f'金额{i}' for i in range(1, 14))
    rows = await retrieve(db_session, meta, question, database)
    assert [row.topic for row in rows] == ['金额6', '金额7', '金额8', '金额9', '金额10']


@pytest.mark.parametrize('timeout', [False, True])
async def test_catalog_budget_does_not_displace_notes_or_already_checked_columns(db_session, glossary, timeout):
    meta, _, add = glossary
    add(1, table='orders')
    for i in range(2, 22):
        add(i, table=f'missing_{i // 2}', age=i)
    add(22, table='orders', column='gross', age=22)
    add(23, 'note', age=23)
    await db_session.commit()
    probes = []

    async def query(body):
        probes.append(body.table)
        if body.table == 'orders':
            return {'columns': [dict(name=name, restricted=False) for name in ('amount', 'gross')]}
        if timeout:
            raise TimeoutError
        raise HTTPException(404)

    question = '、'.join(f'金额{i}' for i in range(1, 24))
    rows = await retrieve(db_session, meta, question, SimpleNamespace(reader=SimpleNamespace(query=query)))
    assert [row.topic for row in rows] == ['金额1', '金额22', '金额23']
    assert len(probes) == len(set(probes)) <= (2 if timeout else 10)


async def test_term_edited_during_catalog_read_is_not_returned_under_the_old_match(
    db_session, session_factory, glossary,
):
    meta, _, add = glossary
    original = add(1, table='orders')
    for i in range(2, 7):
        add(i, 'note', age=i)
    await db_session.commit()

    async def query(body):
        async with session_factory() as writer:
            await writer.execute(update(CopilotMemory).where(CopilotMemory.id == original.id).values(
                topic='退款单据', table='refunds', updated_at=original.updated_at + timedelta(seconds=1)))
            await writer.commit()
        return {'columns': [dict(name='amount', restricted=False)]}

    rows = await retrieve(db_session, meta, '金额1、金额2、金额3、金额4、金额5、金额6',
                          SimpleNamespace(reader=SimpleNamespace(query=query)))
    assert [row.topic for row in rows] == ['金额2', '金额3', '金额4', '金额5', '金额6']
