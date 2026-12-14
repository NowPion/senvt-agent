from datetime import UTC, datetime, timedelta

from app.runtime import health


def test_worker_heartbeat_expires_only_after_configured_stale_window(monkeypatch):
    now = datetime.now(UTC)
    monkeypatch.setattr(health, '_heartbeats', {})
    health.beat('inspection')
    seen = health.worker_beats()['inspection']
    assert seen.tzinfo == UTC
    assert health.worker_status(now=seen + timedelta(minutes=15))['inspection']['status'] == 'healthy'
    assert health.worker_status(now=seen + timedelta(minutes=18))['inspection']['status'] == 'stale'
    result = health.worker_status(beats={'application_probe': now, 'delivery': now}, now=now + timedelta(seconds=65))
    assert result['application_probe']['status'] == 'healthy'
    assert result['delivery']['status'] == 'stale'


def test_missing_external_heartbeat_does_not_fall_back_to_local_progress(monkeypatch):
    monkeypatch.setattr(health, '_heartbeats', {})
    health.beat('backup')
    assert health.worker_status(beats={})['backup']['status'] == 'unknown'
    health.reset_beats()
    assert health.worker_status()['backup']['status'] == 'unknown'
