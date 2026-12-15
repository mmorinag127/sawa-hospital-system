"""Restart recovery uses provider history and durable receipts, never guessed replay."""
import asyncio
import json
from urllib.parse import quote

from .store import Conflict, billing_month, now
from .sandbox import run_blocking
from .gemini import command_identity, function_result
from .conversation import record_question_receipt
from .catalog import OPERATIONS, READ_ONLY_WAITS


class RecoveryPending(Conflict):
    """Remote state is known, but is still settling; history may be read again."""


class Recovery:
    def __init__(self, providers):
        self.providers = providers
        self.store = providers.store

    async def resume(self, ident):
        manager = await run_blocking(self.providers.for_run, ident) or self.providers
        task = manager.tasks.get(ident)
        if task and not task.done():
            raise Conflict('既に処理中です')
        async with manager.tools.lock(ident):
            run = await run_blocking(self.store.get, ident)
            from .business_workflow import BusinessWorkflow
            from .fax_preparation import enabled
            if BusinessWorkflow.fax_review_only(run):
                raise Conflict('追加AIなしの確認を開き直してください')
            paused = BusinessWorkflow.budget_paused(run)
            if (run['status'] not in ('reconciliation_required', 'budget_reached')
                    or paused and not (enabled(run) and run['provider'] == 'gemini')):
                raise Conflict('結果照合が必要な依頼だけ再開できます')
            paid_reviews_only = enabled(run) and run['provider'] == 'gemini' and (paused or run['spent'] >= run['cap'] or run['reserved'] <= 0)
            if run['month'] != billing_month() or (not paid_reviews_only and (run['spent'] >= run['cap'] or run['reserved'] <= 0)):
                raise Conflict('実行月・利用上限・予約額を確認してください')
            if not run['session_id']:
                raise Conflict('接続先の実行IDが未確定です。再送せず予約額を保持します')
            if manager.tools.authorization_validator:
                await manager.tools.authorization_validator(run)
            # Reject changed bindings synchronously, before marking the run as
            # running. Otherwise the business driver repeatedly starts a task
            # that fails asynchronously before its first provider request.
            if await run_blocking(self.store.latest_event, ident, 'execution_binding'):
                from .execution_binding import record
                from .managed import SYSTEM
                await run_blocking(record, self.store, manager.tools, run, SYSTEM)
            # A provider call can outlive a process. Never infer that an unfinished
            # mutation failed merely because this process no longer owns its task.
            def pending_commands():
                with self.store.read() as db:
                    return list(db.execute("SELECT id,request FROM commands WHERE run_id=? AND status!='done'", (ident,)))
            pending = await run_blocking(pending_commands)
            safe_waits = [row for row in pending if json.loads(row['request']).get('name') in READ_ONLY_WAITS]
            safe_reads = [row for row in pending if
                          (operation := OPERATIONS.get(json.loads(row['request']).get('name'))) and operation.method == 'GET']
            safe_reviews = [row for row in pending if enabled(run) and run['provider'] == 'gemini'
                            and json.loads(row['request']).get('name') == 'request_fax_approval']
            if len(pending) != len(safe_waits) + len(safe_reads) + len(safe_reviews):
                raise Conflict('実行結果が未確定の命令があります。業務更新を再送せず履歴を保持します')
            directory = manager.sandbox.path(ident)
            if manager.sandbox.durable_store is not None:
                await run_blocking(manager.sandbox.durable_store.require_working_copy, ident)
            if getattr(manager.sandbox, 'direct', False):
                manager.sandbox.check_binding(run)
            for domain in (() if getattr(manager.sandbox, 'direct', False) else run['domains']):
                if not (directory / 'data' / domain / 'database.sqlite3').is_file():
                    raise Conflict('保存済みの業務データがありません。初期データへの置換は行いません')
            if run.get('task_id') == 'lunch_daily_bundle' and run['status'] == 'reconciliation_required':
                business = getattr(manager.tools, 'business', None)
                if business is not None:
                    await run_blocking(business.recover_layout_answer, run)
                    run = await run_blocking(self.store.get, ident)
            if run['provider'] == 'gemini':
                plan = await self.gemini(manager, run)
            else:
                plan = await self.claude(manager, run)
            current = await run_blocking(self.store.get, ident)
            if current['generation'] != run['generation'] or current['status'] != run['status']:
                raise Conflict('照合中に依頼が停止または変更されました')
            exhausted = paused or current['spent'] >= current['cap'] or current['reserved'] <= 0
            if exhausted and not (enabled(run) and run['provider'] == 'gemini'):
                raise Conflict('照合した利用料金が実行上限に達しています。処理を再開しません')
            if safe_reviews or exhausted:
                state = plan.get('state') or {}
                calls = state.get('calls') or []
                if (not enabled(run) or run['provider'] != 'gemini' or plan['waiting']
                        or not calls or any(call['name'] != 'request_fax_approval' for call in calls)):
                    raise Conflict('追加推論なしで処理できる受信済み確認案を照合できません')
                for row in safe_reviews:
                    request = json.loads(row['request'])
                    if not any(row['id'] == command_identity(state['interaction'], call['id'])
                               and request == {'name':call['name'], 'arguments':call['arguments']} for call in calls):
                        raise Conflict('未確定の確認案と接続先の命令が一致しません')
            if exhausted and not (enabled(run) and run['provider'] == 'gemini' and plan.get('state')):
                raise Conflict('照合した利用料金が実行上限に達しています。処理を再開しません')
            if plan['waiting']:
                name, result = plan['question']
                from .business_contracts import owned
                replies = [event['payload'] for event in await run_blocking(self.store.events, ident) if event['kind'] == 'operator_reply' and event['payload'].get('question_id') == result.get('command_id')]
                if owned(run) and replies:
                    # Provider history proves this tool call remains unanswered.
                    # Reuse the already accepted business answer, never ask again.
                    await run_blocking(self.store.update, ident, expected_generation=run['generation'], status='running')
                    await run_blocking(self.store.event, ident, 'business_answer_recovery', {'question_id': result['command_id']})
                    await manager.follow(ident, {'type': 'user.custom_tool_result', 'custom_tool_use_id': result['command_id'], 'content': [{'type': 'text', 'text': json.dumps({'previous_result': result, 'operator_reply': replies[-1]['message']}, ensure_ascii=False)}]})
                    return await run_blocking(self.store.get, ident)
                await run_blocking(record_question_receipt, self.store, ident, name, result)
                await run_blocking(self.store.update, ident, expected_generation=run['generation'], status='waiting_input')
                await run_blocking(self.store.event, ident, 'recovery', {'status': 'waiting_input', 'generation': run['generation']})
                return await run_blocking(self.store.get, ident)
            await manager.sandbox.start(run)
            current = await run_blocking(self.store.get, ident)
            if current['generation'] != run['generation'] or current['status'] != run['status']:
                await manager.sandbox.stop(ident, expected_generation=run['generation'])
                raise Conflict('再開前に依頼が停止または変更されました')
            def mark_recoverable():
                with self.store.tx() as db:
                    for row in safe_waits:
                        db.execute("UPDATE commands SET status='recoverable_wait' WHERE run_id=? AND id=? AND status!='done'", (ident, row['id']))
                    for row in safe_reads:
                        db.execute("UPDATE commands SET status='recoverable_read' WHERE run_id=? AND id=? AND status!='done'", (ident, row['id']))
                    for row in safe_reviews:
                        db.execute("UPDATE commands SET status='recoverable_review' WHERE run_id=? AND id=? AND status!='done'", (ident, row['id']))
            await run_blocking(mark_recoverable)
            if plan.get('retry_incomplete'):
                # The provider proved the old inference ended with no function
                # calls. Retain its usage/history, change no native receipt,
                # and issue a single lower-thinking attempt on this same copy.
                def activate_retry():
                    with self.store.tx() as db:
                        saved = db.execute('SELECT generation,status,session_id FROM runs WHERE id=?', (ident,)).fetchone()
                        if (saved['generation'] != run['generation'] or saved['status'] != 'reconciliation_required'
                                or saved['session_id'] != run['session_id']):
                            raise Conflict('再開前に依頼が停止または変更されました')
                        db.execute("UPDATE runs SET status='running',session_id=NULL,updated=? WHERE id=?", (now(), ident))
                        for kind, payload in (('gemini_binding', plan['pin']),
                                ('gemini_incomplete_retry', {'interaction':run['session_id'],
                                    'generation':run['generation'], 'thinking_level':'low'})):
                            db.execute('INSERT INTO events(run_id,kind,payload,created) VALUES(?,?,?,?)',
                                (ident,kind,json.dumps(payload),now()))
                await run_blocking(activate_retry)
                await run_blocking(manager.tools.business.checkpoint, ident, phase='analysing', attempts=0)
                await manager.start(await run_blocking(self.store.get, ident))
                return await run_blocking(self.store.get, ident)
            if exhausted and plan.get('reviews_complete'):
                await run_blocking(manager.checkpoint, ident, plan['state'])
                await run_blocking(manager.tools.business.checkpoint, ident, phase='approval', budget_paused=True)
                if run['status'] != 'budget_reached':
                    await run_blocking(self.store.update, ident, expected_generation=run['generation'], status='budget_reached')
                return await run_blocking(self.store.get, ident)
            if exhausted:
                await run_blocking(manager.tools.business.checkpoint, ident, budget_paused=True)
            await run_blocking(self.store.update, ident, expected_generation=run['generation'], status='running')
            await run_blocking(self.store.event, ident, 'recovery', {'status': 'running', 'generation': run['generation']})
            if run['provider'] == 'gemini':
                await run_blocking(manager.checkpoint, ident, plan['state'])
                if plan.get('reviews_complete'):
                    await run_blocking(manager.tools.business.checkpoint, ident, phase='approval')
                    return await run_blocking(self.store.get, ident)
                manager.tasks[ident] = asyncio.create_task(manager.consume_gemini(ident, run['generation'], plan['state'], None))
            else:
                manager.tasks[ident] = asyncio.create_task(manager.consume(ident, plan['stream'], replay=plan['replay']))
            return await run_blocking(self.store.get, ident)

    def waiting(self, ident, command):
        events = self.store.events(ident, kinds=('operator_reply', 'operator_wait'))
        from .business_contracts import owned
        if owned(self.store.get(ident)) and any(event['kind'] == 'operator_reply' and event['payload'].get('question_id') == command for event in events):
            # The caller has proved this exact call is still unanswered remotely.
            # Its local answer may have been saved after the waiting event.
            return any(event['kind'] == 'operator_wait' and event['payload']['command_id'] == command for event in events)
        last_reply = max((e['id'] for e in events if e['kind'] == 'operator_reply'), default=0)
        return any(e['id'] > last_reply and e['kind'] == 'operator_wait' and
                   e['payload']['command_id'] == command for e in events)

    def verify_receipt(self, ident, command, name, arguments):
        # Match the same typed defaults used by the MCP wrappers, rather than
        # comparing the model's abbreviated input with the expanded receipt.
        arguments = dict(arguments)
        if 'parameters' in arguments:
            from .tools import Arguments
            arguments['parameters'] = Arguments.model_validate(arguments['parameters']).model_dump()
        if name == 'ask_operator':
            arguments['options'] = arguments.get('options') or []
        if name == 'ask_lunch_process_question':
            arguments.setdefault('restart', False)
        with self.store.read() as db:
            row = db.execute('SELECT request,status,result FROM commands WHERE run_id=? AND id=?', (ident, command)).fetchone()
        if not row or row['status'] != 'done' or json.loads(row['request']) != {'name': name, 'arguments': arguments}:
            raise Conflict('保存済み質問の命令・結果を照合できません')
        result = json.loads(row['result'])
        if not (result.get('waiting_input') or result.get('needs_operator_confirmation')):
            raise Conflict('質問待ちの結果が一致しません')
        return result

    async def gemini(self, manager, run):
        ident = run['id']
        if manager.unsettled(ident):
            raise Conflict('Geminiの送信結果が未確定です。再送せず予約額を保持します')
        value = await manager.request('GET', '/' + quote(run['session_id'], safe=''))
        if value.get('id') != run['session_id']:
            raise Conflict('接続先の実行IDが一致しません')
        if value.get('status') in ('in_progress', 'queued'):
            raise RecoveryPending('接続先の処理を照合中です')
        if value.get('status') == 'incomplete':
            from .fax_preparation import enabled
            pin = await run_blocking(manager.pin, ident)
            items = await run_blocking(manager.tools.faxes.items, ident)
            if (not enabled(run) or pin.get('thinking_level') == 'low'
                    or self.store.latest_event(ident, 'gemini_incomplete_retry')
                    or any(step.get('type') == 'function_call' for step in value.get('steps', []))
                    or not items or any(item['state'] != 'ready' or item['review'] or item['decision'] for item in items)
                    or manager.state(ident) is not None):
                raise Conflict('不完了応答の未実行条件を確認できません。業務操作を再送しません')
            await run_blocking(manager.record_usage, ident, value)
            return {'waiting':False, 'retry_incomplete':True, 'pin':{**pin,'thinking_level':'low',
                'max_output_tokens':min(65536, pin['max_output_tokens'] * 2)}}
        if value.get('status') not in ('requires_action', 'completed'):
            raise Conflict('接続先の結果を確定できません。保存済み内容を管理者が確認します')
        manager.record_usage(ident, value)
        calls = [s for s in value.get('steps', []) if s.get('type') == 'function_call']
        if not calls:
            raise Conflict('再開対象の命令・質問がありません。結果照合の状態を保持します')
        if len({c['id'] for c in calls}) != len(calls):
            raise Conflict('接続先の命令IDが重複しています')
        state = manager.state(ident)
        if state and state['interaction'] == value['id']:
            if state['calls'] != calls:
                raise Conflict('保存済み命令と接続先の命令が一致しません')
            if type(state.get('index')) is not int or not 0 <= state['index'] <= len(calls) or len(state.get('results', [])) != state['index']:
                raise Conflict('保存済みの処理位置を照合できません')
        else:
            state = {'interaction': value['id'], 'calls': calls, 'results': [], 'index': 0, 'pending': None}
        if state.get('pending'):
            if state['index'] >= len(calls):
                raise Conflict('質問の処理位置が不正です')
            call = calls[state['index']]
            command = command_identity(value['id'], call['id'])
            if command != state['pending']:
                raise Conflict('保存済みの質問と接続先の命令が一致しません')
            from .fax_preparation import enabled
            if enabled(run) and call['name'] == 'request_fax_approval':
                with self.store.read() as db:
                    row = db.execute('SELECT request,status,result FROM commands WHERE run_id=? AND id=?', (ident,command)).fetchone()
                if (not row or row['status'] != 'done' or json.loads(row['request']) !=
                        {'name':call['name'],'arguments':call['arguments']}):
                    raise Conflict('保存済み確認案の命令と応答を照合できません')
                result = json.loads(row['result'])
                waits = self.store.events(ident,kinds=('business_model_wait',))
                if not any(e['payload'] == {'command_id':command,'result':result} for e in waits):
                    raise Conflict('保存済み確認案の業務停止位置を照合できません')
                state['results'].append({'type':'function_result','call_id':call['id'],'name':call['name'],
                    'result':function_result([{'type':'text','text':json.dumps(result,ensure_ascii=False)}])})
                state['index'] += 1
                state['pending'] = None
                return {'waiting':False,'state':state,'reviews_complete':state['index']==len(calls)}
            if not await run_blocking(self.waiting, ident, command):
                raise Conflict('保存済みの質問と接続先の命令が一致しません')
            result = await run_blocking(self.verify_receipt, ident, command, call['name'], call['arguments'])
            return {'waiting': True, 'question': (call['name'], result)}
        return {'waiting': False, 'state': state}

    async def claude(self, manager, run):
        api = manager.api()
        session = await api.retrieve(run['session_id'])
        if getattr(session, 'id', None) != run['session_id']:
            raise Conflict('ClaudeのセッションIDが一致しません')
        if session.status != 'idle':
            if session.status == 'terminated':
                raise Conflict('Claudeの実行は終了しています。保存済み内容を管理者が確認します')
            raise RecoveryPending('Claudeの処理を照合中です')
        if session.usage is None:
            raise RecoveryPending('Claudeの利用料金が未確定です。予約額を保持します')
        await run_blocking(self.store.usage, run['id'], session.usage.model_dump(mode='json'))
        history = [e async for e in api.events.list(run['session_id'], order='asc')]
        values = [e.model_dump(mode='json') for e in history]
        sent = {e['custom_tool_use_id'] for e in values if e['type'] == 'user.custom_tool_result'}
        calls = [e for e in values if e['type'] == 'agent.custom_tool_use' and e['id'] not in sent]
        if len(calls) > 1:
            raise Conflict('未応答の命令が複数あります。接続先の履歴を確認してください')
        if not calls:
            raise Conflict('再開対象の命令がありません。未確定の送信を再送せず履歴を保持します')
        if await run_blocking(self.waiting, run['id'], calls[0]['id']):
            result = await run_blocking(self.verify_receipt, run['id'], calls[0]['id'], calls[0]['name'], calls[0]['input'])
            return {'waiting': True, 'question': (calls[0]['name'], result)}
        class RecoveredStream:
            async def __aenter__(self):
                self.future = await api.events.stream(run['session_id'])
                await self.future.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self.future.__aexit__(*args)

            async def __aiter__(self):
                pending_ids = {e['id'] for e in calls}
                for event in history:
                    if event.id in pending_ids:
                        yield event
                async for event in self.future:
                    yield event

        return {'waiting': False, 'stream': RecoveredStream(), 'replay': {e['id'] for e in calls}}
