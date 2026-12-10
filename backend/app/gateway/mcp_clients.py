from contextlib import asynccontextmanager
import os
import tempfile
from uuid import UUID

from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.assets.kubernetes import inline_kubeconfig
from app.assets.service import AssetService
from app.config import Settings
from app.gateway.policy import sanitize_and_wrap_tool_output


def _wrap_readonly_tool(tool: BaseTool) -> BaseTool:
    async def _run(**kwargs):
        result = await tool.ainvoke(kwargs)
        return sanitize_and_wrap_tool_output(str(result))

    return StructuredTool.from_function(
        coroutine=_run,
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,
    )


class OpenSourceMCPRegistry:
    """Connects open-source MCP servers (containers/kubernetes-mcp-server and pab1it0/prometheus-mcp-server)
    exclusively in L0 read-only diagnostic mode with output sanitization."""

    def __init__(self, asset_service: AssetService, settings: Settings | None = None):
        self.assets = asset_service
        self.settings = settings

    @asynccontextmanager
    async def k8s_readonly_tools(self, session: AsyncSession, cluster_id: UUID):
        raw_kubeconfig = await self.assets.get_decrypted_k8s_kubeconfig(session, cluster_id, for_write=False)
        sanitized_cfg = yaml.safe_dump(inline_kubeconfig(raw_kubeconfig))
        fd, temp_path = tempfile.mkstemp(prefix='senvt-ro-kc-', suffix='.yaml')
        try:
            os.chmod(temp_path, 0o600)
            with os.fdopen(fd, 'w') as fh:
                fh.write(sanitized_cfg)
            k8s_cmd = self.settings.kubernetes_mcp_cmd if self.settings else 'npx'
            client = MultiServerMCPClient({
                'kubernetes': {
                    'transport': 'stdio',
                    'command': k8s_cmd,
                    'args': ['-y', 'kubernetes-mcp-server@latest', '--read-only', '--kubeconfig', temp_path],
                }
            })
            tools = await client.get_tools()
            yield [_wrap_readonly_tool(t) for t in tools]
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    async def get_k8s_readonly_tools(self, session: AsyncSession, cluster_id: UUID) -> list[BaseTool]:
        async with self.k8s_readonly_tools(session, cluster_id) as tools:
            return tools

    async def get_prometheus_readonly_tools(self, session: AsyncSession, datasource_id: UUID) -> list[BaseTool]:
        ds = await self.assets.get_decrypted_datasource_auth(session, datasource_id)
        env = {'PROMETHEUS_URL': ds.url}
        if ds.username and ds.password:
            env['PROMETHEUS_USERNAME'] = ds.username
            env['PROMETHEUS_PASSWORD'] = ds.password
        if ds.bearer_token:
            env['PROMETHEUS_TOKEN'] = ds.bearer_token
        prom_cmd = self.settings.prometheus_mcp_cmd if self.settings else 'uvx'
        client = MultiServerMCPClient({
            'prometheus': {
                'transport': 'stdio',
                'command': prom_cmd,
                'args': ['prometheus-mcp-server'],
                'env': env,
            }
        })
        tools = await client.get_tools()
        return [_wrap_readonly_tool(t) for t in tools]
