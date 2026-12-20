"""Server-owned native receipts for selected hospital and shift work.

All mutations still pass through Tools.execute and the native approval gates.
The model supplies business decisions, never copies concurrency tokens or sheets.
"""
import hashlib

from .store import Conflict
from .sandbox import run_blocking
from .task_flow import rows
from .shift_questions import ShiftQuestions


class OperatorWait(Exception):
    def __init__(self, result):
        self.result = result


class BusinessInputRequired(Conflict):
    """Known missing business data must not replay an unchanged workflow."""


class NativeInputRequired(BusinessInputRequired):
    def __init__(self, operation, result):
        self.operation, self.result = operation, result
        super().__init__(operation + ': ' + str(result))


class WorkflowCompletion:
    def __init__(self, tools):
        self.tools = tools

    def current(self, ident, generation, domain):
        run = self.tools.store.get(ident)
        if run['generation'] != generation or run['status'] != 'running':
            raise Conflict('依頼は停止または変更されました')
        allowed = ('shift_next_month', 'shift_wishes', 'shift_absence') if domain == 'shift' else ('hospital_pending_faxes', 'hospital_review_faxes')
        if run.get('task_id') not in allowed:
            raise Conflict('選択した業務専用の操作です')
        return run

    async def call(self, run, command, step, name, parameters=None, raw=None):
        from .catalog import OPERATIONS
        operation = OPERATIONS.get(name)
        if operation and operation.method != 'GET':
            def pending_commands():
                with self.tools.store.read() as db:
                    return db.execute("SELECT request FROM commands WHERE run_id=? AND status!='done'",(run['id'],)).fetchall()
            pending = await run_blocking(pending_commands)
            import json
            if any((op := OPERATIONS.get(json.loads(row['request'])['name'])) and op.method != 'GET' for row in pending):
                raise Conflict('結果未確定の業務操作があります。再送せず実行結果の照合が必要です')
        key = 'workflow_' + hashlib.sha256((command + ':' + step).encode()).hexdigest()
        result = await self.tools.execute(run['id'], run['generation'], name,
            raw if raw is not None else {'parameters': parameters or {}}, key)
        if result.get('waiting_input') or result.get('needs_operator_confirmation'):
            raise OperatorWait(result)
        if not result.get('ok'):
            if name == 'shift_solve' and result.get('status') in (400,409,422):
                import json
                try:
                    detail = json.loads(result.get('detail','{}')).get('detail', {})
                except (TypeError, ValueError):
                    detail = {}
                if isinstance(detail, dict) and isinstance(detail.get('preflight'), dict):
                    raise OperatorWait(await ShiftQuestions(self.tools).infeasible(run, command, detail))
            if name.startswith('hospital_') and result.get('input_validation_failed') and result.get('status') in (400,422):
                raise NativeInputRequired(name,result)
            raise Conflict(name + ': ' + str(result))
        return result

    async def shift_evidence(self, run, command, sid, cid):
        evidence = []
        period = await self.call(run, command, 'period', 'shift_get_period', {'query': {'month': run['task_inputs']['inputs']['month']}})
        evidence.append(period['command_id'])
        query = {'start': period['data']['start_date'], 'end': period['data']['end_date_exclusive']}
        for name in ('shift_get_staff', 'shift_get_constraints', 'shift_get_settings', 'shift_get_demands', 'shift_get_workdays'):
            parameters = {'query': query} if name in ('shift_get_demands','shift_get_workdays') else (
                {'query': {'date_from': query['start'], 'date_to': query['end']}} if name == 'shift_get_constraints' else {})
            result = await self.call(run, command, name, name, parameters)
            evidence.append(result['command_id'])
        detail = await self.call(run, command, 'candidate', 'shift_get_run', {'ids': {'run_id': sid}, 'query': {'candidate_id': cid}})
        evidence.append(detail['command_id'])
        validation = await self.call(run, command, 'validation', 'shift_get_validation', {'ids': {'candidate_id': cid}})
        evidence.append(validation['command_id'])
        return evidence, detail['data']

    async def prepare_shift(self, ident, generation, raw, command):
        if raw:
            raise ValueError('入力項目はありません')
        run = await run_blocking(self.current, ident, generation, 'shift')
        review = (await run_blocking(self.tools.flow.review, ident))
        if review and review['state'] in ('awaiting_approval', 'approved'):
            await self.tools.flow.recheck(run, review)
            return {'ok': True, 'state': review['state'], 'review_id': review['id']}
        month = run['task_inputs']['inputs']['month']
        if run['task_id'] == 'shift_absence':
            await self.tools.flow.capture_shift_reference(run)
            period = await self.call(run, command, 'constraint-period', 'shift_get_period', {'query': {'month': month}})
            source = (await self.call(run, command, 'constraints-before', 'shift_get_constraints', {
                'query': {'date_from': period['data']['start_date'], 'date_to': period['data']['end_date_exclusive']}}))['data']
            target = run['task_inputs']['targets'][0]
            staff_id = int(target['key'])
            day = run['task_inputs']['inputs']['absence_date']
            existing = [item for item in rows(source) if item['staff_id'] == staff_id and item['work_date'] == day]
            if existing:
                if len(existing) != 1 or existing[0]['status'] != 'unavailable' or existing[0]['strength'] != 'hard':
                    return await ShiftQuestions(self.tools).conflict(run, command, existing, source)
            else:
                await self.call(run, command, 'absence', 'shift_save_constraint', {'body': {
                    'staff_id': staff_id, 'work_date': day, 'status': 'unavailable', 'strength': 'hard',
                    'weight': 10, 'reason': '利用者が選択した職員・日付の急な欠勤',
                    'collection_revision': source['collection_revision']}, 'reason': '利用者指定の欠勤だけ登録し、他の条件を保持'})
        preflight = await self.call(run, command, 'preflight', 'shift_preflight', {'body': {'target_month': month}, 'reason': '選択月の登録済み条件を正規APIで検査'})
        if preflight['data'].get('blocking'):
            return await ShiftQuestions(self.tools).infeasible(run, command, preflight['data'])
        result = await self.call(run, command, 'solve', 'shift_solve', {'body': {'target_month': month, 'strategy': 'balanced', 'candidate_count': 1}, 'reason': '選択月・登録済み希望休と勤務条件を保持して勤務案を作成'})
        sid = result['data']['solve_run_id']
        result = await self.call(run, command, 'wait', 'wait_for_native_job', raw={'operation':'shift_get_run','parameters': {'ids': {'run_id': sid}}})
        if result['data'].get('status') == 'failed':
            return await ShiftQuestions(self.tools).infeasible(run, command, result['data'])
        if result['data'].get('status') != 'succeeded' or not result['data'].get('selected_candidate_id'):
            raise Conflict('勤務案の実行結果を確認できません')
        cid = result['data']['selected_candidate_id']
        evidence, candidate = await self.shift_evidence(run, command + ':review', sid, cid)
        return await self.call(run, command, 'approval', 'request_task_approval', raw={
            'summary': '登録済みの希望休・勤務条件を反映した勤務案です。人員不足・違反と変更内容を確認し、承認してください。',
            'evidence_commands': evidence, 'actions': [{'operation': 'shift_confirm', 'parameters': {
                'ids': {'run_id': sid}, 'query': {'candidate_id': cid}, 'body': candidate['command_precondition'],
                'reason': '利用者が承認した勤務候補だけを確定'}}]})

    async def complete_shift(self, ident, generation, raw, command):
        if raw:
            raise ValueError('入力項目はありません')
        run = await run_blocking(self.current, ident, generation, 'shift')
        review = (await run_blocking(self.tools.flow.review, ident))
        if not review or review['state'] != 'approved':
            raise Conflict('勤務案の利用者承認が必要です')
        # The confirmation and export gates each validate the approved evidence.
        if len(review['actions']) != 1 or review['actions'][0]['operation'] != 'shift_confirm':
            raise Conflict('承認した確定操作が一意ではありません')
        action = review['actions'][0]
        from .fax_workflow import digest
        parameters = {**action['parameters'], 'reason': '利用者が承認した勤務候補だけを確定'}
        if digest(action) not in review['applied']:
            await self.call(run, command, 'confirm', 'shift_confirm', parameters)
        sid = parameters['ids']['run_id']; cid = parameters['query']['candidate_id']
        artifact = await self.call(run, command, 'export', 'shift_export', {'ids': {'run_id': sid}, 'query': {'candidate_id': cid, 'format': 'xlsx'}})
        evidence, detail = await self.shift_evidence(run, command + ':final', sid, cid)
        if detail.get('confirmed') is not True:
            raise Conflict('承認した勤務案の確定を確認できません')
        return await self.call(run, command, 'finish', 'finish_work', raw={'summary': '承認した勤務案を確定し、正規勤務表を出力・保存結果を再照合しました。', 'evidence_commands': evidence, 'artifact_ids': [artifact['artifact']['id']]})

    async def prepare_fax(self, ident, generation, raw, command):
        if set(raw) != {'fax_id'}:
            raise ValueError('対象FAXを指定してください')
        run = await run_blocking(self.current, ident, generation, 'hospital')
        await self.tools.faxes.refresh(run)
        item = next((item for item in (await run_blocking(self.tools.faxes.items, ident)) if item['fax_id'] == raw['fax_id']), None)
        if not item:
            raise Conflict('依頼対象のFAXではありません')
        captured = await self.tools.faxes.capture(run, item)
        original = await self.call(run, command, 'original', 'hospital_get_document', {'ids': {'order_id': item['snapshot']['order_id']}})
        # The canonical sheet remains on the server. Every field and every row is
        # returned for model review, without OCR image/evidence transport metadata.
        sheet = captured['sheet']
        if item.get('review') and item['state'] in ('needs_correction', 'awaiting_approval'):
            review = item['review']
            if review['native_signature'] != captured['signature'] or review['revision'] != captured['revision']:
                raise Conflict('確認案の準備後に正本が変わりました。再確認してください')
            sheet = review['sheet']
        return {'ok': True, 'fax_id': item['fax_id'], 'source': item['snapshot'], 'original': original['artifact'],
                'sheet': {'fields': sheet['fields'], 'rows': sheet['rows']},
                'next_step': 'read_artifact_pageで原本を読み、数量を照合して業務上の不明点を質問する。変更なしはrequest_fax_approvalへfax_idとsummaryだけ渡す。利用者の手動訂正はcell_editsでdate_mmdd・daypart・menu・field（qty.regular_x等）・value（文字列）を指定する。未変更のsheetは転記しない。'}

    async def owner_amount_evidence(self, run, command):
        from .business_contracts import OWNER_INPUT_EXECUTION
        events=await run_blocking(self.tools.store.events,run['id'],kinds=('trial_provisional_menu_amount','fax_registered_menu_amount'))
        settings={event['payload']['menu_master_id']:event['payload'] for event in events}
        evidence=[]
        for item_id,expected in settings.items():
            token=OWNER_INPUT_EXECUTION.set(True)
            try:
                result=await self.call(run,command,'owner-amount:'+item_id,'hospital_get_menu_master',{'ids':{'item_id':item_id}})
            finally:
                OWNER_INPUT_EXECUTION.reset(token)
            actual=result.get('data',{}).get('item',{})
            if (actual.get('id')!=item_id or actual.get('name')!=expected['name'].strip()
                    or actual.get('qty_per_serving')!=expected['quantity'] or actual.get('unit_type')!=expected['unit']):
                raise Conflict('所有者が登録した一人量の再取得が一致しません。数量を推測せず確認が必要です')
            evidence.append(result['command_id'])
        return evidence

    async def complete_faxes(self, ident, generation, raw, command):
        if raw:
            raise ValueError('入力項目はありません')
        run = await run_blocking(self.current, ident, generation, 'hospital')
        # Each write gate checks the current source and approved revision.
        # A resumed command verifies its saved receipt in apply_step.
        await self.tools.faxes.initialize(run)
        artifacts = []; evidence = []
        items = (await run_blocking(self.tools.faxes.items, ident))
        for item in items:
            if not item['decision'] or not item['decision'].get('approve') or item['state'] not in ('approved', 'completed'):
                raise Conflict('全対象FAXの原本照合・利用者承認が必要です')
        from .fax_preparation import enabled
        batch = enabled(run)

        async def apply_step(item, name, body):
            oid = item['snapshot']['order_id']
            # Recovery uses known successful receipts, never repeats known writes.
            prior = [entry for entry in (await run_blocking(self.tools.flow.commands, ident))
                     if entry['request']['name'] == name and entry['result'].get('ok')
                     and entry['request']['arguments'].get('parameters', {}).get('ids') == {'order_id': oid}
                     and entry['request']['arguments']['parameters'].get('body', {}) == body]
            if prior:
                current = await self.tools.faxes.capture(run, item)
                if current['signature'] != item['decision']['native_signature'] or current['revision'] != item['decision']['approved_revision']:
                    raise Conflict('承認後にFAXの正本または版が変わりました。再確認が必要です')
                return
            # after_write records the exact revision validated against the approved
            # sheet. gate rechecks it live and If-Match protects the actual write.
            latest = await run_blocking(self.tools.faxes.item, ident, item['fax_id'])
            decision = latest.get('decision') or {}
            if not decision.get('approve') or type(decision.get('approved_revision')) is not int:
                raise Conflict('承認した注文の版を確認できません。再確認が必要です')
            await self.call(run, command, str(oid)+':'+name, name, {'ids': {'order_id': oid}, 'body': body, 'expected_revision': decision['approved_revision'], 'reason': '利用者が原本照合し承認した数量シートをそのまま処理'})
        # Persist every approved draft before final quantity/confirmation checks.
        # One order needing correction must not prevent other drafts being saved.
        blocked = []
        saved = []
        def record_input_failure(item, exc):
            blocked.append({'original':item['snapshot'].get('name',item['fax_id']),
                'order_id':item['snapshot']['order_id'],'operation':exc.operation,'validation':exc.result})
        for item in items:
            sheet = item['review']['sheet']
            try:
                if not batch:
                    await apply_step(item, 'hospital_check_anomalies', {'sheet': sheet, 'use_llm': False})
                    await apply_step(item, 'hospital_review_sheet', {'sheet': sheet})
                await apply_step(item, 'hospital_save_sheet', {'sheet': sheet})
            except NativeInputRequired as exc:
                record_input_failure(item,exc)
                continue
            saved.append(item)
        for item in saved:
            oid = item['snapshot']['order_id']
            current = await self.tools.faxes.capture(run, item)
            readiness = await self.tools.faxes.quantity_review(run, item, current)
            if not readiness['quantity_ready']:
                await run_blocking(self.tools.faxes.reopen_quantity, run, item['fax_id'], current, readiness)
                blocked.append({'original':item['snapshot'].get('name',item['fax_id']),
                    'order_id':oid,'quantity_review':readiness})
                continue
            amounts = current['workflow'].get('menu_amount_resolution')
            if isinstance(amounts,dict) and amounts.get('status') == 'unresolved':
                blocked.append({'original':item['snapshot'].get('name',item['fax_id']),
                    'order_id':oid,'menu_amount_resolution':amounts})
                continue
            try:
                if not batch:
                    await apply_step(item, 'hospital_bag_order', {})
                await apply_step(item, 'hospital_confirm_order', {})
                for name in ('hospital_export_labels', 'hospital_export_delivery_notes', 'hospital_export_aggregate'):
                    output = await self.call(run, command, str(oid)+':'+name, name, {'query': {'order_id': oid}})
                    artifacts.append(output['artifact']['id'])
                final = await self.call(run, command, str(oid)+':final', 'hospital_get_workflow', {'ids': {'order_id': oid}})
                evidence.append(final['command_id'])
                fax = await self.call(run, command, str(oid)+':final-fax', 'hospital_get_fax', {'ids': {'uploaded_pdf_id': item['fax_id']}})
                evidence.append(fax['command_id'])
            except NativeInputRequired as exc:
                record_input_failure(item,exc)
        if blocked:
            import json
            await run_blocking(self.tools.store.event,ident,'fax_completion_blocked',{'items':blocked})
            raise BusinessInputRequired('確定に必要な業務情報が未登録です。解決済みの注文は処理済みです。' +
                json.dumps(blocked,ensure_ascii=False))
        if not evidence:
            evidence.append((await self.call(run, command, 'empty', 'hospital_pending_faxes'))['command_id'])
        evidence.extend(await self.owner_amount_evidence(run,command))
        return await self.call(run, command, 'finish', 'finish_work', raw={'summary': '承認したFAX注文を確定し、正規のラベル・納品書・製造集計を出力・照合しました。', 'evidence_commands': evidence, 'artifact_ids': artifacts})
