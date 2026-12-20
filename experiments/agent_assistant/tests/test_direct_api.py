import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from experiments.agent_assistant.app import create_app
from experiments.agent_assistant.business_contracts import CONTRACTS
from experiments.agent_assistant.direct_api import DirectAPI
from experiments.agent_assistant.store import Conflict, Store
from experiments.agent_assistant.tasks import TASKS

URLS = {domain: 'https://' + domain + '.invalid' for domain in ('hospital', 'shift', 'school-lunch')}


@pytest.mark.parametrize('task', CONTRACTS)
def test_direct_transport_has_no_private_business_database(tmp_path, task):
    store = Store(tmp_path)
    store.set_budget(100)
    domain = TASKS[task]['domain']
    seen = []
    def service(request):
        seen.append(request)
        return httpx.Response(200, json={})
    api = DirectAPI(tmp_path, URLS, store, transport=httpx.MockTransport(service))
    run, _ = store.create('owner', 'direct-run-key', task, [domain], 50, task_id=task,
                          task_inputs={'direct_api': api.binding, 'direct_approved': True})
    api.prepare(run)
    async def scenario():
        with pytest.raises(Conflict):
            await api.request(run, domain, 'GET', '/openapi.json')
        for wrong in set(URLS) - {domain}:
            with pytest.raises(Conflict):
                await api.request(run, wrong, 'GET', '/openapi.json', authorization='Bearer operator')
        await api.request(run, domain, 'GET', '/openapi.json', authorization='Bearer operator')
        with pytest.raises(Conflict):
            await api.restore(run)
        changed = DirectAPI(tmp_path, {**URLS, domain: 'https://other.invalid'}, store)
        with pytest.raises(Conflict):
            await changed.start(run)
        store.update(run['id'], status='stopped')
        with pytest.raises(Conflict):
            await api.request(run, domain, 'PUT', '/save', authorization='Bearer operator')
    asyncio.run(scenario())
    assert len(seen) == 1 and str(seen[0].url) == URLS[domain] + '/openapi.json'
    assert seen[0].headers['authorization'] == 'Bearer operator'
    assert 'x-trial-token' not in seen[0].headers and 'x-sawa-service-token' not in seen[0].headers
    assert not api.children and not list(tmp_path.rglob('database.sqlite3'))


def test_direct_selection_and_approval(tmp_path, monkeypatch):
    monkeypatch.setenv('SAWA_TRIAL_WEB_TOKEN', 'test-only')
    app = create_app({'direct_api': URLS}, tmp_path, gemini_client=httpx.AsyncClient())
    app.state.store.set_budget(100)
    def service(request):
        assert request.method == 'GET'
        assert request.url.path == '/api/school-lunch/facilities'
        return httpx.Response(200, json=[{'id': 7, 'name': 'テスト学校'}])
    app.state.sandbox.transport = httpx.MockTransport(service)
    with TestClient(app, headers={'X-Trial-Token': 'test-only', 'Authorization': 'Bearer operator'}) as client:
        assert client.get('/config').json()['direct']
        selection = client.post('/tasks/lunch_import/targets', json={'inputs': {'month': '2026-01'}}).json()
        data = dict(request_key='original-key', task_id='lunch_import', selection_id=selection['selection_id'],
                    target_keys=['7'], cap_cents=50)
        assert client.post('/runs', json=data).status_code == 409
        data['direct_approval'] = dict(task='lunch_import', selection=selection['selection_id'],
                                       targets=['7'], layout=None, changes=client.get('/config').json()['preparation']['lunch_import'])
        assert client.post('/runs', json={**data, 'target_keys': ['8']}).status_code == 409
        assert client.post('/runs', json={**data, 'direct_approval': {**data['direct_approval'], 'changes': '別の処理'}}).status_code == 409
        response = client.post('/runs', json=data)
        assert response.status_code == 201, response.text
        run = response.json()
        assert run['status'] == 'waiting_input'
        assert run['task_inputs']['inputs']['facility_id'] == 7
        assert client.post('/runs/' + run['id'] + '/rollback').status_code == 403
        assert client.put('/hospital-source', json={}).status_code == 403
        assert not list(tmp_path.rglob('database.sqlite3'))
        assert not (tmp_path / 'ledger.sqlite3').exists()
        assert Store(tmp_path / 'direct').get(run['id'])['status'] == 'waiting_input'


def test_lookup_never_writes(tmp_path):
    api = DirectAPI(tmp_path, URLS, Store(tmp_path))
    run = dict(id='a'*32, domains=['shift'], purpose='target_lookup')
    with pytest.raises(Conflict):
        asyncio.run(api.request(run, 'shift', 'POST', '/solve', authorization='Bearer operator'))
    with pytest.raises(ValueError):
        DirectAPI(tmp_path, {**URLS, 'shift': 'http://remote.invalid'}, Store(tmp_path))


@pytest.mark.parametrize('task', ['shift_check', 'shift_export', 'lunch_month_exports'])
def test_direct_review_to_completion(tmp_path, task):
    from experiments.agent_assistant.business_workflow import BusinessWorkflow
    from experiments.agent_assistant.tests.test_business_workflow import NoModel
    from experiments.agent_assistant.tests.test_selected_tasks import shift, lunch
    from experiments.agent_assistant.tools import Tools

    store, native, _, seed = (shift if task.startswith('shift') else lunch)(tmp_path, task)
    store.update(seed['id'], status='stopped')
    async def service(request):
        assert request.headers['authorization'] == 'Bearer operator'
        return await native.request(run, seed['domains'][0], request.method, request.url.path,
                                    params=dict(request.url.params))
    api = DirectAPI(tmp_path, URLS, store, transport=httpx.MockTransport(service))
    tools = Tools(store, api)
    engine = BusinessWorkflow(store, tools, NoModel())
    run, _ = store.create('operator', 'direct-completion', task, seed['domains'], 100, task_id=task,
                          task_inputs={**seed['task_inputs'], 'direct_api': api.binding, 'direct_approved': True})
    ident = run['id']
    tools.authorizations[ident] = 'Bearer operator'
    api.prepare(run)
    engine.initialize(run)
    async def scenario():
        await engine.advance(ident)
        review = tools.flow.review(ident)
        assert review['state'] == 'awaiting_approval'
        assert store.get(ident)['status'] != 'completed'
        await tools.flow.decide(store.get(ident), review['id'], True, '')
        await engine.advance(ident)
        assert store.get(ident)['status'] == 'completed'
        reads = list(native.reads)
        await engine.advance(ident)
        assert native.reads == reads and not native.writes
        assert not (api.path(ident) / 'data').exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('path', ['/solve-runs', '/planning/constraint-date-counts'])
@pytest.mark.parametrize('environment', ['stg', 'prod'])
def test_shift_uses_authenticated_proxy_for_lookup(tmp_path, path, environment):
    endpoints = dict(URLS, shift=f'https://shift-api-{environment}-avlnzjjrca-dt.a.run.app')
    def proxy(request):
        assert str(request.url) == f'https://shift-web-{environment}-avlnzjjrca-dt.a.run.app/api/backend' + path + '?limit=1'
        assert request.headers['authorization'] == 'Bearer operator'
        assert 'x-sawa-service-token' not in request.headers
        return httpx.Response(200)
    api = DirectAPI(tmp_path, endpoints, Store(tmp_path), transport=httpx.MockTransport(proxy))
    assert api.configs['shift']['url'] == endpoints['shift']
    run = dict(id='lookup', purpose='target_lookup', domains=['shift'], status='running')
    response = asyncio.run(api.request(run, 'shift', 'GET', path, params={'limit': 1},
                                       authorization='Bearer operator'))
    assert response.status_code == 200
