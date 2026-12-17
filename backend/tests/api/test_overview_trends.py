from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.assets.models import AssetHost, EnvironmentType
from app.db import utcnow
from app.incidents.models import Incident, IncidentState
from app.main import create_app
from app.operations.inspections.models import InspectionItem, InspectionRun
from app.operations.monitor.models import MonitorAlertState, MonitorPoint, MonitorTarget

BASE = '/api/v1/overview/trends'
DEFAULT_THRESHOLDS = {'disk_pct': 90, 'memory_pct': 90, 'load_per_core': 2}


@pytest.fixture
async def plane(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test')


@pytest.fixture
async def client(plane):
    async with AsyncClient(transport=ASGITransport(app=plane), base_url='http://127.0.0.1') as http:
        yield http


async def test_trends_are_local_same_origin_read_only(plane, client):
    async with AsyncClient(transport=ASGITransport(app=plane, client=('192.0.2.7', 43001)),
                           base_url='http://localhost:5173') as remote:
        assert (await remote.get(BASE)).status_code == 403
    for headers in ({'host': 'other.test'}, {'origin': 'http://localhost:5173'}, {'sec-fetch-site': 'cross-site'}):
        assert (await client.get(BASE, headers=headers)).status_code == 403
    assert (await client.post(BASE)).status_code == 405
    allowed = await client.get(BASE, headers={'origin': 'http://127.0.0.1'})
    assert allowed.status_code == 200 and allowed.json()['alerts'] == []
    assert allowed.headers['cache-control'] == 'no-store'
    assert len(allowed.json()['rules']) == 2


async def add_run(db_session, checked_at, host_id, *, value=None, metric='disk_pct', status='ok',
                  name='node', env='prod', thresholds=None, summary='资源指标均低于阈值', metrics=None,
                  run_status='completed', kind='host'):
    run = InspectionRun(status=run_status, thresholds=DEFAULT_THRESHOLDS if thresholds is None else thresholds,
                        created_at=checked_at - timedelta(seconds=1), touched_at=checked_at, finished_at=checked_at)
    db_session.add(run)
    await db_session.flush()
    if metrics is None:
        metrics = {metric: value} if value is not None else {}
    db_session.add(InspectionItem(
        run_id=run.id, position=0, kind=kind, target_id=host_id, name=name, env=env,
        status=status, summary=summary, checked_at=checked_at, duration_ms=10, metrics=metrics,
    ))
    return run


async def test_trends_explain_rising_metric_and_link_the_latest_report(client, db_session, sample_prod_host):
    now = utcnow()
    runs = [
        await add_run(db_session, now - timedelta(minutes=25), sample_prod_host.id, value=72),
        await add_run(db_session, now - timedelta(minutes=15), sample_prod_host.id, value=80),
        await add_run(db_session, now - timedelta(minutes=2), sample_prod_host.id, value=86),
    ]
    await db_session.commit()

    response = await client.get(BASE)

    assert response.status_code == 200
    alerts = response.json()['alerts']
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert['metric'] == 'disk_pct'
    assert alert['target_id'] == str(sample_prod_host.id)
    assert alert['threshold'] == 90
    assert [point['value'] for point in alert['points']] == [72, 80, 86]
    assert alert['latest_report_id'] == str(runs[-1].id)
    assert '86%' in alert['summary'] and '90%' in alert['summary']
    assert alert['recommendation']


@pytest.mark.parametrize('case', ['too_few', 'too_short', 'changed_threshold', 'changed_target', 'latest_unknown',
                                  'latest_over_threshold', 'latest_recovered', 'stale'])
async def test_trends_skip_ambiguous_or_already_handled_history(client, db_session, sample_prod_host, case):
    now = utcnow()
    count = 2 if case == 'too_few' else 3
    values = [72, 80, 86] if case != 'latest_recovered' else [72, 86, 70]
    offsets = [25, 15, 2] if case != 'too_short' else [5, 3, 2]
    for index in range(count):
        checked_at = now - timedelta(minutes=offsets[index])
        kwargs = {}
        if case == 'changed_threshold' and index == 2:
            kwargs['thresholds'] = {**DEFAULT_THRESHOLDS, 'disk_pct': 95}
        if case == 'changed_target' and index == 2:
            kwargs['name'] = 'renamed-node'
        if case == 'latest_unknown' and index == 2:
            kwargs.update(status='unknown', summary='采集超时，请检查连通性', value=None)
        if case == 'latest_over_threshold' and index == 2:
            kwargs['value'] = 95
        if case == 'latest_recovered':
            kwargs['status'] = 'warning' if index == 1 else 'ok'
        if case == 'stale':
            checked_at = now - timedelta(hours=25 - index)
        await add_run(db_session, checked_at, sample_prod_host.id, value=kwargs.pop('value', values[index]), **kwargs)
    await db_session.commit()

    response = await client.get(BASE)

    assert response.status_code == 200
    assert response.json()['alerts'] == []


async def test_trends_require_three_consecutive_collection_failures_and_deduplicate_by_metric(
    client, db_session, sample_prod_host,
):
    now = utcnow()
    for minutes in (30, 20, 2):
        await add_run(db_session, now - timedelta(minutes=minutes), sample_prod_host.id,
                      metric='availability', status='unknown', summary='采集超时，请检查主机连通性')
    await db_session.commit()

    response = await client.get(BASE)

    assert response.status_code == 200
    alerts = response.json()['alerts']
    assert len(alerts) == 1
    assert alerts[0]['kind'] == 'collection_failure'
    assert alerts[0]['metric'] == 'availability'
    assert len(alerts[0]['points']) == 3
    assert alerts[0]['threshold'] == 3 and alerts[0]['unit'] == '次'
    assert all(point['value'] is None for point in alerts[0]['points'])
    await add_run(db_session, now - timedelta(minutes=1), sample_prod_host.id, value=56)
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []


async def test_history_does_not_skip_breaks_or_use_an_outdated_inventory(client, db_session, sample_prod_host):
    now = utcnow()
    host = await db_session.get(AssetHost, sample_prod_host.id)
    for minutes, value in ((45, 70), (35, 75), (25, 80), (15, 84)):
        await add_run(db_session, now - timedelta(minutes=minutes), host.id, value=value,
                      env='dev' if minutes == 25 else 'prod')
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []
    for minutes, value in ((10, 87), (5, 89)):
        await add_run(db_session, now - timedelta(minutes=minutes), host.id, value=value)
    await db_session.commit()
    alert, = (await client.get(BASE)).json()['alerts']
    assert [point['value'] for point in alert['points']] == [84, 87, 89]
    host.env = EnvironmentType.STAGING
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []
    host.env = EnvironmentType.PROD
    host.name = 'other node'
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []
    await db_session.delete(host)
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []


@pytest.mark.parametrize('change', [
    {'value': 70}, {'value': 90}, {'value': True}, {'value': -1}, {'value': 89, 'status': 'skipped'},
    {'value': 89, 'status': 'unknown'}, {'value': 89, 'run_status': 'interrupted'},
    {'value': 89, 'run_status': 'running'}, {'value': 89, 'thresholds': {}}, {'value': 89, 'env': None},
])
async def test_newest_invalid_or_recovered_inspection_blocks_older_trend(client, db_session, sample_prod_host, change):
    now = utcnow()
    for minutes, value in ((35, 70), (25, 78), (15, 84)):
        await add_run(db_session, now - timedelta(minutes=minutes), sample_prod_host.id, value=value)
    await add_run(db_session, now - timedelta(minutes=3), sample_prod_host.id, **change)
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []


@pytest.mark.parametrize('summary,metrics', [
    ('SSH 主机未验证', {}), ('尚需确认访问权限', {}), ('未采集到内存', {}),
    ('采集超时，请检查连通性后重试', {'disk_pct': 45}),
])
async def test_unknown_is_not_itself_a_collection_failure(client, db_session, sample_prod_host, summary, metrics):
    now = utcnow()
    for minutes in (35, 25, 15, 5):
        await add_run(db_session, now - timedelta(minutes=minutes), sample_prod_host.id, status='unknown',
                      summary=summary if minutes == 5 else '无法采集，请检查目标连通性与访问权限',
                      metrics=metrics if minutes == 5 else {})
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []


async def test_only_latest_three_and_relevant_threshold_are_used_without_raw_output(
    client, plane, db_session, sample_prod_host, monkeypatch,
):
    def forbidden(*args, **kwargs):
        pytest.fail('历史预警不能连接主机或发起采集')

    monkeypatch.setattr(plane.state.container.host_ops_service, 'collect_vitals', forbidden)
    monkeypatch.setattr(plane.state.container.asset_service, 'get_decrypted_host_credentials', forbidden)
    now = utcnow()
    for index, value in enumerate((66, 75, 78, 80)):
        latest = await add_run(db_session, now - timedelta(minutes=16 - 5 * index), sample_prod_host.id,
                               metrics={'memory_pct': value, 'disk_pct': value, 'unrelated': 930114},
                               thresholds={**DEFAULT_THRESHOLDS, 'disk_pct': 85 + index},
                               summary='测试原始摘要不应转发')
    await add_run(db_session, now, sample_prod_host.id, value=10, kind='app')
    await db_session.commit()
    response = await client.get(BASE)
    assert '测试原始摘要' not in response.text and 'unrelated' not in response.text
    assert sample_prod_host.ip not in response.text
    alert, = response.json()['alerts']
    assert alert['metric'] == 'memory_pct' and alert['latest_report_id'] == str(latest.id)
    assert [p['value'] for p in alert['points']] == [75, 78, 80]
    assert '进程' in alert['recommendation'] and '百分点' in alert['summary']


@pytest.mark.parametrize('values,minutes', [
    ((83, 85, 87), (22, 12, 2)),   # Rising but below the minimum increase.
    ((65, 72, 79), (22, 12, 2)),   # Still too far from the threshold.
    ((75, 75, 86), (22, 12, 2)),   # A flat observation interrupts the rise.
    ((75, 80, 86), (22, 2, 2)),    # Duplicate collection times.
    ((75, 80, 86), (22, 12, -2)),  # Future observation.
])
async def test_trends_ignore_noise_and_invalid_times(client, db_session, sample_prod_host, values, minutes):
    now = utcnow()
    for value, age in zip(values, minutes):
        await add_run(db_session, now - timedelta(minutes=age), sample_prod_host.id, value=value)
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []


async def test_trends_cap_each_environment_after_deduplication(client, db_session, sample_prod_host):
    first = await db_session.get(AssetHost, sample_prod_host.id)
    nodes = [AssetHost(name=f'node-{i}', env=EnvironmentType.DEV if i == 6 else EnvironmentType.PROD,
                       ip=f'192.0.2.{i + 1}', port=22, username='ops', auth_type='password', use_sudo=False,
                       secret_id=first.secret_id) for i in range(7)]
    db_session.add_all(nodes)
    await db_session.flush()
    now = utcnow()
    for minutes, value in ((35, 67), (25, 70), (15, 77), (5, 85)):
        checked = now - timedelta(minutes=minutes)
        run = InspectionRun(status='completed', thresholds=DEFAULT_THRESHOLDS, created_at=checked,
                            touched_at=checked, finished_at=checked)
        db_session.add(run)
        await db_session.flush()
        for position, node in enumerate(nodes):
            db_session.add(InspectionItem(run_id=run.id, position=position, kind='host', target_id=node.id,
                                          name=node.name, env=node.env.value, status='ok', checked_at=checked,
                                          metrics={'memory_pct': value, 'disk_pct': value}))
    await db_session.commit()
    alerts = (await client.get(BASE)).json()['alerts']
    assert len({(alert['target_id'], alert['metric']) for alert in alerts}) == len(alerts) == 12
    assert sum(alert['env'] == 'prod' for alert in alerts) == 10
    assert all(alert['latest_report_id'] == str(run.id) for alert in alerts)


async def test_existing_signals_and_more_recent_monitor_evidence_suppress_only_their_metric(
    client, db_session, sample_prod_host,
):
    now = utcnow()
    host_id = sample_prod_host.id
    for minutes, percent in ((30, 70), (20, 77), (10, 84)):
        await add_run(db_session, now - timedelta(minutes=minutes), host_id,
                      metrics={'disk_pct': percent, 'memory_pct': percent + 1})
    db_session.add(MonitorTarget(host_id=host_id, next_due=now))
    await db_session.flush()
    issue = Incident(host_id=host_id, title='根盘', source='monitor', dedup_key=f'{host_id}:disk_pct',
                     state=IncidentState.ESCALATED)
    state = MonitorAlertState(host_id=host_id, metric='memory_pct', active=False)
    db_session.add_all([issue, state])
    await db_session.commit()
    alert, = (await client.get(BASE)).json()['alerts']
    assert alert['metric'] == 'memory_pct'
    issue.state = IncidentState.RESOLVED
    state.active = True
    await db_session.commit()
    alert, = (await client.get(BASE)).json()['alerts']
    assert alert['metric'] == 'disk_pct'
    state.active = False
    db_session.add(MonitorPoint(host_id=host_id, sampled_at=now, disk_pct=91, memory_pct=40))
    await db_session.commit()
    assert (await client.get(BASE)).json()['alerts'] == []
