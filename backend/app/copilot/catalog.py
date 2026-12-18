"""Read-only specialist capabilities. Each concurrent expert owns its SQL session."""
from contextlib import asynccontextmanager
import json
from typing import Literal

from langchain_core.tools import StructuredTool

from app.agents.tools import resolve_incident_datasource
from app.assets.models import AssetHost
from app.copilot.database import DatabaseTurn

Role = Literal['host', 'docker', 'logs', 'database', 'prometheus', 'k8s']
LABELS = {'host': '主机', 'docker': '容器', 'logs': '日志', 'database': '数据库', 'prometheus': '监控', 'k8s': '集群'}
_GROUPS = {
    'host': {'host_overview_stats', 'host_disk_inode', 'host_top_processes', 'host_network_ports', 'host_http_probe'},
    'docker': {'docker_ps_inspect', 'docker_stats_snapshot', 'docker_inspect_container', 'docker_top_processes',
               'docker_list_app_files', 'docker_storage_usage'},
    'logs': {'host_dmesg_journal_logs', 'docker_logs_stats', 'docker_tail_app_log', 'docker_ps_inspect'},
}


def host_catalog(toolset, session, host: AssetHost, turn=None):
    args = (session, host.id) if turn is None else (session, host.id, turn)
    common = toolset.build_tools(*args)
    diagnostics = toolset.build_container_tools(*args) if host.host_key_fingerprint else []
    return [*common, *diagnostics], {tool.name for tool in diagnostics}


def database_catalog(database: DatabaseTurn, goal: str):
    async def status():
        snapshot = await database.reader.inspect(full=True, metrics_only=True)
        # Never pass client lists, keys, row values or statement samples to a specialist.
        return json.dumps({'engine': database.profile.engine, 'latency_ms': snapshot.latency_ms,
                           'metrics': snapshot.metrics, 'warnings': len(snapshot.warnings)})

    tools = [StructuredTool.from_function(name='database_status', coroutine=status,
                                           description='查看数据库连接延迟和数值指标，不读取业务行或键值。')]
    if database.profile.engine != 'redis':
        tools.extend(t for t in database.tools(goal) if t.name in {
            'database_list_tables', 'database_describe_table', 'database_count_rows',
        })
    return tools


class Catalog:
    def __init__(self, service, chat, database, goal):
        self.factory = service.session_factory
        self.hosts = service.host_toolset
        self.mcp = service.mcp_registry
        self.chat = chat
        self.database = database
        self.goal = goal
        self.knowledge: list[dict] = []
        self.datasource_id = None

    async def available(self, session) -> dict[str, str]:
        roles = {}
        if self.chat.host_id:
            roles.update({role: LABELS[role] for role in _GROUPS})
        if self.database:
            roles['database'] = self.database.profile.engine
        if self.mcp and self.chat.cluster_id:
            roles['k8s'] = LABELS['k8s']
        if self.mcp and (self.chat.host_id or self.chat.app_id or self.chat.cluster_id):
            ds = await resolve_incident_datasource(session, app_id=self.chat.app_id, host_id=self.chat.host_id,
                                                   cluster_id=self.chat.cluster_id)
            if ds:
                self.datasource_id = ds.id
                roles['prometheus'] = LABELS['prometheus']
        return roles

    @asynccontextmanager
    async def tools(self, role: Role):
        if role == 'database':
            # Keep the selected route, but never reuse a prior attempt's query cache.
            yield database_catalog(DatabaseTurn(self.database.reader), self.goal)
            return
        async with self.factory() as session:
            if role in _GROUPS:
                host = await session.get(AssetHost, self.chat.host_id)
                tools, _ = host_catalog(self.hosts, session, host)
                yield [t for t in tools if t.name in _GROUPS[role]]
            elif role == 'k8s':
                async with self.mcp.k8s_readonly_tools(session, self.chat.cluster_id) as tools:
                    yield tools
            elif role == 'prometheus':
                yield await self.mcp.get_prometheus_readonly_tools(session, self.datasource_id)
            else:
                raise ValueError('未授权的专家')
