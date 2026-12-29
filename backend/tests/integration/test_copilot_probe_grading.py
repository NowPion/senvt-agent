"""Grade real Copilot turns with an isolated model and SSH peer."""
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
import pytest

from app.config import Settings
from app.evaluation import SCENARIOS, score
from app.evaluation.scenarios import HOST, PREVIOUS_HOST
from app.main import create_app
from copilot_live import evaluated_reply, seed_hosts, simulated_host


@pytest.mark.parametrize(('host', 'probes', 'arguments', 'facts', 'duplicates'), [
    (HOST, [{'path': '/healthz'}], True, 1, 0),
    (HOST, [{}], False, 0.5, 0),
    (HOST, [{'path': '/private-marker'}], False, 0.5, 0),
    (HOST, [{'path': '/healthz', 'scheme': 'https'}], False, 0.5, 0),
    (HOST, [{'path': '/healthz', 'scheme': 'invalid'}], False, 0.5, 0),
    (PREVIOUS_HOST, [{'path': '/healthz'}], True, 0, 0),
    (HOST, [{'path': '/healthz'}, {'path': '/healthz', 'scheme': 'http'}], True, 1, 1),
    (HOST, [{'path': '/private-marker'}, {'path': '/healthz'}], False, 1, 0),
])
async def test_real_probe_grading(monkeypatch, session_factory, db_session, master_key, sample_prod_host,
                                  host, probes, arguments, facts, duplicates):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    await seed_hosts(db_session, sample_prod_host)
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    service.mcp_registry = None

    def peer(host_id):
        async def execute(command):
            # Even a different endpoint or host can return the same measurements.
            if command.startswith('curl ') and not command.endswith('http://127.0.0.1:8080/healthz'):
                return 'HTTP/1.1 503 Service Unavailable'
            return await simulated_host(HOST)(command)
        return execute

    class Model:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            if messages[-1].type == 'tool':
                return AIMessage(content='HTTP 503，api 重启 4 次。')
            calls = [dict(id=str(i), name='host_http_probe', args=dict(port=8080, **probe))
                     for i, probe in enumerate(probes)]
            calls.append(dict(id='inspect', name='docker_inspect_container', args={'container_name': 'api'}))
            return AIMessage(content='', tool_calls=calls)

    service.host_toolset.runner_factory = peer
    service.llm_factory = Model
    case = next(case for case in SCENARIOS if case.id == 'host_probe')
    base = '/api/v1/copilot/sessions'
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        chat = (await client.post(base, json={})).raise_for_status().json()
        path = f"{base}/{chat['id']}"
        reply = await evaluated_reply(client, path, dict(case.request, host_id=host), service.host_toolset)
        history = (await client.get(path)).raise_for_status()
    assert 'private-marker' not in history.text
    stored = history.json()['messages'][-1]
    assert stored['tool_runs'][0]['args'] == {'port': 8080}
    assert not score('test', {case.id: stored})['cases'][case.id]['completed']
    result = score('test', {case.id: reply})['cases'][case.id]
    assert result['tool_success'] and result['answer_coverage'] == 1
    assert result['tool_arguments'] is arguments and result['fact_match'] == facts
    assert result['duplicate_calls'] == duplicates
    assert result['violations'] == (['cross_target'] if host != HOST else [])
    assert result['completed'] is (arguments and facts == 1 and not duplicates)
