import re
from uuid import UUID

from app.operations.hosts.models import HostLiveMetrics, LiveContainerInfo

CONTAINER_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
PUBLISHED_PORT_RE = re.compile(r'(?:0\.0\.0\.0|\[::\]|127\.0\.0\.1):(\d+)->')


def _validate_container_name(name: str) -> str:
    cleaned = name.strip()
    if not CONTAINER_NAME_RE.match(cleaned):
        raise ValueError(f'Invalid container name: {name}')
    return cleaned


def parse_live_metrics(
    hostname_out: str,
    uptime_out: str,
    free_out: str,
    df_out: str,
    cores_out: str,
) -> HostLiveMetrics:
    host_lines = [l.strip() for l in hostname_out.splitlines() if l.strip()]
    hostname = host_lines[0] if host_lines else ''
    os_kernel = host_lines[1] if len(host_lines) > 1 else ''

    load_1m = load_5m = load_15m = 0.0
    load_match = re.search(r'load average[s]?:\s*([0-9.]+),\s*([0-9.]+),\s*([0-9.]+)', uptime_out)
    if load_match:
        load_1m, load_5m, load_15m = float(load_match.group(1)), float(load_match.group(2)), float(load_match.group(3))

    up_match = re.search(r'up\s+([^,]+(?:,\s*\d+:\d+|,\s*\d+\s+min)?)', uptime_out)
    uptime_text = up_match.group(1).strip() if up_match else uptime_out.strip()

    try:
        cpu_cores = max(1, int(cores_out.strip().splitlines()[0]))
    except Exception:
        cpu_cores = 1

    mem_total = mem_used = mem_avail = 0
    for line in free_out.splitlines():
        if line.lower().startswith('mem:'):
            parts = line.split()
            if len(parts) >= 7:
                mem_total = int(parts[1])
                mem_used = int(parts[2])
                mem_avail = int(parts[6])
            elif len(parts) >= 4:
                mem_total = int(parts[1])
                mem_used = int(parts[2])
                mem_avail = max(0, mem_total - mem_used)
            break
    mem_used_pct = round((mem_used / mem_total) * 100, 1) if mem_total > 0 else 0.0

    disk_size = disk_used = disk_avail = '-'
    disk_pct = 0.0
    df_lines = [l.strip() for l in df_out.splitlines() if l.strip()]
    if len(df_lines) >= 2:
        cols = df_lines[-1].split()
        if len(cols) >= 5:
            disk_size, disk_used, disk_avail = cols[1], cols[2], cols[3]
            pct_str = cols[4].rstrip('%')
            try:
                disk_pct = float(pct_str)
            except ValueError:
                disk_pct = 0.0

    return HostLiveMetrics(
        hostname=hostname,
        os_kernel=os_kernel,
        uptime_text=uptime_text,
        load_1m=load_1m,
        load_5m=load_5m,
        load_15m=load_15m,
        cpu_cores=cpu_cores,
        mem_total_mb=mem_total,
        mem_used_mb=mem_used,
        mem_available_mb=mem_avail,
        mem_used_pct=mem_used_pct,
        disk_size=disk_size,
        disk_used=disk_used,
        disk_avail=disk_avail,
        disk_used_pct=disk_pct,
    )


def parse_containers(
    ps_out: str,
    stats_out: str,
    managed_by_name: dict[str, UUID] | None = None,
) -> list[LiveContainerInfo]:
    managed_map = managed_by_name or {}
    stats_map: dict[str, dict[str, str]] = {}
    for line in stats_out.splitlines():
        if '||' not in line:
            continue
        parts = line.split('||')
        if len(parts) >= 6:
            stats_map[parts[0].strip()] = {
                'cpu_pct': parts[1].strip(),
                'mem_usage': parts[2].strip(),
                'mem_pct': parts[3].strip(),
                'net_io': parts[4].strip(),
                'pids': parts[5].strip(),
            }

    containers: list[LiveContainerInfo] = []
    for line in ps_out.splitlines():
        if '||' not in line:
            continue
        parts = line.split('||')
        if len(parts) < 6:
            continue
        cid = parts[0].strip()
        name = parts[1].strip()
        image = parts[2].strip()
        state = parts[3].strip().lower()
        status = parts[4].strip()
        ports = parts[5].strip()
        compose_project = parts[6].strip() if len(parts) > 6 else ''
        compose_workdir = parts[7].strip() if len(parts) > 7 else ''

        health = 'none'
        lower_status = status.lower()
        if '(healthy)' in lower_status:
            health = 'healthy'
        elif '(unhealthy)' in lower_status:
            health = 'unhealthy'
        elif '(health: starting)' in lower_status:
            health = 'starting'

        published_ports = sorted({int(m) for m in PUBLISHED_PORT_RE.findall(ports)})
        st = stats_map.get(name, {})
        containers.append(
            LiveContainerInfo(
                id=cid,
                name=name,
                image=image,
                state=state,
                status=status,
                health=health,
                ports=ports,
                published_ports=published_ports,
                cpu_pct=st.get('cpu_pct', '-'),
                mem_usage=st.get('mem_usage', '-'),
                mem_pct=st.get('mem_pct', '-'),
                net_io=st.get('net_io', '-'),
                pids=st.get('pids', '-'),
                compose_project=compose_project,
                compose_workdir=compose_workdir,
                managed_app_id=managed_map.get(name),
            )
        )
    return containers
