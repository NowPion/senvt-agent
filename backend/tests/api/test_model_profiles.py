import asyncio
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select

from app.config import Settings
from app.factory import create_app
from app.model_profiles import ModelProfile, ModelProfiles, ModelProfileWrite


PROFILES = '/api/v1/models/profiles'
DEFAULT = '/api/v1/models/default'
DISCOVER = '/api/v1/models/discover'
PROFILE = {'name': '主模型', 'model': 'vendor/agent-3:latest', 'base_url': 'https://models.example.com/v1'}
KEY = 'private-test-credential'


@pytest.fixture
def app(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key,
                      signing_key='local-test', webhook_token='local-test')


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        yield http


async def create(client, **changes):
    response = await client.post(PROFILES, json={**PROFILE, 'api_key': KEY, **changes})
    assert response.status_code == 201 and response.headers['cache-control'] == 'no-store'
    assert KEY not in response.text
    return response.json()


@pytest.fixture
def provider(monkeypatch):
    seen, replies = [], []

    async def respond(request):
        seen.append((request.method, str(request.url), request.headers.get('authorization')))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr('app.model_profiles.AsyncClient',
                        lambda **opts: AsyncClient(transport=httpx.MockTransport(respond), **opts))
    return seen, replies


async def test_discovery_uses_unsaved_endpoint_without_creating_a_profile_or_call(client, provider):
    seen, replies = provider
    replies.append(httpx.Response(200, json={'object': 'list', 'data': [
        {'id': 'vendor/Model:latest', 'owned_by': KEY}, {'id': 'alpha'}, {'id': 'alpha'},
        {'id': '@cf/meta/chat'}, {'id': ' '}, {'id': 'x' * 121}, {'id': KEY}, {'id': 'prefix-' + KEY},
        {'id': 42}, {'id': 'https://other.invalid'}, None, {},
    ]}))
    result = await client.post(DISCOVER, json={'base_url': 'https://models.example.com/prefix/v1/', 'api_key': KEY})
    assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
    assert result.json() == ['@cf/meta/chat', 'alpha', 'vendor/Model:latest']
    assert seen == [('GET', 'https://models.example.com/prefix/v1/models', 'Bearer ' + KEY)]
    assert (await client.get(PROFILES)).json()['profiles'] == []
    assert (await client.get('/api/v1/models/calls')).json()['total'] == 0


async def test_discovery_only_reuses_current_saved_credential_at_its_bound_address(client, provider):
    seen, replies = provider
    profile = await create(client, make_default=True)
    headers = {'X-Profile-Version': '1'}
    target = {'profile_id': profile['id'], 'base_url': profile['base_url']}
    replies.append(httpx.Response(200, json={'data': [{'id': 'local:1'}]}))
    assert (await client.post(DISCOVER, headers=headers, json=target)).json() == ['local:1']
    assert (await client.post(DISCOVER, json={'base_url': profile['base_url']})).status_code == 422
    assert (await client.post(DISCOVER, json=target)).status_code == 422
    changed = {**target, 'base_url': 'https://different.example.org/v1'}
    assert (await client.post(DISCOVER, headers=headers, json=changed)).status_code == 409
    (await client.put(PROFILES + '/' + profile['id'], json={**PROFILE, 'api_key': 'replacement'})).raise_for_status()
    assert (await client.post(DISCOVER, headers=headers, json=target)).status_code == 409
    assert seen == [('GET', PROFILE['base_url'] + '/models', 'Bearer ' + KEY)]


async def test_discovery_rejects_bad_destinations_and_never_relays_remote_error_details(client, provider):
    seen, replies = provider
    for address in ['https://host/value?key=' + KEY, 'https://host/v1/' + KEY, 'http://remote.example/v1']:
        bad = await client.post(DISCOVER, json={'base_url': address, 'api_key': KEY})
        assert bad.status_code == 422 and KEY not in bad.text
    assert not seen
    payload = {'base_url': 'http://localhost:11434/v1', 'api_key': KEY}
    for upstream, status in [
        (httpx.Response(401, text=KEY), 502), (httpx.Response(404, text=KEY), 502),
        (httpx.Response(302, headers={'location': 'https://other.example'}), 502),
        (httpx.Response(200, text='not json ' + KEY), 502), (httpx.Response(200, json={'data': {}}), 502),
        (httpx.ReadTimeout(KEY), 504), (httpx.ConnectError(KEY), 502),
    ]:
        replies.append(upstream)
        error = await client.post(DISCOVER, json=payload)
        assert error.status_code == status and error.headers['cache-control'] == 'no-store'
        assert KEY not in error.text and 'other.example' not in error.text
    replies.append(httpx.Response(200, json={'data': []}))
    assert (await client.post(DISCOVER, json=payload)).json() == []
    assert all(url == 'http://localhost:11434/v1/models' for _, url, _ in seen)


async def test_bad_input_never_exposes_secrets_or_saves_a_default(client):
    for change in [
        {'api_key': None}, {'api_key': ''}, {'api_key': ' '}, {'api_key': {'key': KEY}},
        {'api_key': KEY + '\n'}, {'api_key': KEY * 200}, {'name': 'x' * 61}, {'name': ' '},
        {'model': 'x' * 121}, {'model': 'foo\nbar'}, {'model': '/v1'}, {'model': 'https://host/v1'},
        {'model': 'sk-this-is-a-token'}, {'model': KEY}, {'name': KEY}, {'name': 'token=' + KEY},
        {'model': '127.0.0.1:8080/v1'}, {'model': 'localhost:11434'}, {'model': 'api.example.com/v1'},
        {'model': 'user:password@host/v1'}, {'model': 'api.example.com:8080'},
        {'unknown': KEY}, {'make_default': 'true'},
    ]:
        response = await client.post(PROFILES, json={**PROFILE, 'api_key': KEY, 'make_default': True, **change})
        assert response.status_code == 422 and KEY not in response.text
        assert isinstance(response.json()['detail'], str) and response.headers['cache-control'] == 'no-store'
    response = await client.put(DEFAULT, json={'profile_id': KEY})
    assert response.status_code == 422 and KEY not in response.text
    assert (await client.get(PROFILES)).json()['profiles'] == []


async def test_reject_unsafe_service_addresses_without_echo(client):
    for url in [
        '/v1', '//localhost/v1', 'https:///v1', 'ftp://host/v1', 'http://example.org/v1', 'http://8.8.8.8',
        'https://user:' + KEY + '@host/v1', 'https://host/v1?key=' + KEY, 'https://host/v1#' + KEY,
        'https://host/v1?', 'https://host/v1#', 'https://host/v1/' + KEY, 'https://host:99999/v1',
        'https://ho\nst', 'https://host/v1%0D', 'https://host\\other', 'https://host/../v1',
        'https://bad host/v1', 'http://[::1]other/v1', 'https://host/' + 'a' * 510,
    ]:
        response = await client.post(PROFILES, json={**PROFILE, 'api_key': KEY, 'base_url': url})
        assert response.status_code == 422 and KEY not in response.text
    assert (await client.get(PROFILES)).json()['profiles'] == []


async def test_secret_encryption_preservation_rotation_and_atomic_edit(client, db_session, vault):
    profile = await create(client)
    assert profile == {**PROFILE, 'id': profile['id'], 'has_key': True, 'version': 1}
    target = f"{PROFILES}/{profile['id']}"

    async def ciphertext():
        return await db_session.scalar(select(ModelProfile.encrypted_key).where(ModelProfile.id == UUID(profile['id'])))

    blob = await ciphertext()
    assert KEY.encode() not in blob and vault.decrypt(blob) == KEY
    for change in [{}, {'api_key': None}, {'api_key': ''}]:
        response = await client.put(target, json={**PROFILE, 'name': '另一个名称', **change})
        assert response.json()['name'] == '另一个名称' and KEY not in response.text
        assert await ciphertext() == blob
    for base_url in ('https://other.example.com/v1', PROFILE['base_url'] + '/other'):
        response = await client.put(target, json={**PROFILE, 'make_default': True, 'base_url': base_url})
        assert response.status_code == 409 and KEY not in response.text
    listing = (await client.get(PROFILES)).json()
    assert listing['default_id'] is None and listing['profiles'] == [{**profile, 'name': '另一个名称', 'version': 4}]
    local = 'http://[::1]:11434/v1'
    response = await client.put(target, json={**PROFILE, 'base_url': local, 'api_key': 'new-key', 'make_default': True})
    assert response.json()['base_url'] == local and 'new-key' not in response.text
    assert vault.decrypt(await ciphertext()) == 'new-key'
    assert (await client.get(PROFILES)).json()['default_id'] == profile['id']


async def test_default_is_shared_but_explicit_resolution_never_falls_back(client, db_session, vault):
    worker = ModelProfiles(None, vault)
    assert not await worker.configured(db_session) and await worker.resolve(db_session) is None
    a = await create(client, make_default=True)
    b = await create(client, name='内网', base_url='http://192.168.10.2:8080/v1', api_key='local')
    first = await worker.resolve(db_session)
    assert first.id == UUID(a['id']) and first.api_key.get_secret_value() == KEY and KEY not in repr(first)
    assert await worker.configured(db_session)
    assert (await worker.resolve(db_session, UUID(b['id']))).api_key.get_secret_value() == 'local'
    assert (await client.delete(f"{PROFILES}/{a['id']}")).status_code == 409
    assert (await client.put(DEFAULT, json={'profile_id': str(uuid4())})).status_code == 404
    listing = await client.get(PROFILES)
    assert listing.headers['cache-control'] == 'no-store' and listing.json()['default_id'] == a['id']
    assert (await client.put(DEFAULT, json={'profile_id': b['id']})).status_code == 204
    assert (await worker.resolve(db_session)).id == UUID(b['id'])
    edited = await client.put(f"{PROFILES}/{b['id']}", json={**PROFILE, 'model': 'updated:1', 'api_key': 'rotated'})
    assert edited.status_code == 200 and 'rotated' not in edited.text
    current = await worker.resolve(db_session)
    assert current.id == UUID(b['id']) and current.model == 'updated:1' and current.api_key.get_secret_value() == 'rotated'
    assert (await client.delete(f"{PROFILES}/{a['id']}")).status_code == 204
    with pytest.raises(HTTPException) as error:
        await worker.resolve(db_session, UUID(a['id']))
    assert error.value.status_code == 404
    assert (await client.put(DEFAULT, json={'profile_id': None})).status_code == 204
    assert not await worker.configured(db_session) and await worker.resolve(db_session) is None
    assert (await client.delete(f"{PROFILES}/{b['id']}")).status_code == 204


async def test_environment_fallback_and_private_metadata(session_factory, master_key, db_session):
    settings = Settings(_env_file=None, llm_model='local:1', llm_base_url='http://localhost:8000/v1',
                        llm_api_key=SecretStr(KEY))
    app = create_app(settings=settings, session_factory=session_factory, master_key=master_key)
    service = app.state.container.model_profiles
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        listing = await client.get(PROFILES)
        assert KEY not in listing.text
        assert listing.json()['environment'] == {'configured': True, 'model': 'local:1', 'base_url': settings.llm_base_url}
        await create(client, make_default=True)
        assert (await service.resolve(db_session)).id is not None
        assert (await client.put(DEFAULT, json={'profile_id': None})).status_code == 204
        current = await service.resolve(db_session)
        assert current.id is None and current.name == '环境配置' and current.api_key.get_secret_value() == KEY
        settings.llm_base_url += '?token=private-query'
        settings.llm_model = KEY
        response = await client.get(PROFILES)
        assert KEY not in response.text and 'private-query' not in response.text
        assert not response.json()['environment']['configured'] and await service.resolve(db_session) is None


async def test_model_namespaces_tags_and_filenames_work_for_saved_and_environment_models(client, vault, db_session):
    settings = Settings(_env_file=None, llm_api_key=SecretStr(KEY), llm_base_url=PROFILE['base_url'])
    service = ModelProfiles(settings, vault)
    for model in ('@cf/meta/llama-3.1-8b-instruct', 'hf.co/组织名/模型名:量化标签', 'llama.gguf',
                  'team/@vendor/chat@latest', 'gemini-2.5-pro@20250617'):
        settings.llm_model = model
        assert (await service.resolve(db_session)).model == model
        profile = await create(client, model=model)
        assert (await service.resolve(db_session, UUID(profile['id']))).model == model


async def test_stale_confirmations_cannot_test_select_edit_or_delete_a_rotated_profile(client, session_factory, vault):
    profile = await create(client)
    profile_id = UUID(profile['id'])
    service = ModelProfiles(None, vault)
    body = ModelProfileWrite(**PROFILE, api_key='replacement-key')

    async def rotate():
        async with session_factory() as session:
            return await service.save(session, body, profile_id, expected_version=profile['version'])

    results = await asyncio.gather(rotate(), rotate(), return_exceptions=True)
    assert sum(isinstance(item, HTTPException) and item.status_code == 409 for item in results) == 1
    updated = next(item for item in results if not isinstance(item, Exception))
    assert updated.version == 2
    for action in (service.resolve, service.set_default, service.delete):
        async with session_factory() as session:
            with pytest.raises(HTTPException) as error:
                await action(session, profile_id, expected_version=1)
        assert error.value.status_code == 409
    async with session_factory() as session:
        resolved = await service.resolve(session, profile_id, expected_version=2)
        assert resolved.api_key.get_secret_value() == 'replacement-key'
    listing = (await client.get(PROFILES)).json()
    assert listing['default_id'] is None and listing['profiles'] == [{**profile, 'version': 2}]


async def test_switch_versions_both_profiles_and_same_default_is_a_noop(client, db_session, vault):
    service = ModelProfiles(None, vault)
    a, b = await create(client, make_default=True), await create(client, name='备选')
    a_id, b_id = UUID(a['id']), UUID(b['id'])

    async def versions():
        return {row.id: row.version for row in (await service.listing(db_session)).profiles}

    assert await versions() == {a_id: 1, b_id: 1}
    await service.set_default(db_session, b_id, expected_version=1)
    assert await versions() == {a_id: 2, b_id: 2}
    await service.set_default(db_session, b_id, expected_version=2)
    assert await versions() == {a_id: 2, b_id: 2}
    body = ModelProfileWrite(**PROFILE, make_default=True)
    edited = await service.save(db_session, body, a_id, expected_version=2)
    assert edited.version == 3 and await versions() == {a_id: 3, b_id: 3}
    with pytest.raises(HTTPException) as error:
        await service.set_default(db_session, None, expected_version=2)
    assert error.value.status_code == 409
    await db_session.rollback()
    await service.set_default(db_session, None, expected_version=3)
    assert await versions() == {a_id: 4, b_id: 3}


async def test_concurrent_switch_and_delete_cannot_drop_the_default(client):
    first, second = await asyncio.gather(create(client, make_default=True), create(client, name='次选', make_default=True))
    listing = (await client.get(PROFILES)).json()
    assert listing['default_id'] in {first['id'], second['id']}
    other = second if listing['default_id'] == first['id'] else first
    selected, deleted = await asyncio.gather(client.put(DEFAULT, json={'profile_id': other['id']}),
                                              client.delete(f"{PROFILES}/{other['id']}"))
    final = (await client.get(PROFILES)).json()
    if selected.status_code == 204:
        assert deleted.status_code == 409 and final['default_id'] == other['id']
    else:
        assert selected.status_code == 404 and deleted.status_code == 204
        assert final['default_id'] == listing['default_id']
    assert final['default_id'] in {item['id'] for item in final['profiles']}


async def test_only_local_same_origin_access(app, client):
    for headers in [{'origin': 'https://unrelated.example'}, {'host': 'unrelated.example'}, {'sec-fetch-site': 'cross-site'}]:
        assert (await client.get(PROFILES, headers=headers)).status_code == 403
        response = await client.post(PROFILES, headers=headers, json={**PROFILE, 'api_key': KEY})
        assert response.status_code == 403 and KEY not in response.text
    transport = ASGITransport(app=app, client=('192.168.1.2', 8000))
    async with AsyncClient(transport=transport, base_url='http://127.0.0.1') as remote:
        assert (await remote.get(PROFILES)).status_code == 403
    assert (await client.get(PROFILES)).json()['profiles'] == []
