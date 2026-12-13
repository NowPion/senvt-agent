import asyncio
import re
from math import isfinite
from time import monotonic

import asyncssh

from app.assets.models import AssetHost
from app.assets.schemas import HostConnectionSecret
from app.integrations.ssh import ssh_connection
from app.operations.hosts.vitals import parse_vitals

CPU = 'head -n 1 /proc/stat'
NETWORK = 'cat /proc/uptime /proc/net/dev'
VITALS = ('cat /proc/loadavg', 'getconf _NPROCESSORS_ONLN', 'cat /proc/meminfo', 'df -Pk /')
MAX_OUTPUT = 64 * 1024
OVERSIZED_NUMBER = re.compile(r'\d{21}')


def _cpu(line: str) -> list[int]:
    # guest and guest_nice already count towards user and nice.
    parts = line.split()
    if len(parts) < 5 or parts[0] != 'cpu':
        return []
    return [int(v) for v in parts[1:9]] if all(v.isdecimal() and len(v) <= 20 for v in parts[1:9]) else []


def _network(text: str) -> tuple[float, dict[str, tuple[int, int]]] | None:
    lines = text.splitlines()
    if not lines:
        return None
    try:
        uptime = float(lines[0].split()[0])
    except (ValueError, IndexError):
        return None
    if not isfinite(uptime) or uptime < 0:
        return None
    counters = {}
    for line in lines[1:]:
        if ':' not in line:
            continue
        name, data = line.rsplit(':', 1)
        name = name.strip()
        if name == 'lo':
            continue
        fields = data.split()
        if (not name or name in counters or len(fields) != 16
                or not all(v.isdecimal() and len(v) <= 20 for v in (fields[0], fields[8]))):
            return None
        counters[name] = int(fields[0]), int(fields[8])
    return uptime, counters


def rates(cpu_start: str, cpu_end: str, net_start: str, net_end: str) -> dict[str, float]:
    before, after = _network(net_start), _network(net_end)
    values: dict[str, float] = {}
    if before and after:
        interval = after[0] - before[0]
        if interval < 0.01:
            return {}  # uptime went backwards or didn't advance
        a, b = before[1], after[1]
        if a and a.keys() == b.keys() and all(b[key][i] >= a[key][i] for key in a for i in (0, 1)):
            for i, metric in enumerate(('rx_bps', 'tx_bps')):
                values[metric] = round(sum(b[key][i] - a[key][i] for key in a) / interval, 2)

    start, end = _cpu(cpu_start), _cpu(cpu_end)
    if start and len(start) == len(end):
        changes = [y - x for x, y in zip(start, end)]
        total = sum(changes)
        if total and min(changes) >= 0:
            idle = sum(changes[3:5])  # idle + iowait
            values['cpu_pct'] = round((total - idle) * 100 / total, 1)
    return values


def gauges(readings: list[tuple[int, str]]) -> dict[str, int | float]:
    # Isolate malformed fields before sending any remote counters to int() / float().
    checked = [(code, '' if OVERSIZED_NUMBER.search(text) else text) for code, text in readings]
    return parse_vitals(checked).values


async def read_command(conn: asyncssh.SSHClientConnection, command: str) -> tuple[int, str]:
    proc = await conn.create_process(command, encoding=None, stderr=asyncssh.DEVNULL)
    try:
        output = bytearray()
        while chunk := await proc.stdout.read(8192):
            if len(output) + len(chunk) > MAX_OUTPUT:
                return 1, ''
            output.extend(chunk)
        await proc.wait_closed()
        return (0, output.decode('ascii', 'replace')) if proc.exit_status == 0 else (1, '')
    finally:
        proc.close()


async def collect(host: AssetHost, credentials: HostConnectionSecret) -> dict[str, float | int]:
    # Serial channels work with MaxSessions=1. Use the intervening time to collect the gauges.
    async with ssh_connection(host, credentials) as conn:
        _, cpu_start = await read_command(conn, CPU)
        _, net_start = await read_command(conn, NETWORK)
        started = monotonic()
        readings = [await read_command(conn, command) for command in VITALS]
        await asyncio.sleep(max(0, 1 - (monotonic() - started)))
        _, cpu_end = await read_command(conn, CPU)
        _, net_end = await read_command(conn, NETWORK)
    values = gauges(readings)
    values.update(rates(cpu_start, cpu_end, net_start, net_end))
    return values
