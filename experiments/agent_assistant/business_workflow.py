"""Durable business progression. Provider sessions only prepare content/questions.

An approval wakes this controller, not the model. Fixed native commands own
confirmation, exports and completion. Recovery never guesses a missing receipt.
"""
import asyncio
import json
import time
import httpx

from .business_contracts import CONTRACTS, SERVER_EXECUTION, owned
from .business_outputs import complete_review
from .conversation import pending_question
from .store import Conflict, now
from .sandbox import run_blocking


# These tasks review existing records and never save a new schedule or order.
REVIEW_ONLY = {
    'shift_check': ('人員不足・勤務制約の検査結果を確認してください。勤務表・条件・確定状態は変更しません。',
                    '検査結果の確認を完了しています', '検査結果の確認が完了しました。勤務表・条件・確定状態は変更していません。'),
    'shift_export': ('確定済みの勤務表を確認してください。承認後にExcelを出力します。',
                     '勤務表を出力しています', '確定済みの勤務表をExcelに出力しました。'),
    'hospital_outputs': ('確定済みの注文を確認してください。承認後にラベル・納品書・製造集計を出力します。',
                         '注文の帳票を出力しています', 'ラベル・納品書・製造集計を出力しました。'),
}


class MissingInput(Conflict):
    def __init__(self, epoch):
        super().__init__('必要な質問または確認結果を取得できません。保存済み内容を保持して担当者が確認します')
        self.epoch = epoch


class BusinessWorkflow:
    def __init__(self, store, tools, providers):
        self.store, self.tools, self.providers = store, tools, providers
        self.jobs = {}
        self.closed = False
        tools.business = self
        from .shift_questions import ShiftQuestions
        self.shift_questions = ShiftQuestions(tools)

    def state(self, ident):
        return self.store.get(ident)['task_inputs'].get('business_workflow', {})

    def checkpoint(self, ident, *, expected_epoch=None, **values):
        with self.store.tx() as db:
            row = db.execute('SELECT task_inputs FROM runs WHERE id=?', (ident,)).fetchone()
            context = json.loads(row['task_inputs'])
            state = context.get('business_workflow', {})
            if expected_epoch is not None and state.get('epoch') != expected_epoch:
                return state
            if all(state.get(key) == value for key, value in values.items()):
                return state
            state = {**state, **values}
            context['business_workflow'] = state
            db.execute('UPDATE runs SET task_inputs=?,updated=? WHERE id=?', (json.dumps(context, ensure_ascii=False), now(), ident))
        self.store.event(ident, 'business_progress', {'phase': state['phase']})
        return state

    @staticmethod
    def initial_state(task_id):
        if task_id not in CONTRACTS:
            raise ValueError('登録された業務を選択してください')
        return dict(version=1, phase='source' if task_id == 'lunch_import' else 'preparing', epoch=0, attempts=0)

    def initialize(self, run):
        self.checkpoint(run['id'], **self.initial_state(run['task_id']))
        if run['task_id'] == 'hospital_pending_faxes':
            self.checkpoint(run['id'], fax_harness=2)

    def adopt(self, run):
        if owned(run) or run.get('task_id') not in CONTRACTS or run['status'] not in ('running', 'waiting_input', 'reconciliation_required'):
            return
        try:
            self.require_copy(run)
        except Conflict:
            self.checkpoint(run['id'], version=1, phase='support', resume_phase='checking', epoch=0, attempts=4)
            self.store.event(run['id'], 'business_support', {'message': '作業用データを開けません。依頼の履歴と復元状況を確認してください。'})
            return
        review = self.tools.flow.review(run['id'])
        phase = 'saving' if review and review['state'] == 'approved' else 'approval' if review and review['state'] == 'awaiting_approval' else 'question' if self.store.pending_question(run['id']) else 'checking'
        if run['task_id'] == 'lunch_import' and not run['session_id'] and self.store.latest_event(run['id'], 'source') is None:
            phase = 'source'
        self.checkpoint(run['id'], version=1, phase=phase, epoch=0, attempts=0)

    async def continue_idle_model(self, run):
        events = await run_blocking(self.store.events, run['id'], kinds=('business_model_idle', 'business_idle_continuation'))
        idle = [event['payload'] for event in events if event['kind'] == 'business_model_idle']
        if not idle or idle[-1] != {'session_id': run['session_id'], 'generation': run['generation']}:
            raise Conflict('接続先の応答の確定を確認できません')
        if sum(event['kind'] == 'business_idle_continuation' for event in events) >= 2:
            raise Conflict('業務確認の結果を取得できません。管理者が対応します')
        await run_blocking(self.activate, run)
        await run_blocking(self.checkpoint, run['id'], phase='analysing')
        await run_blocking(self.store.event, run['id'], 'business_idle_continuation', {'session_id': run['session_id']})
        manager = await run_blocking(self.providers.for_run, run['id']) or self.providers
        try:
            await manager.follow(run['id'], {'type': 'user.message', 'content': [{'type': 'text', 'text': 'まだ業務の準備が完了していません。文章だけで終了せず、不足する業務情報をask_operatorで質問するか、実データを確認した結果を承認画面へ提出してください。確定・出力は業務サーバーが担当します。'}]})
        except BaseException:
            try:
                await run_blocking(self.set_status, run, 'reconciliation_required')
            except Conflict:
                pass
            raise

    def activate(self, run):
        self.set_status(run, 'running')

    def begin_reconciliation(self, run):
        state=self.state(run['id'])
        attempt={'epoch':state.get('epoch',0)+1} if not self.budget_paused(run) and run.get('task_id') in (
            'hospital_pending_faxes','hospital_review_faxes') else {}
        if state.get('phase') == 'fax_input':
            attempt.update(phase='saving', epoch=state.get('epoch', 0)+1)
        return self.checkpoint(run['id'],attempts=0,next_attempt=0,**attempt)

    @staticmethod
    def budget_paused(run):
        return run['status'] == 'budget_reached' or run['task_inputs'].get('business_workflow', {}).get('budget_paused', False)

    @staticmethod
    def fax_review_only(run):
        return run['task_inputs'].get('business_workflow', {}).get('fax_review_only') is True

    def set_status(self, run, status):
        self.store.update(run['id'], expected_generation=run['generation'], status=status)

    def require_copy(self, run):
        if getattr(self.tools.sandbox, 'direct', False):
            self.tools.sandbox.check_binding(run)
            return
        durable = getattr(self.tools.sandbox, 'durable_store', None)
        if durable is not None:
            durable.require_working_copy(run['id'])
        for domain in run['domains']:
            if not (self.tools.sandbox.path(run['id']) / 'data' / domain / 'database.sqlite3').is_file():
                raise Conflict('保存済みの業務データを確認できません。初期データへ置き換えず管理者が確認します')

    def kick(self, ident, authorization=None):
        run = self.store.get(ident)
        self._schedule(run, authorization)

    async def kick_many(self, identities, authorization=None):
        def read_current():
            with self.store.snapshot(view='identities', identities=identities):
                return self.store.get_many(identities)

        if not identities:
            return
        runs = await asyncio.to_thread(read_current)
        for run in runs:
            self._schedule(run, authorization)

    def _schedule(self, run, authorization=None):
        ident = run['id']
        if not owned(run) or self.closed or run['status'] == 'completed':
            return
        durable = getattr(self.tools.sandbox, 'durable_store', None)
        if run['status'] == 'preparing' and durable is not None and not durable.working_copy_ready(ident):
            return
        if authorization:
            self.tools.authorizations[ident] = authorization
        if run['task_inputs'].get('business_workflow', {}).get('phase') == 'fax_input':
            return
        old = self.jobs.get(ident)
        if not old or old.done():
            self.jobs[ident] = asyncio.create_task(self.drive(ident))

    async def close(self):
        self.closed = True
        for job in self.jobs.values():
            job.cancel()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)

    async def call(self, run, name, raw, command):
        token = SERVER_EXECUTION.set(True)
        try:
            result = await self.tools.execute(run['id'], run['generation'], name, raw, command)
        finally:
            SERVER_EXECUTION.reset(token)
        if not result.get('ok') and not result.get('queued_for_human') and not result.get('waiting_input'):
            if result.get('business_input_required'):
                from .workflow_completion import BusinessInputRequired
                raise BusinessInputRequired(str(result['error']))
            raise Conflict(str(result.get('error', result.get('question', '業務処理の結果を確認できません'))))
        return result

    async def prepare_selected(self, run):
        task = run['task_id']
        state = await run_blocking(self.state, run['id'])
        command = 'business:prepare:' + str(state['epoch'])
        contract = CONTRACTS[task]
        if contract.prepare == 'shift':
            return await self.call(run, 'prepare_shift_review', {}, command)
        evidence = []
        if contract.prepare == 'hospital_outputs':
            reads = [('hospital_get_workflow', {'ids': {'order_id': target['key']}}) for target in run['task_inputs']['targets']]
        elif contract.prepare == 'shift_selected':
            reads = []
            if task == 'shift_check':
                period = await self.call(run, 'shift_get_period',
                    {'parameters': {'query': {'month': run['task_inputs']['inputs']['month']}}}, command + ':period')
                evidence.append(period['command_id'])
                start, end = period['data']['start_date'], period['data']['end_date_exclusive']
                reads.extend([
                    ('shift_get_staff', {}),
                    ('shift_get_constraints', {'query': {'date_from': start, 'date_to': end}}),
                    ('shift_get_demands', {'query': {'start': start, 'end': end}}),
                ])
            for target in run['task_inputs']['targets']:
                ids = target['data']
                query = {'candidate_id': ids['candidate_id']} if ids['candidate_id'] is not None else {}
                reads.append(('shift_get_run', {'ids': {'run_id': ids['run_id']}, 'query': query}))
                if ids['candidate_id'] is not None:
                    reads.append(('shift_get_validation', {'ids': {'candidate_id': ids['candidate_id']}}))
        elif contract.prepare == 'lunch_month':
            query = {key: run['task_inputs']['inputs'][key] for key in ('facility_id', 'month')}
            reads = [(name, {'query': query}) for name in ('lunch_get_menus', 'lunch_get_schedules', 'lunch_get_routes')]
        else:
            raise Conflict('この業務の準備手順はエージェントの内容確認を必要とします')
        for index, (name, parameters) in enumerate(reads):
            result = await self.call(run, name, {'parameters': parameters}, command + ':read:' + str(index))
            evidence.append(result['command_id'])
        summary = (REVIEW_ONLY[task][0] if task in REVIEW_ONLY else
                   '選択した対象の内容を確認してください。承認後は必要な保存・帳票作成まで自動で進みます。')
        return await self.call(run, 'request_task_approval', {'summary': summary, 'evidence_commands': evidence, 'actions': []}, command + ':review')

    async def choose_layout(self, run):
        inputs = run['task_inputs'].get('inputs', {})
        if run['task_id'] != 'lunch_daily_bundle' or inputs.get('layout_id'):
            return False
        layouts = inputs.get('layout_choices', [])
        if len(layouts) < 2:
            raise Conflict('使える図面を確認できません。図面の登録は管理者が確認します')
        choices = [{'label': item['name'] if sum(other['name'] == item['name'] for other in layouts) == 1 else item['name'] + '（候補' + str(index + 1) + '）', 'layout_id': item['id'], 'layout_version': item['version']} for index, item in enumerate(layouts)]
        state = await run_blocking(self.state, run['id'])
        page = state.get('layout_page', 0)
        if len(choices) > 8:
            choices = choices[page * 7:(page + 1) * 7]
            if not choices:
                raise Conflict('図面の選択内容が変わりました。保存済みの選択を管理者が確認します')
            next_page = page + 1 if (page + 1) * 7 < len(layouts) else 0
            choices.append({'label': 'ほかの図面を見る' if next_page else '最初の図面へ戻る', 'next_page': next_page})
        command = 'business:layout:' + str(state['epoch']) + ':' + str(page)
        # Publish the binding before the question becomes answerable.
        await run_blocking(self.store.event, run['id'], 'business_layout_question',
                           {'command_id': command, 'choices': choices}, 'layout-question:' + command)
        await self.call(run, 'ask_operator', {'question': 'この日の作業に使う図面を選んでください。', 'options': [choice['label'] for choice in choices]}, command)
        return True

    def answer_layout(self, run, message, question_id, option, *, schedule=True):
        from .conversation import check_answer
        with self.store.tx() as db:
            events = [{**dict(row), 'payload': json.loads(row['payload'])} for row in
                      db.execute("SELECT * FROM events WHERE run_id=? AND kind IN ('business_layout_question','operator_reply','tool_result') ORDER BY id", (run['id'],))]
            questions = [event['payload'] for event in events if event['kind'] == 'business_layout_question'
                         and event['payload']['command_id'] == question_id]
            if not questions:
                if run.get('task_id') == 'lunch_daily_bundle' and (question_id or '').startswith('business:layout:'):
                    raise Conflict('図面候補をまだ照合できません。質問を読み直して回答してください')
                return False
            current = db.execute('SELECT generation,status,task_inputs FROM runs WHERE id=?', (run['id'],)).fetchone()
            if current['generation'] != run['generation'] or current['status'] != 'waiting_input':
                raise Conflict('この質問は回答済み、または依頼が停止・変更されています')
            check_answer(events, message, question_id, option)
            choices = [choice for choice in questions[-1]['choices'] if choice['label'] == message]
            if len(choices) != 1:
                raise ValueError('表示された図面を選択してください')
            context = json.loads(current['task_inputs'])
            state = context['business_workflow']
            choice = choices[0]
            if 'next_page' in choice:
                state.update(layout_page=choice['next_page'], epoch=state['epoch'] + 1)
            else:
                context['inputs'].update(layout_id=choice['layout_id'], layout_version=choice['layout_version'])
            state['phase'] = 'preparing'
            db.execute('INSERT INTO events(run_id,provider_id,kind,payload,created) VALUES(?,?,?,?,?)',
                       (run['id'], 'operator_reply:' + question_id, 'operator_reply',
                        json.dumps({'message': message, 'question_id': question_id, 'option': option}, ensure_ascii=False), now()))
            db.execute("UPDATE runs SET task_inputs=?,status='preparing',updated=? WHERE id=?",
                       (json.dumps(context, ensure_ascii=False), now(), run['id']))
        if schedule:
            self.kick(run['id'])
        return True

    def recover_layout_answer(self, run):
        if run.get('task_id') != 'lunch_daily_bundle' or not owned(run) or run['task_inputs']['inputs'].get('layout_id'):
            return
        with self.store.tx() as db:
            current = db.execute('SELECT generation,status,task_inputs FROM runs WHERE id=?', (run['id'],)).fetchone()
            if current['generation'] != run['generation'] or current['status'] != 'reconciliation_required':
                raise Conflict('図面回答の照合中に依頼が変更されました')
            context = json.loads(current['task_inputs'])
            inputs = context['inputs']
            if inputs.get('layout_id'):
                return
            choices = {(item['id'], item['version']) for item in inputs.get('layout_choices', [])}
            questions, replies = {}, []
            for event in db.execute("SELECT id,kind,payload FROM events WHERE run_id=? AND "
                                    "kind IN ('business_layout_question','operator_reply') ORDER BY id", (run['id'],)):
                payload = json.loads(event['payload'])
                if event['kind'] == 'business_layout_question':
                    questions[payload['command_id']] = payload['choices']
                else:
                    replies.append((event['id'], payload))
            recorded = []
            for answer_id, payload in replies:
                matching = [(item.get('layout_id'), item.get('layout_version')) for item in
                            questions.get(payload.get('question_id'), []) if item['label'] == payload.get('message')
                            and payload.get('option') in (None, item['label']) and 'next_page' not in item]
                if len(matching) == 1:
                    recorded.append((matching[0], answer_id))
            if not recorded:
                return
            if len({pair for pair, _ in recorded}) != 1 or recorded[-1][0] not in choices:
                raise Conflict('保存済み図面回答と選択肢の版が一致しません')
            (layout_id, layout_version), answer_id = recorded[-1]
            inputs.update(layout_id=layout_id, layout_version=layout_version)
            db.execute('UPDATE runs SET task_inputs=?,updated=? WHERE id=?',
                       (json.dumps(context, ensure_ascii=False), now(), run['id']))
            db.execute('INSERT INTO events(run_id,kind,payload,created) VALUES(?,?,?,?)',
                       (run['id'], 'business_layout_recovered', json.dumps(
                           {'answer_id': answer_id, 'layout_id': layout_id, 'layout_version': layout_version}), now()))

    async def pause_model(self, ident, command, result):
        run = await run_blocking(self.store.get, ident)
        if not owned(run):
            return False
        review = await run_blocking(self.tools.flow.review, ident)
        faxes = await run_blocking(self.tools.faxes.items, ident) if self.tools.faxes.active(run) else []
        fax_review_complete = bool(faxes) and all(item['state'] in ('awaiting_approval','approved','completed') for item in faxes)
        fax_correction = any(item['state'] == 'needs_correction' for item in faxes)
        if not (review and review['state'] == 'awaiting_approval') and not fax_review_complete and not fax_correction:
            return False
        await run_blocking(self.store.event, ident, 'business_model_wait', {'command_id': command, 'result': {key: value for key, value in result.items() if key != '_content'}})
        await run_blocking(self.checkpoint, ident, phase='approval', attempts=0)
        return True

    async def require_binding(self, run):
        from .execution_binding import record
        from .managed import SYSTEM
        try:
            if await run_blocking(self.store.latest_event, run['id'], 'execution_binding'):
                await run_blocking(record, self.store, self.tools, run, SYSTEM)
        except Conflict:
            await run_blocking(self.store.update, run['id'], expected_generation=run['generation'], status='reconciliation_required')
            raise

    async def continue_model(self, run, message):
        current = await run_blocking(self.store.get, run['id'])
        if self.fax_review_only(current):
            raise Conflict('追加AIなしで開いた依頼です。シートを直接訂正してください')
        if self.budget_paused(current) or current['spent'] >= current['cap'] or current['reserved'] <= 0:
            await run_blocking(self.set_status, current, 'budget_reached')
            return
        waits = [event for event in await run_blocking(self.store.events, run['id'], kinds=('business_model_wait',))]
        if not waits:
            if self.tools.faxes.active(run):
                # An early answer can precede the first provider pause. Recover
                # its real checkpoint; never invent a custom-tool response.
                await run_blocking(self.set_status, run, 'reconciliation_required')
                await self.providers.resume(run['id'])
                return
            raise Conflict('内容確認の再開位置を照合できません')
        wait = waits[-1]['payload']
        manager = await run_blocking(self.providers.for_run, run['id']) or self.providers
        await self.require_binding(run)
        await run_blocking(self.store.event, run['id'], 'business_model_send', {'command_id': wait['command_id']})
        await run_blocking(self.activate, run)
        await run_blocking(self.checkpoint, run['id'], phase='analysing')
        await manager.follow(run['id'], {'type': 'user.custom_tool_result', 'custom_tool_use_id': wait['command_id'], 'content': [{'type': 'text', 'text': json.dumps({'previous_result': wait['result'], 'business_update': message, 'instruction': '必要な業務質問と訂正案の準備だけを続け、新しい確認結果を提出してください。確定・出力・完了はサーバーが行います。'}, ensure_ascii=False)}]})

    async def complete(self, run, review):
        contract = CONTRACTS[run['task_id']]
        command = 'business:complete:' + (review['id'] if review else 'faxes')
        if contract.complete == 'faxes':
            command += ':' + str((await run_blocking(self.state,run['id'])).get('epoch',0))
        if contract.complete == 'shift':
            return await self.call(run, 'complete_shift_work', {}, command)
        if contract.complete == 'daily':
            return await self.call(run, 'complete_lunch_daily_work', {}, command)
        if contract.complete == 'faxes':
            return await self.call(run, 'complete_fax_work', {}, command)
        return await complete_review(self, run, review)

    async def release_completed(self, run):
        release = getattr(self.tools.sandbox, 'release_completed', None)
        if release is not None and not await release(run['id'], expected_generation=run['generation']):
            raise Conflict('完了した依頼の実行資源を解放できません')

    async def wait_for_input(self, ident, state, phase='question'):
        # An operator may reply as soon as the question is published, before
        # the driver records its wait. A newer answer owns the next phase.
        epoch = state['epoch']
        saved = await run_blocking(self.checkpoint, ident, expected_epoch=epoch, phase=phase)
        return saved['epoch'] != epoch

    async def advance(self, ident):
        run = await run_blocking(self.store.get, ident)
        state = run['task_inputs']['business_workflow']
        if state.get('phase') == 'fax_input':
            return False
        if run['status'] == 'completed':
            await self.release_completed(run)
            await run_blocking(self.checkpoint, ident, phase='completed')
            return False
        if run['status'] in ('stopped', 'rolled_back', 'stop_pending', 'rollback_stop_pending', 'stopping'):
            return False  # Explicit administrator action, never an automatic cancellation.
        from .fax_preparation import enabled
        budget_paused = self.budget_paused(run) or (run['spent'] >= run['cap'] and not enabled(run))
        if budget_paused:
            task = self.providers.tasks.get(ident)
            if task and not task.done():
                return True
            if run['status'] != 'budget_reached':
                await run_blocking(self.set_status, run, 'budget_reached')
            run = await run_blocking(self.store.get, ident)
        if state.get('phase') == 'support' and time.time() < state.get('next_attempt', 0):
            return False
        if state.get('phase') == 'support':
            if state.get('attempts', 0) >= 4 and not state.get('retryable'):
                return False
            state = await run_blocking(self.checkpoint, ident, phase=state.get('resume_phase', 'checking'))
        if self.tools.authorization_validator:
            await self.tools.authorization_validator(run)
        current = await run_blocking(self.store.get, ident)
        if current['generation'] != run['generation'] or current['status'] in ('completed', 'stopped', 'rolled_back', 'stop_pending', 'rollback_stop_pending', 'stopping'):
            return False
        if not budget_paused and self.budget_paused(current):
            return True
        manager_task = self.providers.tasks.get(ident)
        model_busy = manager_task and not manager_task.done()
        review = await run_blocking(self.tools.flow.review, ident)
        faxes = await run_blocking(self.tools.faxes.items, ident) if self.tools.faxes.active(run) else []
        approved = (review and review['state'] == 'approved' and run['task_id'] != 'hospital_review_faxes'
                    or bool(faxes) and all(item['state'] in ('approved', 'completed')
                                          and (item.get('decision') or {}).get('approve') for item in faxes))
        if self.fax_review_only(run) and not approved:
            return False
        if budget_paused and not approved:
            return False
        if budget_paused and not state.get('budget_paused'):
            state = await run_blocking(self.checkpoint, ident, budget_paused=True)
        await self.require_binding(run)
        await run_blocking(self.require_copy, run)
        from .native_recovery import reconcile
        def has_pending_native():
            with self.store.read() as db:
                return db.execute("SELECT 1 FROM commands WHERE run_id=? AND status NOT IN ('done','recoverable_wait','recoverable_read') LIMIT 1", (ident,)).fetchone() is not None
        pending_native = await run_blocking(has_pending_native)
        if pending_native and not (self.providers.tasks.get(ident) and not self.providers.tasks[ident].done()):
            await self.tools.sandbox.start(run)
            await reconcile(self, run)
        if not budget_paused and state['phase'] == 'source':
            await run_blocking(self.set_status, run, 'waiting_input')
            return False
        if not approved and not model_busy and enabled(run) and run['provider'] == 'gemini':
            manager = await run_blocking(self.providers.for_run, ident) or self.providers
            saved_model = await run_blocking(manager.state, ident)
            if (saved_model and saved_model.get('pending')
                    and saved_model['index'] + 1 < len(saved_model['calls'])
                    and all(call['name'] == 'request_fax_approval' for call in saved_model['calls'])):
                await run_blocking(self.set_status, run, 'reconciliation_required')
                await self.providers.resume(ident)
                return True
        if not approved and not model_busy and any(item['state'] in ('pending','processing') for item in faxes):
            await self.tools.faxes.refresh(run)
            faxes = await run_blocking(self.tools.faxes.items, ident)
        corrections = [item for item in faxes if item['state'] == 'needs_correction']
        if not approved and not model_busy and corrections:
            message = '\n'.join(item['fax_id'] + ': ' + item['decision']['message'] for item in corrections)
            await self.continue_model(run, '利用者の訂正依頼を反映してください。既存の承認と原本は保持してください。\n' + message)
            return True
        if (not approved and not model_busy and state['phase']=='approval' and any(item['state']=='awaiting_approval' for item in faxes)
                and any(item['state'] not in ('awaiting_approval','approved','completed') for item in faxes)):
            await self.continue_model(run, '提示済みの確認案と利用者の回答は保持してください。残るFAXの処理状況を取得し、未提示の確認案だけ準備してください。利用者の承認を代行しないでください。')
            return True
        if not approved and review and review['state']=='needs_correction' and state.get('correction_review_id') != review['id'] and state['phase'] not in ('correction','shift_adjustment','question'):
            if await run_blocking(self.decision_ready, ident, False, review_id=review['id'], schedule=False):
                await self.kick_many([ident])
            return True
        all_faxes_approved = bool(faxes) and all(item['state'] in ('approved', 'completed') and (item.get('decision') or {}).get('approve') for item in faxes)
        if approved or all_faxes_approved:
            if model_busy:
                return True
            await run_blocking(self.checkpoint, ident, phase='saving')
            # A saved approval/phase survives gateway restarts. The command ledger
            # still refuses any mutation whose result is unknown.
            await run_blocking(self.activate, run)
            await self.tools.sandbox.start(await run_blocking(self.store.get, ident))
            # Model work is quiescent. Fetch its receipts while the independent
            # native commands run, but settle charges only after completion.
            gemini = getattr(self.providers, 'gemini', None) if run.get('provider') == 'gemini' else None
            usage = (asyncio.create_task(gemini.fetch_usage(ident))
                     if gemini and run.get('session_id') else None)
            try:
                await self.complete(await run_blocking(self.store.get, ident), review)
                await self.release_completed(await run_blocking(self.store.get, ident))
                await run_blocking(self.checkpoint, ident, phase='completed')
            except BaseException:
                if usage is not None:
                    usage.cancel()
                    await asyncio.gather(usage, return_exceptions=True)
                raise
            try:
                if not (await run_blocking(self.store.get, ident))['session_id'] and not await run_blocking(self.store.events, ident, kinds=('gemini_dispatch', 'agent.custom_tool_use')):
                    await run_blocking(self.store.release_unstarted_model, ident, run['generation'])
                    await run_blocking(self.store.event, ident, 'business_no_model_usage', {'reason': 'モデル接続を開始せず正規APIだけで業務完了'})
                elif usage is not None:
                    await gemini.refresh_usage(ident, release=True, terminal_generation=run['generation'],
                                               receipts=await usage)
                else:
                    await self.providers.refresh_usage(ident, release=True, terminal_generation=run['generation'])
            except Exception:
                await run_blocking(self.store.event, ident, 'business_accounting_pending', {'message': '業務は完了。モデル料金の照合は管理画面で継続します。'})
            return False
        recovered = {event['payload']['review_id'] for event in await run_blocking(self.store.events, ident, kinds=('business_recognition_applied',))}
        if review and review['state'] == 'approved' and run['task_id'] == 'hospital_review_faxes' and review['id'] not in recovered:
            if model_busy:
                return True
            # Recognition recovery is one approval, quantities/output are another.
            await self.apply_recovery(run, review)
            return True
        if review and review['state'] == 'awaiting_approval' or any(item['state'] == 'awaiting_approval' for item in faxes):
            await run_blocking(self.activate, run)
            return await self.wait_for_input(ident, state, 'approval')
        if run['status'] == 'waiting_input' and await run_blocking(self.store.pending_question, ident):
            return await self.wait_for_input(ident, state)
        if model_busy:
            return True
        if run['status'] == 'waiting_input' and state['phase'] in ('analysing', 'checking'):
            await self.continue_idle_model(run)
            return True
        if state['phase'] == 'correction':
            if not run['session_id']:
                await run_blocking(self.activate, run)
                await run_blocking(self.checkpoint, ident, phase='analysing')
                await self.providers.start(await run_blocking(self.store.get, ident))
                return True
            await self.continue_model(run, review['decision']['message'] if review and review.get('decision') else '回答した内容を反映し、次の対象の確認を続けてください。')
            return True
        if state['phase'] == 'shift_adjustment':
            await self.tools.sandbox.start(run)
            await run_blocking(self.activate, run)
            from .workflow_completion import OperatorWait
            try:
                result = await self.shift_questions.advance(await run_blocking(self.store.get, ident))
            except OperatorWait as wait:
                result = wait.result
            if result is True:
                await run_blocking(self.checkpoint, ident, phase='preparing')
                return True
            return await self.wait_for_input(ident, state)
        if state['phase'] == 'preparing':
            await self.tools.sandbox.start(run)
            await run_blocking(self.activate, run)
            run = await run_blocking(self.store.get, ident)
            from .fax_preparation import can_prepare_review, enabled, prepare
            checked = {}
            if (run['task_id'] == 'hospital_review_faxes' and not enabled(run)
                    and not run.get('session_id') and not review
                    and await can_prepare_review(self.tools, run, checked=checked)):
                await run_blocking(self.checkpoint, ident, fax_harness=2)
                run = await run_blocking(self.store.get, ident)
            if enabled(run) and not await prepare(self, run, checked=checked):
                return True
            if await self.choose_layout(run):
                return False
            if self.tools.faxes.active(run):
                if not enabled(run):
                    await self.tools.faxes.refresh(run)
                if not (await run_blocking(self.tools.faxes.items, ident)):
                    await self.call(run, 'complete_fax_work', {}, 'business:empty-faxes')
                    await self.release_completed(await run_blocking(self.store.get, ident))
                    await run_blocking(self.checkpoint, ident, phase='completed')
                    await run_blocking(self.store.release_unstarted_model, ident, run['generation'])
                    return False
            if CONTRACTS[run['task_id']].prepare != 'agent':
                result = await self.prepare_selected(run)
                return await self.wait_for_input(ident, state, 'question' if result.get('waiting_input') else 'approval')
            await run_blocking(self.checkpoint, ident, phase='analysing')
            await self.providers.start(run)
            return True
        if run['status'] == 'reconciliation_required' or state['phase'] == 'checking':
            await run_blocking(self.set_status, run, 'reconciliation_required')
            await run_blocking(self.checkpoint, ident, phase='checking')
            await self.providers.resume(ident)
            return True
        if (await run_blocking(self.state, ident))['epoch'] != state['epoch']:
            return True
        raise MissingInput(state['epoch'])

    async def apply_recovery(self, run, review):
        from .fax_workflow import digest
        for index, action in enumerate(review['actions']):
            if digest(action) not in (await run_blocking(self.tools.flow.review, run['id']))['applied']:
                await self.call(run, action['operation'], {'parameters': {**action['parameters'], 'reason': '利用者が原本と照合し承認した復旧内容'}}, 'business:recovery:' + review['id'] + ':' + str(index))
        await run_blocking(self.checkpoint, run['id'], phase='correction')
        await run_blocking(self.store.event, run['id'], 'business_recognition_applied', {'review_id': review['id']})
        await self.continue_model(await run_blocking(self.store.get, run['id']), '承認された原本・認識の復旧を保存しました。各FAXの数量確認を提出してください。')

    async def drive(self, ident):
        while not self.closed:
            try:
                if not await self.advance(ident):
                    return
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from .recovery import RecoveryPending
                from .workflow_completion import BusinessInputRequired
                state = await run_blocking(self.state, ident)
                if isinstance(exc, BusinessInputRequired):
                    run = await run_blocking(self.store.get, ident)
                    if self.tools.faxes.active(run):
                        blocked = await run_blocking(self.store.latest_event, ident, 'fax_completion_blocked')
                        if blocked:
                            await run_blocking(self.checkpoint, ident, phase='fax_input', block_id=blocked['id'],
                                               attempts=0, next_attempt=0, expected_epoch=state.get('epoch'))
                            return
                attempt = state.get('attempts', 0) + 1
                delay = min(300, 15 * 2 ** min(attempt, 4))
                retryable = isinstance(exc, (RecoveryPending, httpx.TransportError, TimeoutError, ConnectionError)) or isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                expected = exc.epoch if isinstance(exc, MissingInput) else None
                saved = await run_blocking(self.checkpoint, ident, expected_epoch=expected, phase='support', resume_phase=state.get('resume_phase') if state['phase']=='support' else state['phase'], attempts=attempt, next_attempt=time.time() + delay, retryable=retryable)
                if expected is not None and saved.get('epoch') != expected:
                    continue
                await run_blocking(self.store.event, ident, 'business_support', {'class': type(exc).__name__, 'message': str(exc) if isinstance(exc, (ValueError, Conflict)) else '処理結果が未確定です。依頼の履歴と業務データを照合してください。'})
                if isinstance(exc,BusinessInputRequired):
                    await run_blocking(self.checkpoint,ident,attempts=4,next_attempt=0)
                    return
                if attempt >= 4 and not retryable:
                    return
                await asyncio.sleep(delay)

    def source_ready(self, run, *, schedule=True):
        with self.store.tx() as db:
            current = db.execute('SELECT generation,status,task_inputs FROM runs WHERE id=?', (run['id'],)).fetchone()
            if current['generation'] != run['generation'] or current['status'] != 'waiting_input':
                raise Conflict('依頼は開始済み、または停止・変更されています')
            context = json.loads(current['task_inputs'])
            if context['business_workflow']['phase'] != 'source':
                raise Conflict('原本を待っている依頼ではありません')
            context['business_workflow']['phase'] = 'preparing'
            db.execute("UPDATE runs SET task_inputs=?,status='preparing',updated=? WHERE id=?",
                       (json.dumps(context, ensure_ascii=False), now(), run['id']))
        if schedule:
            self.kick(run['id'])

    def consume_correction(self, run, review_id):
        from .shift_questions import SHIFT_TASKS
        ident = run['id']
        # The old review remains visible until its replacement is ready. Commit
        # its answer and cursor together so a restart cannot enqueue it twice.
        with self.store.tx() as db:
            current = db.execute('SELECT generation,status,task_inputs FROM runs WHERE id=?', (ident,)).fetchone()
            if current['generation'] != run['generation'] or current['status'] != run['status']:
                return False
            row = db.execute('SELECT payload FROM task_reviews WHERE run_id=?', (ident,)).fetchone()
            review = json.loads(row['payload']) if row else None
            if not review or review['id'] != review_id or review['state'] != 'needs_correction':
                return False
            context = json.loads(current['task_inputs'])
            state = context['business_workflow']
            if state.get('correction_review_id') == review_id:
                return False
            state['correction_review_id'] = review_id
            shift = run['task_id'] in SHIFT_TASKS
            answered = False
            if shift:
                question = 'review:' + review_id
                # Older runs recorded the answer without a cursor.
                answered = any(json.loads(event['payload']).get('question_id') == question for event in
                               db.execute("SELECT payload FROM events WHERE run_id=? AND kind='business_shift_answer'", (ident,)))
                if not answered:
                    answer = {'question_id': question, 'choice': {'action': 'parse', 'text': review['decision']['message']}}
                    db.execute('INSERT INTO events(run_id,provider_id,kind,payload,created) VALUES(?,?,?,?,?)',
                               (ident, 'business_shift_answer:' + question, 'business_shift_answer', json.dumps(answer, ensure_ascii=False), now()))
            if not answered:
                state.update(phase='shift_adjustment' if shift else 'correction', epoch=state['epoch'] + 1)
            db.execute('UPDATE runs SET task_inputs=?,updated=? WHERE id=?', (json.dumps(context, ensure_ascii=False), now(), ident))
        self.store.event(ident, 'business_progress', {'phase': state['phase']})
        return True

    def decision_ready(self, ident, approve, *, review_id=None, schedule=True):
        run = self.store.get(ident)
        if run['status'] in ('completed', 'stopped', 'rolled_back', 'stop_pending', 'rollback_stop_pending', 'stopping'):
            return False
        if not approve and review_id is not None:
            if not self.consume_correction(run, review_id):
                return False
        elif not approve:
            self.checkpoint(ident, phase='correction', epoch=self.state(ident).get('epoch', 0) + 1)
        elif self.tools.faxes.active(run) and self.state(ident).get('phase') in ('fax_input', 'support') and approve:
            if all(item['state'] in ('approved', 'completed') for item in self.tools.faxes.items(ident)):
                self.begin_reconciliation(run)
        elif self.tools.faxes.active(run) and not all(item['state'] in ('approved', 'completed') for item in self.tools.faxes.items(ident)):
            self.checkpoint(ident, phase='correction')
        if schedule:
            self.kick(ident)
        return True

    def projection(self, run, review=None, faxes=(), *, question=..., awaiting_fax=None, detail=False):
        if not owned(run):
            return {'state': 'completed' if run['status'] == 'completed' else 'archived', 'title': '作業が完了しました' if run['status'] == 'completed' else '以前の試用記録', 'message': '過去の作業記録です。実行状況の確認は管理者が対応します。', 'next_action': 'none'}
        state = run['task_inputs']['business_workflow']
        phase = state['phase']
        if run['status'] == 'completed':
            status, title, message, action = 'completed', '作業が完了しました', '承認した内容の保存と、必要な出力の確認が完了しました。', 'outputs'
        elif run['status'] in ('stop_pending', 'rollback_stop_pending', 'stopping'):
            status, title, message, action = 'archived', '停止の確認が必要です', 'この依頼は処理を続けません。業務側の停止が確認できれば、料金が未確定でも予約枠は解放されます。', 'none'
        elif run['status'] in ('stopped', 'rolled_back'):
            status, title, message, action = 'archived', '作業を停止しました', 'この依頼は処理を続けません。実行履歴は保持されています。', 'none'
        elif run['status'] == 'preparing' and run['domains'] == ['school-lunch']:
            status, title, message, action = 'working', '学校給食の作業データを準備しています', 'この依頼専用のコピーを保存しています。準備が終わるまで原本添付やAI処理は開始しません。', 'none'
        elif phase == 'fax_input':
            status, title, message, action = 'review', '注文の修正内容を確認してください', '不足項目を入力すると、この依頼を続行します。', 'correct'
        elif self.budget_paused(run):
            review_ready = (review and review['state'] == 'awaiting_approval' and run['task_id'] != 'hospital_review_faxes'
                            or (any(item['state'] == 'awaiting_approval' for item in faxes) if awaiting_fax is None else awaiting_fax))
            status, title, message, action = 'budget_paused', '依頼のAI利用上限に達しました', '確認案の承認と、必要な承認がそろった作業の保存・出力は追加のAI呼出しなしで続けられます。AIが必要な作業は停止しています。', 'approve' if review_ready else 'reconcile'
        elif phase == 'source' and run['status'] == 'waiting_input':
            status, title, message, action = 'source', '原本を添付してください', '選択した学校・対象月の献立・調理手配書を添付してください。', 'source'
        elif phase == 'support' or run['status'] in ('reconciliation_required', 'failed'):
            status, action = 'checking', 'none'
            if run['status'] == 'failed' or (phase == 'support' and state.get('attempts', 0) >= 4 and not state.get('retryable')):
                title = '作業を続けられませんでした'
                message = '同じ依頼を再送せず、管理者にこの依頼の状況を確認してください。'
            else:
                title = '処理結果を確認しています'
                message = '同じ依頼を再送せずにお待ちください。作業一覧から進み具合を確認できます。'
        elif review and review['state'] == 'awaiting_approval' or (any(item['state'] == 'awaiting_approval' for item in faxes) if awaiting_fax is None else awaiting_fax):
            status, title, message, action = 'review', '内容を確認してください', '内容がよければ承認してください。その後は保存・帳票作成まで自動で進みます。', 'approve'
        elif run['status'] == 'waiting_input' and (self.store.pending_question(run['id']) if question is ... else question):
            status, title, message, action = 'question', 'この質問にお答えください', '表示された選択肢または入力欄で回答すると、続きの作業へ進みます。', 'answer'
        else:
            status, title, message, action = 'working', '保存・帳票作成を進めています' if phase == 'saving' else '訂正内容を反映しています' if phase == 'correction' or review and review['state']=='needs_correction' else '作業を進めています', '確認が必要になったら、ここに質問や確認する内容が表示されます。', 'none'
        if (detail and status in ('checking', 'budget_paused') and not awaiting_fax
                and not (review and review['state'] == 'awaiting_approval')):
            receipt = {'answer': '質問への回答', 'approval': '承認の記録', 'correction': '訂正依頼'}.get(
                self.store.last_operator_input(run['id']))
            if receipt:
                message = f'{receipt}を保存しました。' + message
        issues = []
        fixes = {}
        if (detail and ((phase == 'support' and status == 'checking') or (phase == 'fax_input' and status == 'review'))
                and run['task_id'] in ('hospital_pending_faxes', 'hospital_review_faxes')):
            support = self.store.latest_event(run['id'], 'business_support') if phase == 'support' else None
            failure = support['payload'] if support else {}
            if phase == 'fax_input' or failure.get('class') == 'BusinessInputRequired':
                blocked = self.store.latest_event(run['id'], 'fax_completion_blocked')
                if blocked and (blocked['id'] == state.get('block_id') if phase == 'fax_input' else blocked['id'] < support['id']):
                    from .fax_guidance import fax_guidance, registration_names
                    names = registration_names(blocked['payload']['items'])
                    if names:
                        registered = {event['payload']['name'].strip() for event in self.store.events(
                            run['id'], kinds=('trial_provisional_menu_amount','fax_registered_menu_amount'))
                            if event['id'] > blocked['id']}
                        names = [name for name in names if name not in registered]
                    fixes = {'block_id': blocked['id'], 'menu_names': names}
                    issues = fax_guidance(blocked['payload']['items'])
                    if issues:
                        title = '注文の確定前に修正が必要です'
                        message = '下の対象と不足項目を確認してください。同じ依頼を新規に送る必要はありません。'
            elif '対象業務を操作できるSAWAアカウントではありません' in failure.get('message', ''):
                title = '病院注文の利用権限を確認できません'
                message = '依頼を作成したアカウントでログインし直してください。病院注文が表示されない場合は管理者に利用権限の確認を依頼してください。'
            elif '承認後にFAXの正本または版が変わりました' in failure.get('message', ''):
                title = '承認後に注文が更新されています'
                message = '最新の注文とFAX原本を照合してください。古い確認案は再送せず、管理者にこの依頼の再照合を依頼してください。'
        guidance = REVIEW_ONLY.get(run['task_id'])
        if guidance and not issues:
            if status == 'review':
                message = guidance[0]
            elif status == 'working' and phase == 'saving':
                title = guidance[1]
            elif status == 'completed':
                message = guidance[2]
        return {**({'issues': issues, **fixes} if issues else {}), 'state': status, 'title': title, 'message': message, 'next_action': action, 'deliverables': list(CONTRACTS[run['task_id']].deliverables)}
