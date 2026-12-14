from datetime import timedelta

from sqlalchemy import select

from app.db import utcnow
from app.deployments.models import ApplicationHealth, DeploymentRelease
from app.incidents.evidence import capture, snapshot
from app.incidents.ingest import IncidentIngestService
from app.incidents.models import Incident, IncidentState
from app.operations.automation.service import _incident
from app.operations.monitor.models import MonitorPoint, MonitorTarget


async def test_snapshot_keeps_opening_evidence_and_excludes_credentials_and_future_data(db_session, deployed_v1_v2_app):
    app = deployed_v1_v2_app
    app.healthcheck_url = 'docker://orders-worker'
    now = utcnow()
    db_session.add(MonitorTarget(host_id=app.host_id))
    await db_session.flush()
    db_session.add_all([
        MonitorPoint(host_id=app.host_id, sampled_at=now - timedelta(minutes=1), cpu_pct=0, disk_pct=94),
        MonitorPoint(host_id=app.host_id, sampled_at=now + timedelta(minutes=5), cpu_pct=77, disk_pct=24),
        ApplicationHealth(app_id=app.id, version=app.active_version, healthy=True, checked_at=now,
                          detail='running health=none token=private-token https://demo.invalid/private-query'),
    ])
    latest = await db_session.scalar(select(DeploymentRelease).where(DeploymentRelease.app_id == app.id,
                                                                    DeploymentRelease.version == 2))
    latest.note = '变更 password=private-note'
    await db_session.commit()
    case = await IncidentIngestService().create_manual_incident(db_session, '访问异常', app_id=app.id)
    opening = await snapshot(db_session, case.id)
    assert opening['version'] == 2 and opening['container'] == 'orders-worker'
    assert opening['releases'][0]['version'] == 2 and opening['probe']['healthy'] is None
    assert opening['host']['cpu_pct'] == 0 and opening['host']['disk_pct'] == 94
    assert 'private-' not in str(opening) and 'pw2' not in str(opening)
    app.active_version = 3
    app.healthcheck_url = 'http://new.example.test'
    latest.note = '后续补录'
    await db_session.commit()
    assert await snapshot(db_session, case.id) == opening
    _, _, evidence = await _incident(db_session, case.id)
    assert any('现场' in entry.text and 'v2' in entry.text for entry in evidence)
    assert any('94%' in entry.text for entry in evidence)
    assert 'private-' not in str(evidence)


async def test_legacy_case_does_not_inherit_a_new_application_version(db_session, deployed_v1_v2_app):
    case = Incident(title='历史异常', source='manual', app_id=deployed_v1_v2_app.id,
                    created_at=utcnow() - timedelta(days=30), resolved_at=utcnow() - timedelta(days=29))
    db_session.add(case)
    await db_session.commit()
    assert await snapshot(db_session, case.id) is None
    _, _, evidence = await _incident(db_session, case.id)
    assert not any('v2' in entry.text for entry in evidence)


async def test_capture_is_transactional_and_missing_telemetry_remains_unknown(db_session, session_factory):
    case = Incident(title='仅告警事件', source='manual', state=IncidentState.ESCALATED)
    db_session.add(case)
    await db_session.flush()
    await capture(db_session, case)
    payload = await snapshot(db_session, case.id)
    assert payload['version'] is None and payload['host'] is None
    assert payload['container'] is None and payload['probe'] is None
    async with session_factory() as other:
        assert await snapshot(other, case.id) is None
    await db_session.commit()
    async with session_factory() as other:
        assert await snapshot(other, case.id) == payload
