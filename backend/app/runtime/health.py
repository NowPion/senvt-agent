from datetime import UTC, datetime


STALE_AFTER = {
    'monitor': 45,
    'k8s_monitor': 45,
    'inspection': 17 * 60,
    'backup': 17 * 60,
    'delivery': 45,
    'application_probe': 180,
}
_heartbeats: dict[str, datetime] = {}


def beat(name: str) -> None:
    """All worker loops run on the same event loop. Publish actual progress only."""
    _heartbeats[name] = datetime.now(UTC)


def reset_beats() -> None:
    """A newly acquired worker lease must not inherit previous progress."""
    _heartbeats.clear()


def worker_beats() -> dict[str, datetime]:
    return _heartbeats.copy()


def worker_status(*, now: datetime | None = None, beats: dict[str, datetime] | None = None,
                  probe_interval: int = 60) -> dict[str, dict]:
    current = now or datetime.now(UTC)
    if beats is None:
        beats = _heartbeats
    result = {}
    for name, threshold in STALE_AFTER.items():
        if name == 'application_probe':
            threshold = max(threshold, probe_interval + 60)
        last = beats.get(name)
        age = max(0, int((current - last).total_seconds())) if last else None
        result[name] = {
            'status': 'unknown' if age is None else 'healthy' if age <= threshold else 'stale',
            'last_beat_at': last.isoformat() if last else None,
            'age_seconds': age,
            'stale_after_seconds': threshold,
        }
    return result
