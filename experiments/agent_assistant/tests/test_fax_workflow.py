"""Synthetic task orchestration. No real PDF binding, OCR or provider calls."""
import asyncio
from copy import deepcopy
import hashlib
import json

import httpx
import pytest

from experiments.agent_assistant.store import Store, Conflict
from experiments.agent_assistant.tools import Tools, Arguments


class Native:
    def __init__(self, root):
        self.root = root
        self.pdf = b'synthetic document bytes; never sent to OCR'
        self.sources = {}
        self.wfs = {}
        self.sheets = {}
        self.legacy_sheets = {}
        self.saved = set()
        self.writes = []
        for fax_id in ('A', 'B'):
            order_id = 'O'+fax_id
            self.sources[fax_id] = dict(id=fax_id, content_sha256=hashlib.sha256(self.pdf).hexdigest(), facility_hint='F'+fax_id,
                week_hint='2026-10-19', status='processing', current_order_id=order_id, current_document_id='D'+fax_id, skip_ocr=False)
            self.wfs[order_id] = dict(order_id=order_id, revision=1, state='sheet_review', selected_ocr_result_id='E'+fax_id,
                saved_sheet_id=None, confirmed_snapshot_id='synthetic-snapshot-'+order_id, facility_id='F'+fax_id, week_start='2026-10-19', template_version_id='T1')
            self.sheets[order_id] = dict(header=['品名', '数量'], fields=['menu', 'qty.regular_x'], rows=[['牛乳', 0]])

    def path(self, run_id):
        self.root.mkdir(exist_ok=True)
        return self.root

    def local_jobs(self, run):
        return []

    async def request(self, run, domain, method, path, **kwargs):
        if path == '/outputs/validate-received-set':
            checks = {}
            for kind, file in kwargs['files'].items():
                single = await self.request(run, domain, method, '/outputs/validate-received',
                    body={**kwargs['body'], 'kind': kind}, files={'artifact_file': file})
                if not single.is_success:
                    return single
                checks[kind] = single.json()
            return httpx.Response(200, json=checks)
        if path == '/outputs/validate-received':
            body=kwargs['body'];wf=self.wfs[body['order_id']]
            return httpx.Response(200,json={'valid':True,**body,'sha256':hashlib.sha256(kwargs['files']['artifact_file'][1]).hexdigest(),'revision':wf['revision'],'confirmed_snapshot_id':wf['confirmed_snapshot_id']})
        if path == '/ingest/pending-faxes':
            items = [dict(id=s['id'], name=s['id']+'.pdf', facility_id=s['facility_hint'], facility=s['facility_hint'], week=s['week_hint'],
                status=s['status'], sha256=s['content_sha256'], order_id=s['current_order_id'], document_id=s['current_document_id'], skip_ocr=False) for s in self.sources.values()]
            return httpx.Response(200, json={'items': items, 'total': len(items)})
        if path.startswith('/ingest/uploads/'):
            return httpx.Response(200, json=self.sources[path.rsplit('/', 1)[-1]])
        order_id = path.split('/')[2]
        wf = self.wfs[order_id]
        if path.endswith('/sheet/pre-save-status'):
            return httpx.Response(200, json={'workflow': wf, 'materialization': {
                'quantity_ready': True, 'cell_issues': []}})
        if method != 'GET' and not path.endswith('/sheet-source'):
            self.writes.append(path)
            if kwargs.get('revision') != wf['revision']:
                return httpx.Response(409, json={'error': 'revision'})
            if path.endswith(('/sheet', '/sheet/review-and-save')):
                self.sheets[order_id] = deepcopy(kwargs['body']['sheet'])
                self.saved.add(order_id)
                wf['saved_sheet_id'] = 'S'+order_id
            if path.endswith(('/confirm', '/bag-and-confirm')):
                wf['state'] = 'confirmed'
            wf['revision'] += 3 if path.endswith('/review-and-save') else 1
            return httpx.Response(200, json={'workflow': wf})
        if path.endswith('/document'):
            return httpx.Response(200, content=self.pdf, headers={'content-type': 'application/pdf'})
        if path.endswith('/sheet-source'):
            payload = {'selected_ocr_result_id': wf['selected_ocr_result_id'], 'sheet': self.sheets[order_id]}
            if (kwargs.get('params') or {}).get('include_legacy_quantity_basis') == 'true':
                payload['legacy_quantity_basis'] = self.legacy_sheets.get(order_id)
            return httpx.Response(200, json=payload)
        if path.endswith('/sheet'):
            assert order_id in self.saved
            return httpx.Response(200, json={'saved_sheet_id': wf['saved_sheet_id'], 'source_ocr_result_id': wf['selected_ocr_result_id'], 'sheet': self.sheets[order_id]})
        return httpx.Response(200, json=wf)


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path/'ledger')
    store.set_budget(100)
    run, _ = store.create('user', 'fax-batch-key', '未処理FAXを処理する', ['hospital'], 100, task_id='hospital_pending_faxes')
    store.update(run['id'], status='running')
    native = Native(tmp_path/'artifacts-root')
    tools = Tools(store, native)
    return store, native, tools, store.get(run['id'])


def test_ready_fax_and_approval_do_not_block_other_ocr(setup):
    async def scenario():
        store, native, tools, run = setup
        native.sources['B']['status'] = 'completed'
        queue = await tools.faxes.refresh(run)
        assert [x['state'] for x in queue['items']] == ['processing', 'ready']
        review = (await tools.faxes.submit(run, 'B', '合成試験：原本とシートの照合結果'))['review']
        assert store.get(run['id'])['status'] == 'running'
        waiter = asyncio.create_task(tools.execute(run['id'], 0, 'wait_for_fax_work', {}, 'wait-1'))
        from experiments.agent_assistant.tests.wait_notifications import registered
        await registered(waiter)
        assert not waiter.done()
        async with tools.lock(run['id']):
            await tools.faxes.decide(run, 'B', review['id'], True, '')
        result = await asyncio.wait_for(waiter, 2)
        assert result['items'][0]['state'] == 'processing'
        assert result['items'][1]['state'] == 'approved'
        native.sources['A']['status'] = 'completed'
        assert (await tools.faxes.refresh(run))['items'][0]['state'] == 'ready'
    asyncio.run(scenario())


@pytest.mark.parametrize('approve',[True,False])
def test_refresh_cannot_overwrite_a_concurrent_human_decision(setup,approve):
    async def scenario():
        store,native,tools,run=setup
        native.sources['A']['status']='completed'
        await tools.faxes.refresh(run)
        review=(await tools.faxes.submit(run,'A','合成原本照合'))['review']
        entered=asyncio.Event();release=asyncio.Event();request=native.request;held=False
        async def delayed(*args,**kwargs):
            nonlocal held
            if args[3]=='/orders/OA/workflow-v2' and not held:
                held=True;entered.set();await release.wait()
            return await request(*args,**kwargs)
        native.request=delayed
        refresh=asyncio.create_task(tools.faxes.refresh(run))
        await asyncio.wait_for(entered.wait(),1)
        await tools.faxes.decide(run,'A',review['id'],approve,'承認' if approve else '数量を再確認してください')
        before=deepcopy(tools.faxes.items(run['id'])[0]);release.set()
        await refresh
        after=tools.faxes.items(run['id'])[0]
        assert after['state']==('approved' if approve else 'needs_correction')
        assert after['decision']==before['decision'] and after['review']==before['review']
    asyncio.run(scenario())


def test_no_self_approval_outside_scope_or_changed_quantity(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        args = Arguments(ids={'order_id': 'OA'}, body={}, expected_revision=1, reason='合成試験')
        with pytest.raises(Conflict, match='利用者承認'):
            await tools.native(run, 'hospital_confirm_order', args)
        with pytest.raises(Conflict, match='対象外'):
            await tools.native(run, 'hospital_confirm_order', args.model_copy(update={'ids': {'order_id': 'foreign'}}))
        review = (await tools.faxes.submit(run, 'A', '確認結果'))['review']
        await tools.faxes.decide(run, 'A', review['id'], True, '')
        wrong_sheet = deepcopy(review['sheet']); wrong_sheet['rows'][0][1] = 99
        with pytest.raises(Conflict, match='変更内容'):
            await tools.native(run, 'hospital_review_sheet', args.model_copy(update={'body': {'sheet': wrong_sheet}}))
        native.wfs['OA']['revision'] += 1
        with pytest.raises(Conflict, match='版が変わり'):
            await tools.native(run, 'hospital_confirm_order', args)
        assert not native.writes
    asyncio.run(scenario())


@pytest.mark.parametrize("saved", [False, True])
def test_human_approves_proposal_then_exact_save_and_confirm(setup, saved):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        if saved:
            native.saved.add('OA'); native.wfs['OA']['saved_sheet_id'] = 'existing-draft'
        proposal = deepcopy(native.sheets['OA']); proposal['rows'][0][1] = 4
        review = (await tools.faxes.submit(run, 'A', '数量の訂正案', proposal))['review']
        assert review['sheet']['rows'][0][1] == 4
        await tools.faxes.decide(run, 'A', review['id'], True, '')
        # Exact same human request is safe to replay, even as native revisions advance.
        assert (await tools.faxes.decide(run, 'A', review['id'], True, ''))['replayed']
        for name, revision, body in [('hospital_review_sheet', 1, {'sheet': proposal}), ('hospital_save_sheet', 2, {'sheet': proposal}), ('hospital_bag_order', 3, {}), ('hospital_confirm_order', 4, {})]:
            result = await tools.native(run, name, Arguments(ids={'order_id': 'OA'}, expected_revision=revision, body=body, reason='承認された合成データ'))
            assert result['ok']
        assert native.sheets['OA']['rows'][0][1] == 4
        assert (await tools.faxes.refresh(run))['items'][0]['state'] == 'completed'
        with pytest.raises(Conflict, match='確定実行|未確定|帳票'):
            tools.faxes.finish_gate(run['id'], [])
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['revision', 'source', 'ocr', 'quantity_without_revision'])
def test_stale_review_cannot_be_approved(setup, change):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        review = (await tools.faxes.submit(run, 'A', '確認結果'))['review']
        if change == 'revision': native.wfs['OA']['revision'] += 1
        if change == 'source': native.sources['A']['content_sha256'] = 'changed'
        if change == 'ocr': native.wfs['OA']['selected_ocr_result_id'] = 'other'
        if change == 'quantity_without_revision': native.sheets['OA']['rows'][0][1] = 77
        with pytest.raises(Conflict):
            await tools.faxes.decide(run, 'A', review['id'], True, '')
    asyncio.run(scenario())


def test_queue_is_captured_once_and_stop_wait_does_not_lock(setup):
    async def scenario():
        store, native, tools, run = setup
        await tools.faxes.refresh(run)
        native.sources['C'] = {**native.sources['A'], 'id': 'C'}
        assert len((await tools.faxes.refresh(run))['items']) == 2
        waiter = asyncio.create_task(tools.execute(run['id'], 0, 'wait_for_fax_work', {}, 'wait-stop'))
        from experiments.agent_assistant.tests.wait_notifications import registered
        await registered(waiter)
        store.fence(run['id'])
        async with tools.lock(run['id']):
            pass
        with pytest.raises(Conflict, match='停止'):
            await asyncio.wait_for(waiter, 2)
    asyncio.run(scenario())


def test_task_api_owns_instruction_and_rejects_prompt_override(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from experiments.agent_assistant.app import create_app
    class Client:
        async def close(self): pass
    app = create_app({}, tmp_path/'web', managed_client=Client())
    app.state.store.set_budget(100)
    monkeypatch.setattr(app.state.sandbox, 'prepare', lambda run: None)
    started = []
    async def start(identities, authorization=None):
        started.extend(app.state.store.get(ident) for ident in identities)
    monkeypatch.setattr(app.state.business, 'kick_many', start)
    with TestClient(app) as web:
        web.get('/')
        tasks = web.get('/tasks').json()
        assert tasks[0]['id'] == 'hospital_pending_faxes' and 'instruction' not in tasks[0]
        response = web.post('/runs', json={'request_key': 'selected-task-key', 'task_id': tasks[0]['id'], 'cap_cents': 50})
        assert response.status_code == 201
        assert started[0]['instruction'] == '未処理FAXを処理する'
        assert started[0]['domains'] == ['hospital'] and started[0]['task_id'] == tasks[0]['id']
        rejected = web.post('/runs', json={'request_key': 'override-task-key', 'task_id': tasks[0]['id'], 'instruction': 'overwrite', 'cap_cents': 50})
        assert rejected.status_code == 422
        unknown = web.post('/runs', json={'request_key': 'unknown-task-key', 'task_id': 'unknown', 'cap_cents': 50})
        assert unknown.status_code == 422


def test_rejected_fax_returns_for_correction_and_requires_new_approval(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '確認結果'))['review']
        await tools.faxes.decide(run, 'A', first['id'], False, '数量を原本と再照合してください')
        queue = await tools.faxes.refresh(run)
        assert queue['items'][0]['state'] == 'needs_correction'
        assert queue['items'][0]['decision']['message'] == '数量を原本と再照合してください'
        second = (await tools.faxes.submit(run, 'A', '再照合した結果'))['review']
        assert second['id'] != first['id']
        with pytest.raises(Conflict, match='古く'):
            await tools.faxes.decide(run, 'A', first['id'], True, '')
        assert (await tools.faxes.refresh(run))['items'][0]['state'] == 'awaiting_approval'
    asyncio.run(scenario())


@pytest.mark.parametrize('value', ['18', '', '要確認', '△'])
def test_sparse_correction_preserves_other_cells_and_native_sheet(value):
    from experiments.agent_assistant.fax_workflow import apply_cell_edits
    sheet = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x', 'remarks'],
             'rows': [['01/08', '昼', '白菜', '20', ''], ['01/09', '昼', '白菜', '', '保持']],
             'target_cell_map': {'D1': 'quantity'}}
    original = deepcopy(sheet)
    proposed = apply_cell_edits(sheet, [{'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': value}])
    assert sheet == original
    expected = deepcopy(original); expected['rows'][0][3] = value
    assert proposed == expected


def test_sparse_correction_is_grounded_preserved_and_requires_new_approval(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        native.sheets['OA'] = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x', 'qty.unknown_x'],
                               'rows': [['01/08', '昼', '白菜', '20', ''], ['01/09', '昼', '白菜', '', '']],
                               'source_metadata': {'keep': True}}
        original = deepcopy(native.sheets['OA'])
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '原本確認'))['review']
        await tools.faxes.decide(run, 'A', first['id'], False, '白菜18食')
        edits = [{'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': '18'}]
        result = await tools.execute(run['id'], run['generation'], 'request_fax_approval', {'fax_id': 'A', 'summary': '説明だけでは信用しない', 'cell_edits': edits}, 'correct-cell')
        assert result['ok'], result
        review = tools.faxes.item(run['id'], 'A')['review']
        assert review['sheet']['rows'][0][3] == '18'
        assert "'20' → '18'" in review['summary']
        assert '説明だけでは信用しない' not in review['summary']
        assert native.sheets['OA'] == original and not native.writes
        assert (await tools.faxes.submit(run, 'A', '再提出'))['review']['id'] == review['id']
        with pytest.raises(Conflict, match='古く'):
            await tools.faxes.decide(run, 'A', first['id'], True, '')
        await tools.faxes.decide(run, 'A', review['id'], True, '')
        with pytest.raises(Conflict, match='回答済み'):
            await tools.faxes.submit(run, 'A', '変更', cell_edits=[{**edits[0], 'value': '19'}])
        assert native.sheets['OA'] == original
    asyncio.run(scenario())


def test_blank_confirmation_is_operator_only_and_preserves_evidence(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        entry = dict(row_index=0, col_index=3, field='qty.regular_x', raw_text='-', confirmed_blank=False)
        native.sheets['OA'] = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'],
                               'rows': [['01/08', '昼', '白菜', '']], 'quantity_ocr_review': [entry]}
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '照合'))['review']
        edit = dict(date_mmdd='01/08', daypart='昼', menu='白菜', field='qty.regular_x', value='', confirm_blank='true')
        with pytest.raises(Conflict, match='空欄'):
            await tools.faxes.decide(run, 'A', first['id'], True, '')
        with pytest.raises(ValueError):
            await tools.faxes.submit(run, 'A', '自動', cell_edits=[edit])
        with pytest.raises(Conflict, match='空欄'):
            await tools.faxes.submit(run, 'A', '不一致', cell_edits=[{**edit,'value':'0'}], operator_review_id=first['id'])
        updated = (await tools.faxes.submit(run, 'A', '原本確認', cell_edits=[edit], operator_review_id=first['id']))['review']
        assert updated['sheet']['quantity_ocr_review'] == [{**entry, 'confirmed_blank': True}]
        assert updated['sheet']['rows'][0][3] == '' and not entry['confirmed_blank']
        assert updated['id'] != first['id']
        await tools.faxes.decide(run, 'A', updated['id'], True, '')
    asyncio.run(scenario())


def test_operator_correction_updates_review_only_and_cannot_be_overwritten(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        native.sheets['OA'] = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'],
                               'rows': [['01/08', '昼', '白菜', '20']]}
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '照合'))['review']
        edits = [{'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': ''}]
        updated = (await tools.faxes.submit(run, 'A', '利用者訂正', cell_edits=edits,
                                           operator_review_id=first['id']))['review']
        assert updated['id'] != first['id'] and updated['sheet']['rows'][0][3] == ''
        assert tools.faxes.item(run['id'], 'A')['state'] == 'awaiting_approval'
        assert native.sheets['OA']['rows'][0][3] == '20' and not native.writes
        with pytest.raises(Conflict, match='古く'):
            await tools.faxes.decide(run, 'A', first['id'], True, '')
        with pytest.raises(Conflict, match='上書き'):
            await tools.faxes.submit(run, 'A', 'モデル訂正', cell_edits=[{**edits[0], 'value': '30'}])
        await tools.faxes.decide(run, 'A', updated['id'], True, '')
        with pytest.raises(Conflict, match='古く'):
            await tools.faxes.submit(run, 'A', '承認後訂正', cell_edits=edits, operator_review_id=updated['id'])
    asyncio.run(scenario())


@pytest.mark.parametrize('restore_source', [False, True])
def test_budget_pause_allows_operator_to_correct_rejected_fax_preserving_other_approval(setup, restore_source):
    async def scenario():
        store, native, tools, run = setup
        ident = run['id']
        store.update(ident, task_inputs={'business_workflow': {'version': 1, 'phase': 'approval'}})
        run = store.get(ident)
        for fax_id in ('A', 'B'):
            native.sources[fax_id]['status'] = 'completed'
            native.sheets['O'+fax_id] = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'],
                                          'rows': [['01/08', '昼', '白菜', '20']]}
        await tools.faxes.refresh(run)
        changed = deepcopy(native.sheets['OA'])
        changed['rows'][0][3] = '21'
        first = (await tools.faxes.submit(run, 'A', '確認案', sheet=changed))['review']
        second = (await tools.faxes.submit(run, 'B', '確認案'))['review']
        await tools.faxes.decide(run, 'A', first['id'], False, '原本の数量を訂正')
        await tools.faxes.decide(run, 'B', second['id'], True, '')
        before = tools.faxes.item(ident, 'B')
        store.update(ident, status='budget_reached')
        paused = store.get(ident)
        edit = {'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': '18'}
        updated = (await tools.faxes.submit(paused, 'A', '利用者訂正', cell_edits=None if restore_source else [edit],
                                           operator_review_id=first['id'], restore_source=restore_source))['review']
        assert tools.faxes.item(ident, 'A')['state'] == 'awaiting_approval'
        assert updated['sheet']['rows'][0][3] == ('20' if restore_source else '18')
        assert tools.faxes.item(ident, 'B') == before
        assert store.events(ident, kinds=('fax_operator_correction',))[0]['payload']['previous_decision']['message'] == '原本の数量を訂正'
        assert store.get(ident)['status'] == 'budget_reached'
        await tools.faxes.decide(paused, 'A', updated['id'], True, '')
        assert tools.faxes.item(ident, 'A')['state'] == 'approved'
        assert not native.writes
    asyncio.run(scenario())


@pytest.mark.parametrize('change', [None, 'legacy_content', 'evidence', 'saved', 'revision', 'late_content', 'late_revision'])
def test_quantity_projection_change_requires_exact_legacy_and_current_basis(setup, change):
    async def scenario():
        store, native, tools, run = setup
        ident = run['id']
        store.update(ident, task_inputs={'business_workflow': {'version': 1, 'phase': 'approval'}})
        run = store.get(ident)
        for fax_id, value in [('A', '台'), ('B', '20')]:
            native.sources[fax_id]['status'] = 'completed'
            native.sheets['O'+fax_id] = {
                'header': ['日付', '食事', '献立', '数量'],
                'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'],
                'rows': [['01/08', '昼', '白菜', value]]}
        await tools.faxes.refresh(run)
        suggested = deepcopy(native.sheets['OA'])
        suggested['rows'][0][3] = '39'
        old = (await tools.faxes.submit(run, 'A', '旧確認案', sheet=suggested))['review']
        other = (await tools.faxes.submit(run, 'B', '確認案'))['review']
        await tools.faxes.decide(run, 'A', old['id'], False, '原本に戻す')
        await tools.faxes.decide(run, 'B', other['id'], True, '承認済み')
        before = tools.faxes.items(ident)
        native.legacy_sheets['OA'] = deepcopy(native.sheets['OA'])
        native.sheets['OA']['rows'][0][3] = ''
        native.sheets['OA']['quantity_ocr_review'] = [
            {'row_index': 0, 'col_index': 3, 'field': 'qty.regular_x', 'raw_text': '台'}]
        if change == 'legacy_content':
            native.legacy_sheets['OA']['rows'][0][3] = '文字'
        elif change == 'evidence':
            native.wfs['OA']['selected_ocr_result_id'] = 'different-evidence'
        elif change == 'saved':
            native.saved.add('OA')
            native.wfs['OA']['saved_sheet_id'] = 'SA'
        elif change == 'revision':
            native.wfs['OA']['revision'] += 1
        calls = []
        request = native.request
        async def record_restore(run, domain, method, path, **kwargs):
            calls.append((path, kwargs.get('params')))
            if path == '/orders/OA/document':
                if change == 'late_content':
                    native.sheets['OA']['rows'][0][3] = '40'
                elif change == 'late_revision':
                    native.wfs['OA']['revision'] += 1
            return await request(run, domain, method, path, **kwargs)
        native.request = record_restore
        store.update(ident, status='budget_reached')
        paused = store.get(ident)
        async def restore():
            return await tools.faxes.submit(paused, 'A', '原本復元', operator_review_id=old['id'], restore_source=True)
        if change:
            with pytest.raises(Conflict, match='正本が変わりました'):
                await restore()
            assert tools.faxes.items(ident) == before
            assert not store.events(ident, kinds=('fax_operator_correction',))
            return
        restored = (await restore())['review']
        source_path = '/orders/OA/workflow-v2/sheet-source'
        assert [call for call in calls if call[0] in (source_path, '/orders/OA/document')] == [
            (source_path, {'include_legacy_quantity_basis': 'true'}),
            ('/orders/OA/document', None),
            (source_path, None),
        ]
        assert restored['sheet'] == native.sheets['OA']
        assert restored['native_signature'] != old['native_signature']
        assert tools.faxes.item(ident, 'B') == before[1]
        assert store.events(ident, kinds=('fax_operator_correction',))[0]['payload']['previous_decision']['message'] == '原本に戻す'
        repeated = await tools.faxes.submit(paused, 'A', '原本復元',
                                          operator_review_id=restored['id'], restore_source=True)
        assert repeated['review'] == restored
        assert len(store.events(ident, kinds=('fax_operator_correction',))) == 1
        with pytest.raises(Conflict):
            await tools.faxes.decide(paused, 'A', old['id'], True, '')
        assert not native.writes
    asyncio.run(scenario())


@pytest.mark.parametrize('change', [None, 'pending', 'revision', 'binding', 'native_upgrade',
                                    'saved', 'wrong_id', 'stale', 'signature', 'not_review_only'])
def test_saved_fax_reviews_reopen_without_contacting_a_provider(setup, tmp_path, change):
    from experiments.agent_assistant.business_workflow import BusinessWorkflow
    from experiments.agent_assistant.execution_binding import record
    from experiments.agent_assistant.fax_review_resume import reopen

    class NoProvider:
        tasks = {}

        def __getattr__(self, name):
            raise AssertionError(f"Provider must not be contacted: {name}")

    async def scenario():
        store, native, tools, run = setup
        ident = run['id']
        business = BusinessWorkflow(store, tools, NoProvider())
        business.initialize(run)
        run = store.get(ident)
        manifest = tmp_path / 'manifest.json'
        manifest.write_text(json.dumps({'source_revision': 'old', 'files': {}}))
        native.configs = {'hospital': {'source_manifest': str(manifest)}}
        record(store, tools, run, 'system', starting=True)
        async def start(_run):
            pass
        native.start = start
        business.require_copy = lambda _run: None
        for fax in native.sources.values():
            fax['status'] = 'completed'
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '保存済み案'))['review']
        second = (await tools.faxes.submit(run, 'B', '承認済み案'))['review']
        await tools.faxes.decide(run, 'B', second['id'], True, '元の承認')
        saved_all = change in ('saved', 'wrong_id', 'stale', 'signature', 'not_review_only')
        if saved_all:
            business.checkpoint(ident, fax_review_only=change != 'not_review_only')
            await tools.faxes.decide(run, 'A', first['id'], True, '元の承認')
            native.wfs['OA']['revision'] += 3
            item = tools.faxes.item(ident, 'A')
            basis = await tools.faxes.capture(run, item, references_only=True)
            decision = dict(item['decision'], approved_revision=basis['revision'],
                            native_signature=basis['signature'])
            if change == 'wrong_id':
                decision['review_id'] = second['id']
            if change == 'stale':
                native.wfs['OA']['revision'] += 1
            if change == 'signature':
                decision['native_signature'] = 'changed'
            tools.faxes.set(ident, 'A', decision=decision)
        previous = tools.faxes.items(ident)
        store.update(ident, status='reconciliation_required')
        current = store.get(ident)
        if change == 'pending':
            store.command(ident, 'unknown', {'name':'hospital_save_sheet','arguments':{}})
        if change == 'revision':
            native.wfs['OA']['revision'] += 1
        if change == 'native_upgrade':
            manifest.write_text(json.dumps({'source_revision': 'new', 'files': {}}))
        if change in ('pending', 'revision', 'binding', 'wrong_id', 'stale', 'signature', 'not_review_only'):
            with pytest.raises(Conflict):
                await reopen(business, current, 'different system' if change == 'binding' else 'system')
            assert store.get(ident)['status'] == 'reconciliation_required'
            assert not store.events(ident, kinds=('fax_review_reopened',))
        else:
            await reopen(business, current, 'system')
            opened = store.get(ident)
            assert opened['status'] == 'running' and business.fax_review_only(opened)
            assert opened['spent'] == current['spent'] and opened['reserved'] == current['reserved']
            assert bool(store.events(ident, kinds=('native_runtime_upgrade',))) == (change == 'native_upgrade')
            assert store.latest_event(ident, 'fax_review_reopened')['payload']['provider_called'] is False
            if not saved_all:
                assert not await business.advance(ident)
                with pytest.raises(Conflict, match='追加AIなし'):
                    await tools.faxes.decide(opened, 'A', first['id'], False, 'モデルへ依頼')
        assert tools.faxes.items(ident) == previous
        assert not native.writes
    asyncio.run(scenario())


def test_mcp_sparse_correction_schema_and_wire_preserve_the_requested_cell(setup):
    from experiments.agent_assistant.mcp_server import build_mcp, call_local
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        native.sheets['OA'] = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'],
                               'rows': [['01/08', '昼', '白菜', '20'], ['01/09', '昼', '白菜', '']]}
        original = deepcopy(native.sheets['OA'])
        await tools.faxes.refresh(run)
        first = (await tools.faxes.submit(run, 'A', '照合'))['review']
        await tools.faxes.decide(run, 'A', first['id'], False, '白菜18食')
        server = build_mcp(tools)
        registered = next(tool for tool in await server.list_tools() if tool.name == 'request_fax_approval')
        advertised = next(tool for tool in tools.definitions(['hospital']) if tool['name'] == registered.name)
        assert set(registered.inputSchema['properties']) == set(advertised['input_schema']['properties'])
        assert set(registered.inputSchema['required']) == set(advertised['input_schema']['required'])
        edits = [{'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': '18'}]
        result = await call_local(server, tools, run['id'], run['generation'], 'request_fax_approval',
                                  {'fax_id': 'A', 'summary': '手動訂正', 'cell_edits': edits}, 'mcp-correction')
        assert result['ok'], result
        review = tools.faxes.item(run['id'], 'A')['review']
        assert review['sheet']['rows'] == [['01/08', '昼', '白菜', '18'], ['01/09', '昼', '白菜', '']]
        assert "'20' → '18'" in review['summary']
        assert native.sheets['OA'] == original and not native.writes
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['flat', 'missing', 'identity', 'duplicate'])
def test_correction_rejects_ambiguous_or_structurally_changed_rows(change):
    from experiments.agent_assistant.fax_workflow import apply_cell_edits, validate_review_sheet
    sheet = {'fields': ['date_mmdd', 'daypart', 'menu', 'qty.regular_x'], 'rows': [['01/08', '昼', '白菜', '20']]}
    proposed = deepcopy(sheet)
    if change == 'duplicate':
        sheet['rows'] *= 2
        with pytest.raises(Conflict, match='一意'):
            apply_cell_edits(sheet, [{'date_mmdd': '01/08', 'daypart': '昼', 'menu': '白菜', 'field': 'qty.regular_x', 'value': '18'}])
        return
    if change == 'flat': proposed['rows'] = proposed['rows'][0]
    if change == 'missing': proposed['rows'] = []
    if change == 'identity': proposed['rows'][0][2] = '別献立'
    with pytest.raises(Conflict):
        validate_review_sheet(sheet, proposed)


def test_proposal_cannot_change_hidden_mapping_or_columns(setup):
    async def scenario():
        _, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        sheet = deepcopy(native.sheets['OA'])
        sheet['target_cell_map'] = {'A1': 'other-facility'}
        with pytest.raises(Conflict, match='正本情報'):
            await tools.faxes.submit(run, 'A', '数量照合', sheet)
    asyncio.run(scenario())


def test_wait_authorization_expiry_pauses_for_login_without_resuming_model(setup):
    async def scenario():
        store, _, tools, run = setup
        async def expired(run):
            raise Conflict('再ログインしてください')
        tools.authorization_validator = expired
        result = await tools.execute(run['id'], 0, 'wait_for_fax_work', {}, 'expired-wait')
        assert result['needs_operator_confirmation']
        assert store.get(run['id'])['status'] == 'waiting_input'
    asyncio.run(scenario())


def test_every_fax_completes_with_three_outputs_after_human_answers(setup):
    async def scenario():
        store,native,tools,run=setup
        original=native.request
        async def request(run,domain,method,path,**kwargs):
            if method=='GET' and path.startswith('/outputs/'):
                return httpx.Response(200,content=b'synthetic output, not a real workbook',headers={'content-type':'application/octet-stream'})
            return await original(run,domain,method,path,**kwargs)
        native.request=request
        for source in native.sources.values():source['status']='completed'
        await tools.faxes.refresh(run)
        outputs=[];evidence=[]
        for fax_id in ('A','B'):
            order_id='O'+fax_id
            review=(await tools.faxes.submit(run,fax_id,'合成数量を確認してください'))['review']
            await tools.faxes.decide(run,fax_id,review['id'],True,'')
            for name,body in [('hospital_review_sheet',{'sheet':review['sheet']}),('hospital_save_sheet',{'sheet':review['sheet']}),('hospital_bag_order',{}),('hospital_confirm_order',{})]:
                result=await tools.execute(run['id'],0,name,{'parameters':{'ids':{'order_id':order_id},'expected_revision':native.wfs[order_id]['revision'],'body':body,'reason':'人が承認した合成数量'}},name+fax_id)
                assert result.get('ok'),result
            for name in ('hospital_export_labels','hospital_export_delivery_notes','hospital_export_aggregate'):
                result=await tools.execute(run['id'],0,name,{'parameters':{'query':{'order_id':order_id}}},name+fax_id)
                assert result.get('ok'),result
                outputs.append(result['artifact']['id'])
            key='read-'+fax_id
            result=await tools.execute(run['id'],0,'hospital_get_workflow',{'parameters':{'ids':{'order_id':order_id}}},key)
            assert result.get('ok'),result
            evidence.append(key)
        result=await tools.execute(run['id'],0,'finish_work',{'summary':'合成FAX二件の確定と全帳票を確認','evidence_commands':evidence,'artifact_ids':outputs},'finish-all-faxes')
        assert result.get('ok'),result
        assert store.get(run['id'])['status']=='completed'
        assert all(x['rows'][0][1]==0 for x in native.sheets.values())
    asyncio.run(scenario())


def test_approval_reads_one_basis_and_keeps_proposal_separate(setup):
    async def scenario():
        store, native, tools, run = setup
        native.sources['A']['status'] = 'completed'
        await tools.faxes.refresh(run)
        proposed = deepcopy(native.sheets['OA'])
        proposed['rows'][0][1] = '18'
        review = (await tools.faxes.submit(run, 'A', '訂正', sheet=proposed))['review']
        assert review['native_signature'] != review['signature']
        calls = []
        request = native.request
        async def count(*args, **kwargs):
            calls.append(args[3])
            return await request(*args, **kwargs)
        native.request = count
        await tools.faxes.decide(run, 'A', review['id'], True, '')
        assert calls.count('/orders/OA/workflow-v2/sheet-source') == 1
        assert native.sheets['OA']['rows'][0][1] == 0
        assert tools.faxes.item(run['id'], 'A')['decision']['native_signature'] == review['native_signature']
    asyncio.run(scenario())


def test_reopen_only_the_unresolved_quantity_and_require_fresh_approval(setup):
    async def scenario():
        store,native,tools,run=setup
        for source in native.sources.values():
            source['status']='completed'
        await tools.faxes.refresh(run)
        for fax in ('A','B'):
            review=(await tools.faxes.submit(run,fax,'照合'))['review']
            await tools.faxes.decide(run,fax,review['id'],True,'')
        original=tools.faxes.item(run['id'],'A')
        other=tools.faxes.item(run['id'],'B')
        current=await tools.faxes.capture(run,original)
        issues={'quantity_ready':False,'cell_issues':[{'row_index':0,'column_index':1}]}
        tools.faxes.reopen_quantity(run,'A',current,issues)
        reopened=tools.faxes.item(run['id'],'A')
        assert reopened['decision'] is None and reopened['state']=='awaiting_approval'
        assert reopened['review']['sheet']==original['review']['sheet']
        assert tools.faxes.item(run['id'],'B')==other
        with pytest.raises(Conflict):
            await tools.faxes.decide(run,'A',original['review']['id'],True,'')
        assert reopened['review']['id']!=original['review']['id']
        assert not native.writes
    asyncio.run(scenario())
