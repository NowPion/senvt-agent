"""Exercise the local HTTP stream without a provider, SSH connection or live cluster."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.tools import StructuredTool

from app.main import create_app


ACCEPT = {'Accept': 'application/x-ndjson'}


class Model:
    def __init__(self):
        self.turns = []

    def bind_tools(self, tools):
        return self

    async def astream(self, messages):
        for chunk in self.turns.pop(0):
            if isinstance(chunk, asyncio.Event):
                await chunk.wait()
            elif isinstance(chunk, Exception):
                raise chunk
            else:
                yield AIMessageChunk(content=chunk) if isinstance(chunk, str) else chunk


@pytest.fixture
async def chat(session_factory, master_key, sample_prod_host):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    services = app.state.container
    model = Model()
    services.copilot_service.llm_factory = lambda: model
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        row = (await client.post('/api/v1/copilot/sessions', json={'host_id': str(sample_prod_host.id)})).json()
        yield SimpleNamespace(app=app, client=client, model=model, services=services,
                              path=f'/api/v1/copilot/sessions/{row["id"]}')


def tool_chunk(name, args, index=0, call_id='private-id'):
    return AIMessageChunk(content='', tool_call_chunks=[dict(name=name, args=args, id=call_id, index=index)])


async def post(chat, **kwargs):
    response = await chat.client.post(chat.path + '/messages', headers=ACCEPT, json={'content': '检查磁盘', **kwargs})
    assert response.status_code == 200 and response.headers['content-type'].startswith('application/x-ndjson')
    assert 'no-store' in response.headers['cache-control']
    return [json.loads(line) for line in response.text.splitlines() if line]


async def stream(chat, send, *, disconnect=None, **kwargs):
    # ASGITransport buffers bodies. Observe the real ASGI send boundary instead.
    data = json.dumps({'content': '检查磁盘', **kwargs}).encode()
    path = chat.path + '/messages'
    scope = dict(type='http', asgi={'version': '3.0', 'spec_version': '2.3'}, method='POST',
                 http_version='1.1', path=path, raw_path=path.encode(), query_string=b'', scheme='http',
                 server=('127.0.0.1', 80), client=('127.0.0.1', 12345), root_path='',
                 headers=[(b'host', b'127.0.0.1'), (b'content-type', b'application/json'),
                          (b'accept', b'application/x-ndjson')])
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {'type': 'http.request', 'body': data, 'more_body': False}
        await (disconnect or asyncio.Event()).wait()
        return {'type': 'http.disconnect'}

    async def collect(event):
        if event['type'] == 'http.response.start':
            assert event['status'] == 200
        elif event.get('body', b'').strip():
            send(json.loads(event['body']))

    async with asyncio.timeout(5):
        await chat.app(scope, receive, collect)


async def test_real_chunks_and_split_tool_arguments_arrive_before_the_next_operation(chat):
    running, complete, initial, finish = (asyncio.Event() for _ in range(4))
    seen, events = [], []

    async def read(port: int):
        seen.append(port)
        await running.wait()
        return 'HTTP/1.1 200 OK'

    tool = StructuredTool.from_function(name='host_http_probe', description='test', coroutine=read)
    chat.services.copilot_service.host_toolset.build_tools = lambda *_: [tool]
    chat.model.turns = [
        ['我先检查。', tool_chunk('host_http_probe', '{"port":8'), tool_chunk(None, '080}', call_id=None)],
        [complete, AIMessageChunk(content=[{'type': 'reasoning', 'reasoning': 'private-plan'}]),
         '探测完成，', initial, '服务返回 200。', finish],
    ]

    def on_frame(event):
        events.append(event)
        if event['type'] == 'tool':
            (running if event['status'] == 'running' else complete).set()
        if event['type'] == 'delta' and event['text'] == '探测完成，':
            initial.set()
        if event['type'] == 'delta' and event['text'] == '服务返回 200。':
            finish.set()

    await stream(chat, on_frame)
    assert seen == [8080]
    tools = [e for e in events if e['type'] == 'tool']
    assert [e['status'] for e in tools] == ['running', 'succeeded']
    assert tools[0]['id'] == tools[1]['id'] and tools[1]['duration_ms'] > 0
    assert tools[0]['name'] == 'host_http_probe'
    live = json.dumps(events[:-1])
    assert all(value not in live for value in ('private-plan', 'private-id', '8080', 'HTTP/1.1'))
    assert events[-1]['type'] == 'message'
    reply = events[-1]['message']
    assert reply['content'] == '探测完成，服务返回 200。'
    assert reply['tool_runs'][0]['args'] == {'port': 8080}
    history = (await chat.client.get(chat.path)).json()['messages']
    assert [(item['role'], item['content']) for item in history] == [('user', '检查磁盘'), ('assistant', reply['content'])]


async def test_openai_stream_emits_text_and_uses_reported_totals_without_a_second_request(chat):
    import httpx
    from langchain_openai import ChatOpenAI

    requests = []

    async def transport(request):
        data = json.loads(request.content)
        requests.append(data)
        chunks = [
            dict(choices=[dict(index=0, delta={'role': 'assistant', 'content': '实时'})]),
            dict(choices=[dict(index=0, delta={'content': '结果'}, finish_reason='stop')]),
            dict(choices=[], usage={'prompt_tokens': 10, 'completion_tokens': 4, 'total_tokens': 14}),
        ]
        body = ''.join(f'data: {json.dumps(dict(c, id="turn", model="test", object="chat.completion.chunk"))}\n\n'
                       for c in chunks)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=body + 'data: [DONE]\n\n')

    async with AsyncClient(transport=httpx.MockTransport(transport)) as peer:
        model = ChatOpenAI(model='test', api_key='offline', http_async_client=peer, stream_usage=True)
        chat.services.copilot_service.llm_factory = lambda: model
        frames = await post(chat)
    assert len(requests) == 1 and requests[0]['stream'] and requests[0]['stream_options']['include_usage']
    assert [f['text'] for f in frames if f['type'] == 'delta'] == ['实时', '结果']
    assert frames[-1]['message']['content'] == '实时结果'
    metrics = (await chat.client.get('/api/v1/copilot/evaluation')).json()['current']
    assert (metrics['metered_answers'], metrics['total_tokens']) == (1, 14)
    calls = (await chat.client.get('/api/v1/models/calls')).json()
    assert calls['total'] == 1 and calls['input_tokens'] == 10 and calls['output_tokens'] == 4
    assert calls['items'][0]['task_id'] == frames[-1]['message']['id']


async def test_offline_collection_streams_call_names_but_no_untrusted_output(chat):
    service = chat.services.copilot_service
    service.llm_factory = lambda: None

    async def read():
        return 'private-output'

    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=name, description='test', coroutine=read)
        for name in ('docker_ps_inspect', 'host_overview_stats')]
    frames = await post(chat)
    assert [e['name'] for e in frames[:-1] if e['status'] == 'running'] == ['docker_ps_inspect', 'host_overview_stats']
    assert 'private-output' not in str(frames[:-1])
    assert frames[-1]['message']['tool_runs'][0]['output'] == 'private-output'


async def test_failed_duplicate_and_successful_calls_are_distinct_even_without_a_streaming_model(chat):
    async def read():
        raise TimeoutError('private-address')

    async def inspect():
        return 'ok'

    chat.services.copilot_service.host_toolset.build_tools = lambda *_: [
        StructuredTool.from_function(name='host_disk_inode', description='test', coroutine=read),
        StructuredTool.from_function(name='host_overview_stats', description='test', coroutine=inspect)]
    answers = [AIMessage(content='', tool_calls=[dict(name=name, args={}, id=str(i)) for i, name in enumerate(
        ['host_disk_inode', 'host_disk_inode', 'host_overview_stats'])]), AIMessage(content='仅核实了负载')]

    async def invoke(messages):
        return answers.pop(0)

    chat.model.bind_tools = lambda tools: SimpleNamespace(ainvoke=invoke)
    frames = await post(chat)
    tools = [(e['id'], e['status']) for e in frames if e['type'] == 'tool']
    assert tools == [(1, 'running'), (1, 'failed'), (2, 'running'), (2, 'skipped'), (3, 'running'), (3, 'succeeded')]
    assert 'private-address' not in str(frames)
    assert frames[-1]['message']['content'] == '仅核实了负载'


async def test_final_summary_streams_when_the_tool_budget_is_exhausted(chat):
    async def read():
        return 'disk=92%'

    service = chat.services.copilot_service
    service.max_tool_calls = 1
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(
        name='host_disk_inode', description='test', coroutine=read)]
    chat.model.turns = [[tool_chunk('host_disk_inode', '{}')], ['根分区', '已使用 92%。']]
    frames = await post(chat)
    assert [f['text'] for f in frames if f['type'] == 'delta'] == ['根分区', '已使用 92%。']
    assert frames[-1]['message']['content'] == '根分区已使用 92%。'


async def test_failed_stream_is_not_replayed_or_saved_as_a_finished_answer(chat):
    chat.model.turns = [['回答未完成', TimeoutError('private-provider-error')], ['不应重发']]
    frames = await post(chat)
    assert frames[0] == dict(type='delta', text='回答未完成') and frames[-1]['type'] == 'error'
    assert 'private-provider-error' not in str(frames)
    assert [m['role'] for m in (await chat.client.get(chat.path)).json()['messages']] == ['user']


async def test_incomplete_json_never_invokes_a_partially_parsed_tool(chat):
    calls = []

    async def read():
        calls.append(True)
        return 'ok'

    chat.services.copilot_service.host_toolset.build_tools = lambda *_: [
        StructuredTool.from_function(name='host_disk_inode', description='test', coroutine=read)]
    chat.model.turns = [[tool_chunk('host_disk_inode', '{')], ['参数未完成']]
    frames = await post(chat)
    assert not calls and not any(e['type'] == 'tool' for e in frames)
    assert frames[-1]['message']['content'] == '参数未完成'


async def test_credential_split_across_chunks_is_not_disclosed(chat):
    chat.model.turns = [['以下是示例：', 'pass', 'word=', 'private-value', '\n检查完成']]
    frames = await post(chat)
    assert 'private-value' not in str(frames)
    assert frames[-1]['message']['content'] == '以下是示例：password=[REDACTED]\n检查完成'


async def test_disconnect_saves_one_complete_reply_without_blocking_on_the_reader(chat):
    disconnect, release = asyncio.Event(), asyncio.Event()
    chat.model.turns = [['开始', release, *['继续'] * 140]]
    await stream(chat, lambda e: disconnect.set() if e['type'] == 'delta' else None, disconnect=disconnect)
    release.set()
    async with asyncio.timeout(3):
        await asyncio.gather(*chat.services.running_turns)
    messages = (await chat.client.get(chat.path)).json()['messages']
    assert [m['content'] for m in messages] == ['检查磁盘', '开始' + '继续' * 140]


async def test_investigation_streams_concurrent_experts_but_not_unvalidated_conclusions(chat):
    started, names = asyncio.Event(), []

    async def read():
        await started.wait()
        return '已核实'

    chat.services.copilot_service.host_toolset.build_tools = lambda *_: [
        StructuredTool.from_function(name=name, description='test', coroutine=read)
        for name in ('host_disk_inode', 'docker_ps_inspect')]

    def structured(schema, **options):
        async def answer(messages):
            if schema.__name__ == 'Plan':
                return {'steps': [dict(role=role, objective='检查' + role) for role in ('host', 'docker')]}
            return dict(summary='没有依据的结论', evidence_ids=[99], retry=[])
        return SimpleNamespace(ainvoke=answer)

    def bind(tools):
        async def invoke(messages):
            if messages[-1].type == 'tool':
                return AIMessage(content='专家未复核的推测')
            return AIMessage(content='', tool_calls=[dict(name=tools[0].name, args={}, id='same-id')])
        return SimpleNamespace(ainvoke=invoke)

    events = []
    chat.model.bind_tools = bind
    chat.model.with_structured_output = structured

    def emit(event):
        events.append(event)
        if event['type'] == 'tool' and event['status'] == 'running':
            names.append(event['name'])
            if len(names) == 2:
                started.set()

    await stream(chat, emit, mode='investigate', request_id=str(uuid4()))
    assert set(names) == {'host_disk_inode', 'docker_ps_inspect'}
    tools = [event for event in events if event['type'] == 'tool']
    assert {e['role'] for e in tools} == {'主机', '容器'}
    assert len({e['id'] for e in tools}) == 2
    for identifier in {e['id'] for e in tools}:
        assert [e['status'] for e in tools if e['id'] == identifier] == ['running', 'succeeded']
    assert events[-1]['message']['task']['status'] == 'partial'
    assert '专家未复核的推测' not in str(events) and '没有依据的结论' not in str(events)
