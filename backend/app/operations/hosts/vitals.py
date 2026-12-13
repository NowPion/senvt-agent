from dataclasses import dataclass, field
from math import isfinite
import re


@dataclass
class Vitals:
    values: dict[str, int | float] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    unhealthy: list[str] = field(default_factory=list)


def parse_vitals(results: list[tuple[int, str]]) -> Vitals:
    """Keep missing telemetry distinct from measured zero, including a Docker permission failure."""
    readings = Vitals()
    load, cores, memory, disk, *docker = [output.strip() if code == 0 else '' for code, output in results]
    try:
        count = int(cores)
        average = float(load.split(maxsplit=1)[0])
        if count <= 0 or average < 0 or not isfinite(average):
            raise ValueError
        readings.values['load_per_core'] = round(average / count, 3)
    except (IndexError, ValueError):
        readings.missing.append('负载')

    amounts = {key: int(value) for key, value in re.findall(r'^(MemTotal|MemAvailable):\s+(\d+)\s+kB$', memory, re.M)}
    total, available = amounts.get('MemTotal', 0), amounts.get('MemAvailable', -1)
    if total > 0 and 0 <= available <= total:
        readings.values['memory_pct'] = round((total - available) * 100 / total, 1)
    else:
        readings.missing.append('内存')

    capacity = re.search(r'\s(\d+)%\s+/$', disk)
    if capacity:
        readings.values['disk_pct'] = int(capacity[1])
    else:
        readings.missing.append('根盘')

    if docker:
        rows = docker[0].splitlines()
        parsed = 0
        for row in rows:
            if row.count('|') != 2:
                continue
            name, state, status = row.split('|')
            parsed += 1
            if state in {'restarting', 'dead'} or '(unhealthy)' in status:
                readings.unhealthy.append(name)
        if results[-1][0] != 0 or parsed != len(rows):
            readings.missing.append('完整容器列表')
            if readings.unhealthy:
                readings.values['unhealthy_containers'] = len(readings.unhealthy)
        else:
            readings.values.update(containers=parsed, unhealthy_containers=len(readings.unhealthy))
    return readings
