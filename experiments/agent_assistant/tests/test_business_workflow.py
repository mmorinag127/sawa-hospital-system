"""Actual controller/Tools against synthetic native transport; no paid model/OCR proof."""
import asyncio
from unittest.mock import AsyncMock
from copy import deepcopy

import httpx
import pytest

from experiments.agent_assistant.business_contracts import CONTRACTS, model_definitions, server_tools
from experiments.agent_assistant.business_workflow import BusinessWorkflow
from experiments.agent_assistant.store import Conflict
from experiments.agent_assistant.tasks import public_tasks
from experiments.agent_assistant.tests.test_selected_tasks import setup, shift, lunch, get, QUERY


class NoModel:
    def __init__(self):
        self.tasks = {}
        self.started = []
        self.followed = []

    def for_run(self, ident):
        return None

    async def start(self, run):
        self.started.append(run['id'])
        raise AssertionError('Native completion must not ask a model what to do next')

    async def refresh_usage(self, *args, **kwargs):
        raise AssertionError('No model request was sent')


def attach(store, native, tools, run):
    engine = BusinessWorkflow(store, tools, NoModel())
    directory = native.path(run['id']) / 'data' / run['domains'][0]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'database.sqlite3').write_bytes(b'synthetic working-copy marker')
    if not hasattr(native, 'start'):
        async def start(run):
            pass
        native.start = start
    async def release_completed(ident, *, expected_generation):
        current = store.get(ident)
        assert current['status'] == 'completed'
        assert current['generation'] == expected_generation
        return True
    native.release_completed = AsyncMock(side_effect=release_completed)
    engine.initialize(store.get(run['id']))
    return engine, store.get(run['id'])


def test_missing_business_data_stops_without_replaying_completion(tmp_path):
    from experiments.agent_assistant.workflow_completion import BusinessInputRequired
    async def scenario():
        store,native,tools,run=shift(tmp_path)
        engine,run=attach(store,native,tools,run)
        engine.checkpoint(run['id'],phase='saving')
        engine.advance=AsyncMock(side_effect=BusinessInputRequired('糖尿の一人量が未登録です'))
        await engine.drive(run['id'])
        engine.advance.assert_awaited_once()
        assert engine.state(run['id'])['phase']=='support'
        assert engine.state(run['id'])['attempts']==4
        assert not native.writes
    asyncio.run(scenario())


def test_fax_completion_attempt_changes_only_after_explicit_epoch_update(tmp_path):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store=Store(tmp_path/'ledger');store.set_budget(100)
        run,_=store.create('operator','fax-attempt','FAX',['hospital'],100,task_id='hospital_pending_faxes')
        store.update(run['id'],status='running')
        native=Native(tmp_path/'files');tools=Tools(store,native)
        engine,run=attach(store,native,tools,store.get(run['id']))
        engine.call=AsyncMock(return_value={'ok':True})
        await engine.complete(run,None)
        first=engine.call.call_args.args[-1]
        await engine.complete(run,None)
        assert engine.call.call_args.args[-1]==first
        engine.checkpoint(run['id'],epoch=1)
        await engine.complete(run,None)
        assert engine.call.call_args.args[-1]!=first
        assert not native.writes
    asyncio.run(scenario())


def test_first_fax_review_does_not_pause_preparation_of_remaining_faxes(tmp_path):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store=Store(tmp_path/'ledger');store.set_budget(100)
        run,_=store.create('operator','fax-progress','FAX',['hospital'],100,task_id='hospital_pending_faxes')
        store.update(run['id'],status='running')
        native=Native(tmp_path/'files');tools=Tools(store,native)
        engine,run=attach(store,native,tools,store.get(run['id']))
        native.sources['A']['status']='completed'
        await tools.faxes.refresh(run)
        first=(await tools.faxes.submit(run,'A','原本を確認してください'))['review']
        assert await engine.pause_model(run['id'],'first-review',{'queued_for_human':True}) is False
        native.sources['B']['status']='completed'
        await tools.faxes.refresh(run)
        assert await engine.pause_model(run['id'],'other-ready',{'ok':True}) is False
        await tools.faxes.submit(run,'B','次の原本を確認してください')
        assert await engine.pause_model(run['id'],'all-reviews',{'queued_for_human':True}) is True
        store.update(run['id'],status='budget_reached',spent=run['cap'],reserved=0)
        run=store.get(run['id'])
        engine.providers.resume=AsyncMock()
        for fax in ('A','B'):
            review=tools.faxes.item(run['id'],fax)['review']
            await tools.faxes.decide(run,fax,review['id'],True,'合成コピーの承認')
            if fax=='A':
                assert await engine.advance(run['id']) is False
                assert store.get(run['id'])['status']=='budget_reached'
        engine.begin_reconciliation(run)
        assert engine.state(run['id'])['epoch']==0
        assert await engine.pause_model(run['id'],'all-approved',{'ok':True}) is True
        assert tools.faxes.item(run['id'],'A')['review']['id']==first['id']
        assert not native.writes
        store.update(run['id'],spent=run['cap'],reserved=0)
        async def finish(current, review):
            store.update(current['id'],status='completed')
        engine.complete=AsyncMock(side_effect=finish)
        engine.providers.refresh_usage=AsyncMock()
        assert await engine.advance(run['id']) is False
        engine.complete.assert_awaited_once()
        assert store.get(run['id'])['status']=='completed'
        engine.providers.resume.assert_not_awaited()
        assert not engine.providers.started
    asyncio.run(scenario())


def test_quiescent_approval_refreshes_background_faxes_and_continues_only_remaining_reviews(tmp_path):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store=Store(tmp_path/'ledger');store.set_budget(100)
        run,_=store.create('operator','fax-refresh','FAX',['hospital'],100,task_id='hospital_pending_faxes')
        store.update(run['id'],status='running')
        native=Native(tmp_path/'files');tools=Tools(store,native)
        engine,run=attach(store,native,tools,store.get(run['id']))
        native.sources['A']['status']='completed'
        await tools.faxes.refresh(run)
        first=(await tools.faxes.submit(run,'A','原本を確認してください'))['review']
        engine.checkpoint(run['id'],phase='approval')
        native.sources['B']['status']='completed'
        engine.continue_model=AsyncMock()
        assert await engine.advance(run['id']) is True
        engine.continue_model.assert_awaited_once()
        assert tools.faxes.item(run['id'],'B')['state']=='ready'
        assert tools.faxes.item(run['id'],'A')['review']['id']==first['id']
        assert not native.writes
    asyncio.run(scenario())


def test_binding_drift_blocks_native_restart_before_background_refresh(tmp_path, monkeypatch):
    from experiments.agent_assistant import execution_binding
    async def scenario():
        store,native,tools,run=shift(tmp_path)
        engine,run=attach(store,native,tools,run)
        store.event(run['id'],'execution_binding',{'synthetic_previous_binding':True})
        def changed(*args,**kwargs):
            raise Conflict('native source changed')
        monkeypatch.setattr(execution_binding,'record',changed)
        native.start=AsyncMock()
        before=store.get(run['id'])
        with pytest.raises(Conflict,match='native source changed'):
            await engine.advance(run['id'])
        assert store.get(run['id'])['status']=='reconciliation_required'
        assert store.get(run['id'])['generation']==before['generation']
        native.start.assert_not_awaited()
        assert not native.writes
    asyncio.run(scenario())


def test_early_fax_correction_pauses_at_real_tool_boundary_and_delivers_answer(tmp_path):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store=Store(tmp_path/'ledger');store.set_budget(100)
        run,_=store.create('operator','early-correction','FAX',['hospital'],100,task_id='hospital_pending_faxes')
        store.update(run['id'],status='running')
        native=Native(tmp_path/'files');tools=Tools(store,native)
        engine,run=attach(store,native,tools,store.get(run['id']))
        native.sources['A']['status']='completed'
        await tools.faxes.refresh(run)
        review=(await tools.faxes.submit(run,'A','確認案'))['review']
        await tools.faxes.decide(run,'A',review['id'],False,'原文を保持してください')
        assert await engine.pause_model(run['id'],'actual-read-command',{'ok':True}) is True
        engine.continue_model=AsyncMock()
        assert await engine.advance(run['id']) is True
        message=engine.continue_model.await_args.args[1]
        assert 'A: 原文を保持してください' in message
        assert tools.faxes.item(run['id'],'A')['state']=='needs_correction'
        assert not native.writes
    asyncio.run(scenario())


def test_fax_correction_without_pause_uses_verified_provider_recovery(tmp_path):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store=Store(tmp_path/'ledger');store.set_budget(100)
        run,_=store.create('operator','early-recovery','FAX',['hospital'],100,task_id='hospital_pending_faxes')
        store.update(run['id'],status='running')
        native=Native(tmp_path/'files');tools=Tools(store,native)
        engine,run=attach(store,native,tools,store.get(run['id']))
        engine.providers.resume=AsyncMock(side_effect=Conflict('未確定の更新は再送しません'))
        with pytest.raises(Conflict,match='未確定の更新'):
            await engine.continue_model(run,'訂正を保持')
        engine.providers.resume.assert_awaited_once_with(run['id'])
        assert store.get(run['id'])['status']=='reconciliation_required'
        assert not store.events(run['id'],kinds=('business_model_wait','business_model_send'))
        assert not native.writes
    asyncio.run(scenario())


def test_exhausted_correction_cannot_reactivate_provider_or_recovery(tmp_path):
    async def scenario():
        store,native,tools,run=shift(tmp_path)
        engine,run=attach(store,native,tools,run)
        store.update(run['id'],spent=run['cap'],reserved=0)
        engine.providers.resume=AsyncMock()
        engine.require_binding=AsyncMock()
        assert await engine.advance(run['id']) is False
        engine.require_binding.assert_not_awaited()
        store.update(run['id'],status='running')
        await engine.continue_model(run,'保存済み回答は保持')
        assert store.get(run['id'])['status']=='budget_reached'
        assert await engine.advance(run['id']) is False
        engine.providers.resume.assert_not_awaited()
        assert not engine.providers.started
        assert not native.writes
    asyncio.run(scenario())


def test_every_visible_task_has_a_server_contract_and_models_cannot_finalize(tmp_path):
    assert set(CONTRACTS) == {task['id'] for task in public_tasks()}
    assert len(CONTRACTS) == 12
    async def scenario():
        for task in CONTRACTS:
            store, native, tools, run = setup(tmp_path / task, task, [])
            engine, run = attach(store, native, tools, run)
            names = {definition['name'] for definition in model_definitions(tools, run)}
            assert not names.intersection(server_tools(task))
            for operation in server_tools(task):
                with pytest.raises(Conflict, match='業務進行サーバー'):
                    await tools.execute(run['id'], 0, operation, {}, 'forged-' + operation)
            assert not native.writes
    asyncio.run(scenario())


@pytest.mark.parametrize('task', ['hospital_outputs', 'shift_check', 'shift_export', 'lunch_month_exports'])
@pytest.mark.parametrize('budget_paused', [False, True])
def test_selected_native_task_reaches_review_and_finishes_after_approval_without_model(tmp_path, task, budget_paused):
    async def scenario():
        if task.startswith('shift_'):
            store, native, tools, run = shift(tmp_path, task)
        elif task == 'lunch_month_exports':
            store, native, tools, run = lunch(tmp_path, task)
            request = native.request
            async def require_school_name(run, domain, method, path, **kwargs):
                if path == '/api/school-lunch/work-schedules/monthly/export':
                    assert kwargs['params']['facility_name'] == '合成試験校'
                return await request(run, domain, method, path, **kwargs)
            native.request = require_school_name
        else:
            store, native, tools, run = setup(tmp_path, task, [{'key': 'O1', 'label': '合成確定注文', 'data': {'id': 'O1'}}])
            native.data['/orders/O1/workflow-v2'] = {'order_id': 'O1', 'state': 'confirmed', 'revision': 1, 'facility_id': 'F1', 'week_start': '2026-11-02', 'confirmed_snapshot_id': 'synthetic-snapshot', 'blockers': []}
        engine, run = attach(store, native, tools, run)
        assert await engine.advance(run['id']) is False
        review = tools.flow.review(run['id'])
        assert review['state'] == 'awaiting_approval'
        if task == 'shift_check':
            from experiments.agent_assistant.shift_review import build_shift_review
            view = build_shift_review(review)
            assert view['demand_known'] and view['constraints_known'] and view['validation_known']
            assert {e['operation'] for e in review['evidence']} >= {'shift_get_demands','shift_get_constraints','shift_get_staff'}
            assert review['actions'] == []
            assert '変更しません' in review['summary']
        assert store.get(run['id'])['status'] != 'completed'
        before = len(native.writes)
        if budget_paused:
            store.update(run['id'],status='budget_reached')
            paused = store.get(run['id'])
            assert engine.projection(paused, review)['next_action']=='approve'
            with pytest.raises(Conflict):
                await tools.flow.decide(paused, review['id'], False, 'AIへの訂正依頼')
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        assert await engine.advance(run['id']) is False
        assert store.get(run['id'])['status'] == 'completed'
        assert len(native.writes) == before
        native.release_completed.assert_awaited_once_with(run['id'], expected_generation=run['generation'])
        with store.read() as db:
            count = db.execute('SELECT COUNT(*) FROM artifacts WHERE run_id=?', (run['id'],)).fetchone()[0]
        assert count == len(CONTRACTS[task].deliverables) if task != 'shift_check' else count == 0
        assert not engine.providers.started
        assert store.get(run['id'])['reserved'] == 0
        # Re-entering the same completed business never repeats writes/outputs.
        assert await engine.advance(run['id']) is False
        with store.read() as db:
            assert db.execute('SELECT COUNT(*) FROM artifacts WHERE run_id=?', (run['id'],)).fetchone()[0] == count
    asyncio.run(scenario())


def test_preparing_durable_request_is_not_driven_before_initial_checkpoint(tmp_path):
    from types import SimpleNamespace
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_check')
        engine, run = attach(store, native, tools, run)
        store.update(run['id'], status='preparing')
        ready = False
        native.durable_store = SimpleNamespace(working_copy_ready=lambda ident:ready)
        started = asyncio.Event()
        engine.drive = AsyncMock(side_effect=lambda ident: started.set())
        await engine.kick_many([run['id']])
        assert not engine.jobs
        assert not engine.drive.called
        ready = True
        await engine.kick_many([run['id']])
        try:
            await asyncio.wait_for(started.wait(), 5)
            engine.drive.assert_awaited_once_with(run['id'])
        finally:
            await engine.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('task', ['shift_next_month', 'shift_wishes', 'shift_absence'])
def test_shift_generation_approval_and_export_are_server_owned(tmp_path, task):
    async def scenario():
        store, native, tools, run = shift(tmp_path, task)
        native.data['/solve-runs'] = []
        native.data['/solve-runs/501']['command_precondition'] = {'candidate_id': 77, 'candidate_revision': 'a' * 64, 'input_revision': 'b' * 64}
        native.data['/constraints']['collection_revision'] = 1
        if task == 'shift_absence':
            context = run['task_inputs']
            context['inputs']['absence_date'] = '2026-11-02'
            context['targets'] = [{'key': '1', 'label': '合成人員', 'data': {'id': 1, 'name': '合成人員'}}]
            store.update(run['id'], task_inputs=context)
        transport = native.request
        async def request(run, domain, method, path, **kwargs):
            if path == '/solve' and method == 'POST':
                native.writes.append((path, deepcopy(kwargs)))
                return httpx.Response(200, json={'solve_run_id': 501})
            if path == '/constraints' and method == 'POST':
                native.data[path]['items'].append({'id': 10, **kwargs['body']})
            return await transport(run, domain, method, path, **kwargs)
        native.request = request
        engine, run = attach(store, native, tools, store.get(run['id']))
        assert await engine.advance(run['id']) is False
        review = tools.flow.review(run['id'])
        assert review['state'] == 'awaiting_approval'
        assert native.data['/solve-runs/501']['confirmed'] is False
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        engine = BusinessWorkflow(store, tools, NoModel())
        assert not engine.decision_ready(run['id'], False, review_id=review['id'], schedule=False)
        assert tools.flow.review(run['id'])['state'] == 'approved'
        assert await engine.advance(run['id']) is False
        assert store.get(run['id'])['status'] == 'completed'
        assert native.data['/solve-runs/501']['confirmed'] is True
        assert sum(path.endswith('/confirm') for path, _ in native.writes) == 1
        assert not engine.providers.started
    asyncio.run(scenario())


def test_daily_three_outputs_finish_after_approval_even_without_a_model_connection(tmp_path):
    from experiments.agent_assistant.tests.test_daily_completion import setup as daily
    from experiments.agent_assistant.tests.daily_question_fixture import complete
    async def scenario():
        store, native, tools, run = daily(tmp_path)
        await complete(tools, run)
        engine, run = attach(store, native, tools, store.get(run['id']))
        result = await engine.call(run, 'prepare_lunch_daily_review', {}, 'test-preparation')
        assert result['queued_for_human']
        review = tools.flow.review(run['id'])
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        assert await engine.advance(run['id']) is False
        assert store.get(run['id'])['status'] == 'completed'
        assert not engine.providers.started
        with store.read() as db:
            assert db.execute('SELECT COUNT(*) FROM artifacts WHERE run_id=?', (run['id'],)).fetchone()[0] == 3
    asyncio.run(scenario())


@pytest.mark.parametrize('after_projection', [False, True])
def test_confirmed_native_response_survives_projection_loss_and_controller_restart(tmp_path, after_projection):
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_wishes')
        native.data['/solve-runs'] = []
        native.data['/solve-runs/501']['command_precondition'] = {'candidate_id': 77, 'candidate_revision': 'a' * 64, 'input_revision': 'b' * 64}
        native.data['/constraints']['collection_revision'] = 1
        transport = native.request
        async def request(run, domain, method, path, **kwargs):
            if path == '/solve' and method == 'POST':
                native.writes.append((path, deepcopy(kwargs)))
                return httpx.Response(200, json={'solve_run_id': 501})
            return await transport(run, domain, method, path, **kwargs)
        native.request = request
        engine, run = attach(store, native, tools, run)
        await engine.advance(run['id'])
        review = tools.flow.review(run['id'])
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        original = tools.native_result
        async def interrupted(run, name, args, response):
            if name == 'shift_confirm':
                if after_projection:
                    await original(run, name, args, response)
                raise ConnectionError('synthetic gateway loss after native commit')
            return await original(run, name, args, response)
        tools.native_result = interrupted
        with pytest.raises(ConnectionError):
            await engine.advance(run['id'])
        assert native.data['/solve-runs/501']['confirmed']
        assert store.get(run['id'])['status'] != 'completed'
        tools.native_result = original
        from experiments.agent_assistant.durable import PostgresStore
        # Exercise production fencing SQL on this isolated ledger. Actual
        # PostgreSQL snapshot/ownership checks remain in test_durable_postgres.
        PostgresStore.recover(store)
        restarted = BusinessWorkflow(store, tools, NoModel())
        await restarted.advance(run['id'])
        assert store.get(run['id'])['status'] == 'completed'
        assert sum(path.endswith('/confirm') for path, _ in native.writes) == 1
        assert any(event['kind'] == 'business_write_recovery' for event in store.events(run['id']))
        assert tools.flow.review(run['id'])['decision']['approve']
        assert not restarted.providers.started
    asyncio.run(scenario())


def test_batch_wakeup_drives_approved_work_once_and_preserves_completion(tmp_path):
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_export')
        engine, run = attach(store, native, tools, run)
        try:
            await engine.advance(run['id'])
            review = tools.flow.review(run['id'])
            await tools.flow.decide(store.get(run['id']), review['id'], True, '')
            assert await asyncio.to_thread(engine.decision_ready, run['id'], True, schedule=False)
            await engine.kick_many([run['id'], run['id']])
            job = engine.jobs[run['id']]
            await asyncio.wait_for(asyncio.shield(job), 5)
            assert store.get(run['id'])['status'] == 'completed'
            assert store.get(run['id'])['reserved'] == 0
            assert native.reads.count('/solve-runs/501/export') == 1
            assert not native.writes
            with store.read() as db:
                assert db.execute('SELECT COUNT(*) FROM artifacts WHERE run_id=?', (run['id'],)).fetchone()[0] == 1
            await engine.kick_many([run['id']])
            assert engine.jobs[run['id']] is job
            assert native.reads.count('/solve-runs/501/export') == 1
        finally:
            await engine.close()
    asyncio.run(scenario())


def test_http_resume_on_legacy_budget_paused_run_never_enters_provider(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from experiments.agent_assistant.app import create_app
    monkeypatch.setenv('SAWA_TRIAL_OPERATOR_ACCOUNT', 'operator')
    store, _, _, run = shift(tmp_path, 'shift_export')
    app = create_app({}, store.root, managed_client=SimpleNamespace(close=AsyncMock()))
    business = app.state.business
    business.providers.resume = AsyncMock(side_effect=AssertionError('provider resume must not run'))
    business.kick_many = AsyncMock()
    with TestClient(app) as web:
        ident = run['id']
        business.initialize(store.get(ident))
        store.update(ident, status='budget_reached')
        response = web.post(f'/runs/{ident}/resume', headers={'X-Trial-Token': app.state.token})
        assert response.status_code == 200
        assert response.json()['status'] == 'budget_reached'
        business.providers.resume.assert_not_awaited()
        business.kick_many.assert_awaited_once()


def test_http_approval_response_loss_and_exact_retry_do_not_repeat_exports(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from experiments.agent_assistant.app import create_app
    monkeypatch.setenv('SAWA_TRIAL_OPERATOR_ACCOUNT', 'operator')
    store, native, tools, run = shift(tmp_path, 'shift_export')
    engine, run = attach(store, native, tools, run)
    asyncio.run(engine.advance(run['id']))
    review = tools.flow.review(run['id'])
    app = create_app({}, store.root, managed_client=SimpleNamespace(close=AsyncMock()))
    actual = app.state.business
    app.state.tools.sandbox = native
    app.state.tools.authorizations[run['id']] = 'Bearer synthetic'
    wakeups = []
    actual.kick = lambda ident, authorization=None: wakeups.append(ident)
    actual.kick_many = AsyncMock(side_effect=lambda identities, authorization=None: wakeups.extend(identities))
    lost = False
    @app.middleware('http')
    async def disconnect_after_acceptance(request, call_next):
        nonlocal lost
        response = await call_next(request)
        if request.url.path.endswith('/decision') and not lost:
            lost = True
            return JSONResponse({'detail': 'synthetic response delivery loss'}, status_code=503)
        return response
    with TestClient(app) as web:
        web.headers['X-Trial-Token'] = app.state.token
        body = {'review_id': review['id'], 'approve': True, 'message': ''}
        path = '/runs/' + run['id'] + '/decision'
        # A gateway restart retains the review; restore its actionable native phase.
        app.state.store.update(run['id'], status='running')
        assert web.post(path, json=body).status_code == 503
        assert app.state.tools.flow.review(run['id'])['state'] == 'approved'
        asyncio.run(actual.advance(run['id']))
        assert app.state.store.get(run['id'])['status'] == 'completed'
        before = native.reads.count('/solve-runs/501/export')
        response = web.post(path, json=body)
        assert response.status_code == 200 and response.json()['replayed']
        asyncio.run(actual.advance(run['id']))
        assert native.reads.count('/solve-runs/501/export') == before == 1
        assert not native.writes
        detail = web.get('/runs/' + run['id']).json()
        assert detail['business']['state'] == 'completed'
        assert len(detail['artifacts']) == 1
        assert detail['task_review']['decision'] == {'approve': True, 'message': ''}


@pytest.mark.parametrize('task', ['lunch_import', 'lunch_procurement'])
def test_import_and_procurement_use_the_saved_approved_source_for_native_completion(tmp_path, task):
    from experiments.agent_assistant.tests.test_selected_tasks import record
    async def scenario():
        store, native, tools, run = lunch(tmp_path, task)
        engine, run = attach(store, native, tools, run)
        actions = []
        if task == 'lunch_import':
            native.data['/api/school-lunch/menu-executions']=[]
            record(tools, run, 'lunch_import_source', {'source_document_id': 'doc-synthetic'}, {'query': QUERY})
            evidence = [await get(tools, run, 'lunch_get_source_document', {'document_id': 'doc-synthetic'}, QUERY)]
            menus = [{'facility_name': '合成試験校', 'service_date': '2026-11-02', 'name': '合成献立', 'servings': 10, 'version': 1, 'status': 'draft', 'assignees': [], 'ingredients': []}]
            actions = [{'operation': 'lunch_confirm_import', 'parameters': {'query': QUERY, 'body': {'source_document_id': 'doc-synthetic', 'menus': menus}, 'reason': '合成原本の人による承認'}}]
        else:
            native.data['/api/school-lunch/monthly-procurement']['fingerprint'] = 'f' * 64
            evidence = [await get(tools, run, 'lunch_get_procurement', query=QUERY)]
        await tools.flow.submit(run, '原本・登録済み内容を確認してください', evidence, actions)
        review = tools.flow.review(run['id'])
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        engine.checkpoint(run['id'], phase='approval')
        assert await engine.advance(run['id']) is False
        assert store.get(run['id'])['status'] == 'completed'
        if task == 'lunch_import':
            assert sum(path.endswith('/confirm') for path, _ in native.writes) == 1
            assert native.data['/api/school-lunch/menu-executions'][0]['servings'] == 10
        assert not engine.providers.started
    asyncio.run(scenario())


@pytest.mark.parametrize('task', ['hospital_pending_faxes', 'hospital_review_faxes'])
def test_fax_quantity_approvals_drive_confirmation_and_three_outputs_on_server(tmp_path, task):
    from experiments.agent_assistant.tests.test_fax_workflow import Native
    from experiments.agent_assistant.store import Store
    from experiments.agent_assistant.tools import Tools
    async def scenario():
        store = Store(tmp_path / 'ledger')
        store.set_budget(100)
        native = Native(tmp_path / 'native')
        del native.sources['B']
        native.sources['A']['status'] = 'completed'
        items = (await native.request({}, 'hospital', 'GET', '/ingest/pending-faxes')).json()['items']
        targets = [{'key': item['id'], 'label': item['name'], 'data': item} for item in items]
        run, _ = store.create('operator', 'owned-fax-task', '合成FAX処理', ['hospital'], 100, task_id=task, task_inputs={'inputs': {}, 'targets': targets})
        store.update(run['id'], status='running')
        tools = Tools(store, native)
        paths = []
        transport = native.request
        async def request(run, domain, method, path, **kwargs):
            paths.append(path)
            if method == 'GET' and path.startswith('/outputs/'):
                return httpx.Response(200, content=b'synthetic output bytes; not real workbook proof', headers={'content-type': 'application/octet-stream'})
            return await transport(run, domain, method, path, **kwargs)
        native.request = request
        engine, run = attach(store, native, tools, store.get(run['id']))
        await tools.faxes.refresh(run)
        result = await tools.faxes.submit(run, 'A', '合成原本と数量の照合結果')
        await tools.faxes.decide(run, 'A', result['review']['id'], True, '')
        engine.checkpoint(run['id'], phase='approval')
        assert await engine.advance(run['id']) is False
        assert store.get(run['id'])['status'] == 'completed'
        validation = paths.index('/outputs/validate-received-set')
        assert paths[validation + 1:].count('/orders/OA/workflow-v2') == 1
        if task == 'hospital_pending_faxes':
            assert [path.split('/')[-1] for path in native.writes] == ['review-and-save', 'bag-and-confirm']
        else:
            assert sum(path.endswith('/confirm') for path in native.writes) == 1
        with store.read() as db:
            # Original PDF stays in the archive, separately from the three outputs.
            assert db.execute('SELECT COUNT(*) FROM artifacts WHERE run_id=?', (run['id'],)).fetchone()[0] == 4
        completion = [event['payload'] for event in store.events(run['id']) if event['kind'] == 'completion_evidence'][-1]
        assert len(completion['artifact_ids']) == 3
        assert not engine.providers.started
    asyncio.run(scenario())


def test_unknown_native_write_blocks_all_sibling_writes_without_stopping_or_losing_approval(tmp_path):
    async def scenario():
        store, native, tools, run = shift(tmp_path)
        engine, run = attach(store, native, tools, run)
        store.command(run['id'], 'unknown-solve', {'name': 'shift_solve', 'arguments': {'parameters': {'body': {'target_month': '2026-11'}}}})
        with pytest.raises(Conflict, match='未確定'):
            await engine.call(run, 'shift_preflight', {'parameters': {'body': {'target_month': '2026-11'}, 'reason': '合成検証'}}, 'sibling')
        assert not native.writes
        assert store.get(run['id'])['status'] == 'running'
        assert not any(event['kind'] == 'rollback' for event in store.events(run['id']))
    asyncio.run(scenario())


@pytest.mark.parametrize('proof', ['missing', 'wrong_hash', 'cancelled_generation'])
def test_recovery_never_replays_a_write_without_its_matching_response(tmp_path, proof):
    import hashlib
    import json
    from experiments.agent_assistant.native_recovery import reconcile
    async def scenario():
        store, native, tools, run = shift(tmp_path)
        engine, run = attach(store, native, tools, run)
        request = {'name': 'shift_confirm', 'arguments': {'parameters': {'ids': {'run_id': 501}}}}
        store.command(run['id'], 'uncertain-confirm', request)
        if proof != 'missing':
            store.event(run['id'], 'native_response_receipt', {'command_id': 'uncertain-confirm', 'generation': run['generation'],
                'name': 'shift_confirm', 'request_sha256': 'wrong' if proof == 'wrong_hash' else hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                'parameters': {'ids': {'run_id': 501}}, 'status': 200, 'data': {'confirmed': True, 'solve_run_id': 501}})
        if proof == 'cancelled_generation':
            store.fence(run['id'])
        with pytest.raises(Conflict, match='保存応答が未確定'):
            await reconcile(engine, store.get(run['id']))
        assert not native.writes
        assert store.get(run['id'])['status'] != 'completed'
    asyncio.run(scenario())


def test_layout_reply_during_question_publication_keeps_selected_revision(tmp_path):
    from experiments.agent_assistant.conversation import pending_question

    async def scenario():
        store, native, tools, run = lunch(tmp_path, 'lunch_daily_bundle')
        context = run['task_inputs']
        context['inputs'].pop('layout_id')
        context['inputs'].pop('layout_version')
        context['inputs']['layout_choices'] = [{'id': 2, 'version': 3, 'name': '旧図面'},
                                               {'id': 17, 'version': 2, 'name': '合成図面'}]
        store.update(run['id'], task_inputs=context)
        engine, run = attach(store, native, tools, store.get(run['id']))
        with pytest.raises(Conflict, match='まだ照合'):
            engine.answer_layout(run, '合成図面', 'business:layout:0:0', '合成図面', schedule=False)
        call = engine.call

        async def answer_immediately(*args):
            result = await call(*args)
            question = pending_question(store.events(run['id']))
            assert engine.answer_layout(store.get(run['id']), '合成図面', question['question_id'], '合成図面', schedule=False)
            return result

        engine.call = answer_immediately
        await engine.choose_layout(run)
        result = store.get(run['id'])
        assert result['status'] == 'preparing'
        assert result['task_inputs']['business_workflow']['phase'] == 'preparing'
        assert result['task_inputs']['inputs']['layout_id'] == 17
        assert result['task_inputs']['inputs']['layout_version'] == 2
        assert tools.flow.choose_layout(result, 17)['layout']['version'] == 2
        with pytest.raises(Conflict, match='図面候補'):
            tools.flow.choose_layout(result, 2)

    asyncio.run(scenario())


@pytest.mark.parametrize('binding', ['matching', 'unrelated', 'changed'])
def test_restore_answer_from_original_layout_question_only(tmp_path, binding):
    store, native, tools, run = lunch(tmp_path, 'lunch_daily_bundle')
    context = run['task_inputs']
    context['inputs'].pop('layout_id')
    context['inputs'].pop('layout_version')
    context['inputs']['layout_choices'] = [{'id': 17, 'version': 3 if binding == 'changed' else 2, 'name': '合成図面'}]
    store.update(run['id'], task_inputs=context, status='reconciliation_required')
    engine, run = attach(store, native, tools, store.get(run['id']))
    store.event(run['id'], 'business_layout_question', {'command_id': 'business:layout:0:0',
        'choices': [{'layout_id': 17, 'layout_version': 2, 'label': '合成図面'}]})
    response = {'question_id': 'other' if binding == 'unrelated' else 'business:layout:0:0', 'message': '合成図面', 'option': '合成図面'}
    store.event(run['id'], 'operator_reply', response)
    if binding == 'changed':
        with pytest.raises(Conflict, match='選択肢の版'):
            engine.recover_layout_answer(run)
    else:
        engine.recover_layout_answer(run)
        engine.recover_layout_answer(run)
    saved = store.get(run['id'])
    assert saved['status'] == 'reconciliation_required'
    assert saved['task_inputs']['inputs'].get('layout_id') == (17 if binding == 'matching' else None)
    assert [x['payload'] for x in store.events(run['id'], kinds=('operator_reply',))] == [response]
    assert len(store.events(run['id'], kinds=('business_layout_recovered',))) == (1 if binding == 'matching' else 0)
    assert not native.writes


def test_missing_daily_review_does_not_leave_an_executing_mcp_wait(tmp_path):
    from experiments.agent_assistant.mcp_server import build_mcp, call_local

    async def scenario():
        store, native, tools, run = lunch(tmp_path, 'lunch_daily_bundle')
        engine, run = attach(store, native, tools, run)
        server = build_mcp(tools)
        result = await call_local(server, tools, run['id'], run['generation'], 'wait_for_task_decision', {}, 'premature-wait')
        assert result['ok'] is False and 'prepare_lunch_daily_review' in result['next_step']
        assert await call_local(server, tools, run['id'], run['generation'], 'wait_for_task_decision', {}, 'premature-wait') == result
        assert tools.flow.commands(run['id'])[-1]['result'] == result
        assert tools.flow.review(run['id']) is None
        assert not native.writes

    asyncio.run(scenario())


def test_more_than_eight_layouts_remain_selectable_without_internal_ids(tmp_path):
    from experiments.agent_assistant.conversation import pending_question
    async def scenario():
        store, native, tools, run = lunch(tmp_path, 'lunch_daily_bundle')
        context = run['task_inputs']
        context['inputs'].pop('layout_id')
        context['inputs'].pop('layout_version')
        context['inputs']['layout_choices'] = [{'id': i, 'version': 3, 'name': '調理室図面' + str(i)} for i in range(1, 10)]
        store.update(run['id'], task_inputs=context)
        engine, run = attach(store, native, tools, store.get(run['id']))
        engine.kick = lambda *args: None
        engine.kick_many = AsyncMock()
        assert await engine.choose_layout(run)
        question = pending_question(store.events(run['id']))
        assert len(question['options']) == 8
        engine.answer_layout(store.get(run['id']), 'ほかの図面を見る', question['question_id'], 'ほかの図面を見る')
        engine.activate(store.get(run['id']))
        assert await engine.choose_layout(store.get(run['id']))
        question = pending_question(store.events(run['id']))
        assert '調理室図面9' in question['options']
        engine.answer_layout(store.get(run['id']), '調理室図面9', question['question_id'], '調理室図面9')
        assert store.get(run['id'])['task_inputs']['inputs']['layout_id'] == 9
        assert store.get(run['id'])['task_inputs']['inputs']['layout_version'] == 3
        assert not native.writes
    asyncio.run(scenario())


def test_a_late_controller_cannot_resurrect_an_administrator_cancelled_generation(tmp_path):
    store, native, tools, run = shift(tmp_path)
    engine, run = attach(store, native, tools, run)
    store.fence(run['id'])
    with pytest.raises(Conflict, match='遅延'):
        engine.activate(run)
    assert store.get(run['id'])['status'] == 'stopping'
    projection = engine.projection(store.get(run['id']), {'state': 'awaiting_approval'})
    assert projection['state'] == 'archived' and projection['next_action'] == 'none'


def test_transient_outage_does_not_exhaust_automatic_business_reconciliation(tmp_path, monkeypatch):
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_export')
        engine, run = attach(store, native, tools, run)
        original = native.request
        reads = 0
        async def unavailable(*args, **kwargs):
            nonlocal reads
            reads += 1
            if reads <= 5:
                raise httpx.ConnectError('synthetic native API restart')
            return await original(*args, **kwargs)
        native.request = unavailable
        async def elapsed(_):
            engine.checkpoint(run['id'], next_attempt=0)
        monkeypatch.setattr('experiments.agent_assistant.business_workflow.asyncio.sleep', elapsed)
        await engine.drive(run['id'])
        review = tools.flow.review(run['id'])
        assert reads > 5 and review['state'] == 'awaiting_approval'
        assert engine.projection(store.get(run['id']), review)['next_action'] == 'approve'
        assert not native.writes and not engine.providers.started
        await tools.flow.decide(store.get(run['id']), review['id'], True, '')
        await engine.drive(run['id'])
        assert store.get(run['id'])['status'] == 'completed'
    asyncio.run(scenario())


def test_internal_ids_and_recovery_are_never_presented_as_operator_questions(tmp_path):
    async def scenario():
        store, native, tools, run = lunch(tmp_path, 'lunch_daily_bundle')
        engine, run = attach(store, native, tools, run)
        result = await tools.execute(run['id'], 0, 'ask_operator', {'question': 'draft_idを選んで停止を再確認してください', 'options': ['再開']}, 'bad-question')
        assert result.get('error')
        assert store.get(run['id'])['status'] == 'running'
        assert not any(event['kind'] == 'tool_result' and event['payload'].get('result', {}).get('question') for event in store.events(run['id']))
    asyncio.run(scenario())


@pytest.mark.parametrize('task,expected', [('shift_check','検査結果'), ('shift_export','Excel'), ('hospital_outputs','製造集計')])
def test_review_and_export_guidance_does_not_promise_unrelated_writes(task, expected):
    engine = object.__new__(BusinessWorkflow)
    run = dict(task_id=task, status='running', task_inputs={'business_workflow': {'phase':'review','version':1}})
    view = engine.projection(run, {'state':'awaiting_approval'})
    assert expected in view['message'] and '保存・帳票作成' not in view['message']
    run['task_inputs']['business_workflow']['phase'] = 'saving'
    assert '保存' not in engine.projection(run)['title']
    run['status'] = 'completed'
    assert expected in engine.projection(run)['message']


@pytest.mark.parametrize('status', ['reconciliation_required', 'budget_reached', 'failed'])
def test_input_receipt_requires_a_persisted_operator_event(tmp_path, status):
    store, native, tools, run = shift(tmp_path)
    engine, run = attach(store, native, tools, run)
    run['status'] = status
    store.event(run['id'], 'fax_preparation', {'items': []})
    initial = engine.projection(run, detail=True)
    assert '保存しました' not in initial['message']
    assert '保存されています' not in initial['message'] and '保持されています' not in initial['message']
    assert '保存した' not in initial['title']
    assert {'failed': '管理者', 'reconciliation_required': '再送せず', 'budget_reached': '上限'}[status] in (
        initial['title'] + initial['message'])
    for kind, payload, label in (
        ('operator_reply', {'message': '回答'}, '質問への回答'),
        ('task_decision', {'approve': True}, '承認の記録'),
        ('fax_decision', {'approve': False}, '訂正依頼'),
    ):
        store.event(run['id'], kind, payload)
        store.event(run['id'], 'business_support', {})
        assert engine.projection(run, detail=True)['message'] == label + 'を保存しました。' + initial['message']
        assert engine.projection(run)['message'] == initial['message']


def test_exhausted_support_does_not_ask_operator_to_wait(tmp_path):
    store, native, tools, run = shift(tmp_path)
    engine, run = attach(store, native, tools, run)
    run['task_inputs']['business_workflow'].update(phase='support', attempts=4, retryable=False)
    assert '管理者' in engine.projection(run, detail=True)['message']
    run['task_inputs']['business_workflow']['retryable'] = True
    assert 'お待ちください' in engine.projection(run, detail=True)['message']


@pytest.mark.parametrize('kind,payload', [
    ('tool_result', {'result': {'question': '次の質問', 'command_id': 'next'}}),
    ('fax_review', {'fax_id': 'next', 'review_id': 'new'}),
    ('task_review', {'review_id': 'new'}),
])
def test_new_prompt_supersedes_an_earlier_receipt(tmp_path, kind, payload):
    store, native, tools, run = shift(tmp_path)
    engine, run = attach(store, native, tools, run)
    run['status'] = 'reconciliation_required'
    store.event(run['id'], 'operator_reply', {'message': '前回の回答'})
    assert '回答を保存しました' in engine.projection(run, detail=True)['message']
    store.event(run['id'], kind, payload)
    assert '保存しました' not in engine.projection(run, detail=True)['message']


@pytest.mark.parametrize('callback', [True, False])
def test_shift_review_correction_consumed_once_across_restart(tmp_path, callback):
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_wishes')
        engine, run = attach(store, native, tools, run)
        ident = run['id']
        engine.checkpoint(ident, phase='approval')
        review = {'id': 'first', 'state': 'needs_correction',
                  'decision': {'approve': False, 'message': '休日数を2日にする'}}
        tools.flow.save_review(ident, review)
        if callback:
            assert engine.decision_ready(ident, False, review_id='first', schedule=False)
        else:
            engine.kick_many = AsyncMock()
            assert await engine.advance(ident)
        engine.shift_questions.advance = AsyncMock(return_value=True)
        assert await engine.advance(ident)
        engine.shift_questions.advance.assert_awaited_once()
        resumed = BusinessWorkflow(store, tools, NoModel())
        assert not resumed.decision_ready(ident, False, review_id='first', schedule=False)
        assert resumed.state(ident)['phase'] == 'preparing'
        resumed.prepare_selected = AsyncMock(return_value={})
        assert not await resumed.advance(ident)
        resumed.prepare_selected.assert_awaited_once()
        assert resumed.state(ident)['epoch'] == 1
        tools.flow.save_review(ident, dict(review, id='second'))
        assert not resumed.decision_ready(ident, False, review_id='first', schedule=False)
        assert resumed.decision_ready(ident, False, review_id='second', schedule=False)
        assert resumed.state(ident)['epoch'] == 2
        assert [e['payload']['question_id'] for e in store.events(ident, kinds=('business_shift_answer',))] == [
            'review:first', 'review:second']
    asyncio.run(scenario())


@pytest.mark.parametrize('pending', [True, False])
def test_reply_during_question_poll_preserves_new_phase(tmp_path, monkeypatch, pending):
    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_wishes')
        engine, run = attach(store, native, tools, run)
        ident = run['id']
        engine.checkpoint(ident, phase='question')
        engine.set_status(run, 'waiting_input')

        def concurrent_reply(key):
            engine.checkpoint(key, phase='shift_adjustment', epoch=1)
            engine.set_status(run, 'preparing')
            return {'question_id': 'previous'} if pending else None

        monkeypatch.setattr(store, 'pending_question', concurrent_reply)
        assert await engine.advance(ident)
        assert engine.state(ident)['phase'] == 'shift_adjustment'
        assert store.get(ident)['status'] == 'preparing'
    asyncio.run(scenario())


def test_reply_after_missing_input_detection_wins_over_support(tmp_path):
    from experiments.agent_assistant.business_workflow import MissingInput

    async def scenario():
        store, native, tools, run = shift(tmp_path, 'shift_wishes')
        engine, run = attach(store, native, tools, run)
        ident = run['id']
        engine.checkpoint(ident, phase='shift_adjustment', epoch=1)
        engine.advance = AsyncMock(side_effect=[MissingInput(0), False])
        await engine.drive(ident)
        assert engine.advance.await_count == 2
        assert engine.state(ident)['phase'] == 'shift_adjustment'
        assert not store.events(ident, kinds=('business_support',))
    asyncio.run(scenario())


def test_fax_support_shows_only_current_operator_details(tmp_path):
    store, native, tools, run = shift(tmp_path)
    engine, run = attach(store, native, tools, run)
    run.update(task_id='hospital_pending_faxes', domains=['hospital'])
    run['task_inputs']['business_workflow'].update(phase='support', attempts=4, retryable=False)
    line = dict(date='2026-11-29', daypart='夕', menu_name='小松菜', is_garnish=True,
                unresolved_fields=['qty_per_serving', 'unit_type'])
    store.event(run['id'], 'fax_completion_blocked', {'items': [
        {'order_id':'A', 'menu_amount_resolution':{'affected_lines':[line, line]}},
        {'order_id':'B', 'quantity_review':{'cell_issues':[{'row_index':0,'label':'変更①'}]}},
        {'order_id':'C', 'operation':'hospital_bag_order','validation':{'detail':'internal failure'}}]})
    store.event(run['id'], 'business_support', {'class':'BusinessInputRequired'})
    result = engine.projection(run, detail=True)
    assert result['issues'] == [
        {'kind':'garnish','target':'A / 2026-11-29 / 夕 / 小松菜','reason':'1人前数量・単位'},
        {'kind':'quantity','target':'B / 1行目 / 変更①','reason':'数量が未確定です'},
        {'kind':'validation','target':'C','reason':'袋詰めで入力内容を確認できませんでした'}]
    assert 'issues' not in engine.projection(run)
    store.event(run['id'], 'business_support', {'class':'Conflict','message':'承認後にFAXの正本または版が変わりました'})
    projected = engine.projection(run, detail=True)
    assert 'issues' not in projected and '最新の注文' in projected['message']
    run['status']='completed'
    assert 'issues' not in engine.projection(run, detail=True)
