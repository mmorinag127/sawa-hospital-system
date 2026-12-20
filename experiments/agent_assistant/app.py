"""Local trial API. Start with python -m experiments.agent_assistant.app."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from functools import wraps
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlparse
from typing import Literal

import httpx

from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from .providers import Providers, LABELS
from .mcp_server import build_mcp
from .sandbox import Sandbox, run_blocking, settle_process_task
from .store import Store, Conflict, MonthlyBudgetConflict
from .tools import Tools
from .tasks import TASKS, public_tasks
from .conversation import conversation, pending_question, business_conversation


def _complete_request(function):
    @wraps(function)
    async def wrapped(*args, **kwargs):
        result, cancelled = await settle_process_task(asyncio.create_task(function(*args, **kwargs)))
        if cancelled is not None:
            raise cancelled
        return result
    return wrapped


def trial_cookie_name(request):
    # Cookies are scoped by host, not TCP port. Keep simultaneously opened
    # localhost previews from replacing one another's authentication token.
    return 'sawa_trial_'+str(request.url.port or 80)


class HistoryRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[StrictStr] = Field(min_length=1, max_length=100)


class NewRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=8, max_length=128)
    direct_approval: dict | None = None
    pending_selection: str | None = None
    task_id: str | None = None
    selection_id: str | None = None
    target_keys: list[str] = Field(default_factory=list)
    layout_id: int | None = None
    instruction: str = Field(default="", max_length=20000)
    domains: list[str] = Field(default_factory=list)
    cap_cents: StrictInt | None = Field(default=None, ge=1, le=100000)
    hospital_source_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class HospitalSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    uri: str = Field(max_length=1024)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class TargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs: dict = Field(default_factory=dict)


class TargetLookupRequest(TargetRequest):
    request_key: str = Field(min_length=8, max_length=128, pattern=r'^[a-zA-Z0-9_-]+$')


class FaxDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_id: str
    approve: bool
    message: str = Field(default="", max_length=4000)
    cell_edits: list[dict[str, StrictStr]] | None = Field(default=None, min_length=1, max_length=200)
    restore_source: StrictBool = False


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monthly_cents: StrictInt = Field(ge=0, le=10000000)


class ProviderChoice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: str


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=20000)
    question_id: str | None = None
    option: str | None = None


class TrialMenuAmount(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1,max_length=200)
    quantity: float = Field(gt=0,le=10000,allow_inf_nan=False)
    unit: Literal['g','cut','count']
    provisional: Literal[True]
    reason: str = Field(min_length=1,max_length=1000)


class FaxMenuAmount(TrialMenuAmount):
    block_id: int = Field(gt=0)
    provisional: bool = Field(strict=True)


class TrialAreaNames(BaseModel):
    model_config = ConfigDict(extra='forbid')
    order_id: str = Field(pattern=r'^[A-Za-z0-9_-]+$')
    names: dict[str, str] = Field(min_length=1, max_length=30)
    reason: str = Field(min_length=1, max_length=1000)


class NativeUpgrade(BaseModel):
    model_config = ConfigDict(extra='forbid')
    generation: StrictInt = Field(ge=0)
    previous_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    current_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class TrialInvoiceColumns(BaseModel):
    model_config = ConfigDict(extra='forbid')
    order_id: str = Field(pattern=r'^[A-Za-z0-9_-]+$')
    source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    source_columns: list[dict] = Field(min_length=1,max_length=50)
    excluded_source_columns: list[dict] = Field(default_factory=list,max_length=50)
    invoice_columns: list[dict] = Field(min_length=1,max_length=50)
    reason: str = Field(min_length=1,max_length=1000)
    native_upgrade: NativeUpgrade | None = None


def create_app(config, root, *, managed_client=None, gemini_client=None):
    direct = 'direct_api' in config
    history_cleanup = os.environ.get('SAWA_AGENT_ENVIRONMENT') == 'stg'
    if direct:
        from .direct_api import DirectAPI, PREPARATION
        if config.get('durability') == 'cloud-sql':
            raise ValueError('試用台帳は通常業務と共有できません')
        root = Path(root) / 'direct'
        if config.get('durability') == 'cloud-sql-direct':
            from .durable import cloud_store
            store = cloud_store(root, direct=True)
        else:
            first_start = not (root / 'ledger.sqlite3').exists()
            store = Store(root)
            if first_start:
                store.provider(config.get('initial_provider', 'gemini'))
        sandbox = DirectAPI(root, config['direct_api'], store)
    elif config.get("durability") == "cloud-sql":
        from .durable import cloud_store
        store = cloud_store(Path(root))
    else:
        store = Store(Path(root))
    if getattr(store, "new_ledger", False) and config.get("initial_provider"):
        store.provider(config["initial_provider"])
    store.recover()
    if not direct:
        sandbox = Sandbox(root, config.get("domains", {}), durable_store=store if config.get("durability") == "cloud-sql" else None, run_store=store)
    if not direct and config.get("portal_auth_url") and "hospital" in sandbox.configs:
        hospital = sandbox.configs["hospital"]
        hospital["env"] = {**hospital.get("env", {}), "AUTH_PROVIDER": "portal", "PORTAL_AUTH_ME_URL": config["portal_auth_url"]}
    tools = Tools(store, sandbox)
    if direct:
        sandbox.authorizations = tools.authorizations
    mcp = build_mcp(tools)
    managed = Providers(store, sandbox, tools, mcp, config, client=managed_client, gemini_client=gemini_client)
    from .business_workflow import BusinessWorkflow
    from .business_contracts import CONTRACTS, owned
    business = BusinessWorkflow(store, tools, managed)
    from .target_lookups import TargetLookups
    lookups = TargetLookups(store, tools)
    secret = os.environ.get("SAWA_TRIAL_WEB_TOKEN") or secrets.token_urlsafe(32)
    from contextvars import ContextVar
    operator = os.environ.get("SAWA_TRIAL_OPERATOR_ACCOUNT") or "local-trial-operator"
    actor = ContextVar("assistant_actor", default=operator)
    controls = {}
    school_preparations = {}

    def control_lock(ident):
        return controls.setdefault(ident, asyncio.Lock())

    async def portal_identity(authorization):
        if managed_client is not None or gemini_client is not None:
            return  # Dependency injection is available only to in-process tests.
        url = config.get("portal_auth_url", "")
        parsed = urlparse(url)
        if (not os.environ.get("SAWA_TRIAL_OPERATOR_ACCOUNT") or not authorization.startswith("Bearer ")
                or not parsed.hostname or (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}))):
            raise Conflict("SAWAログイン・試用担当者・認証APIの管理者設定が必要です")
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                response = await client.get(url, headers={"Authorization": authorization})
            identity = response.json() if response.is_success else {}
        except (httpx.HTTPError, ValueError):
            raise Conflict("SAWAの利用権限を確認できません。再ログイン後に回答してください") from None
        return identity

    async def authorize(authorization, domains, expected=None):
        identity = await portal_identity(authorization)
        if identity is None:
            return
        if identity.get("account") != (expected or actor.get()) or not set(domains).issubset(set(identity.get("systems") or [])):
            raise Conflict("対象業務を操作できるSAWAアカウントではありません")

    async def authorize_run(run):
        await authorize(tools.authorizations.get(run["id"], ""), run["domains"], run["owner"])
    tools.authorization_validator = authorize_run

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield
        preparations = list(school_preparations.values())
        for task in preparations:
            task.cancel()
        await asyncio.gather(*preparations, return_exceptions=True)
        await business.close()
        await lookups.close()
        for task in managed.tasks.values():
            task.cancel()
        await asyncio.gather(*managed.tasks.values(), return_exceptions=True)
        for ident, _ in list(sandbox.children):
            await sandbox.stop(ident)
        if managed.client is not None:
            await managed.client.close()
        if managed.gemini.client is not None:
            await managed.gemini.client.aclose()
        close_store = getattr(store, "close", None)
        if close_store is not None:
            await asyncio.to_thread(close_store)

    app = FastAPI(title="SAWA 業務アシスタント試用", lifespan=lifespan)
    app.state.store, app.state.sandbox, app.state.tools = store, sandbox, tools
    app.state.managed, app.state.token = managed, secret
    app.state.business = business

    @app.middleware("http")
    async def local_auth(request, call_next):
        if request.url.hostname not in {"127.0.0.1", "localhost", "testserver"}:
            return JSONResponse({"detail": "Local trial only"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/") and not request.headers.get("x-trial-token"):
            return JSONResponse({"detail": "Cross-origin trial access denied"}, status_code=403)
        if not direct and request.url.path in ("/", "/admin") and config.get("durability") != "cloud-sql":
            response = FileResponse(Path(__file__).with_name("preview.html"))
            response.set_cookie(trial_cookie_name(request), secret, httponly=True, samesite="strict")
            return response
        if not hmac.compare_digest(request.headers.get("x-trial-token", request.cookies.get(trial_cookie_name(request), "")), secret):
            return JSONResponse({"detail": "Trial authentication required"}, status_code=401)
        # A distinct namespace fails closed when a newer proxy reaches an older worker.
        if request.url.path.startswith("/hospital-user/"):
            path = request.url.path[len("/hospital-user"):]
            if path.rstrip('/').split('/')[-1].startswith('trial-'):
                return JSONResponse({"detail": "試用管理者専用の操作です"}, status_code=403)
            if not (path in {"/config", "/tasks", "/runs", "/run-history", "/run-lookup"}
                    or path.startswith(("/runs/", "/target-lookups/", "/tasks/hospital_pending_faxes/"))):
                return JSONResponse({"detail": "試用管理者専用の操作です"}, status_code=403)
            try:
                identity = await portal_identity(request.headers.get("authorization", ""))
            except Conflict as exc:
                return JSONResponse({"detail": str(exc)}, status_code=403)
            account = (identity or {}).get("account")
            if (not isinstance(account, str) or not account.strip() or account == operator
                    or not isinstance(identity.get("systems"), list) or "hospital" not in identity["systems"]):
                return JSONResponse({"detail": "病院注文の利用権限が必要です"}, status_code=403)
            actor.set(account)
            request.scope["path"] = path
            request.scope["raw_path"] = path.encode()
        if direct and request.scope["path"].rstrip('/').split('/')[-1] in {
                'hospital-source', 'rollback', 'trial-area-names', 'trial-menu-amount',
                'trial-invoice-columns', 'upgrade-native'}:
            return JSONResponse({'detail': '試用コピー専用の操作です'}, status_code=403)
        if request.url.path.startswith("/mcp"):
            ident = request.headers.get("x-run-id", "")
            try:
                run = await asyncio.to_thread(store.get, ident, actor.get())
            except KeyError:
                return JSONResponse({"detail": "Run required"}, status_code=403)
            request.state.trial_binding = (ident, run["generation"])
        # Initial snapshots are published by Sandbox.prepare; subsequent
        # receipts checkpoint only their changed runs in the ledger transaction.
        return await call_next(request)

    @app.exception_handler(Conflict)
    async def conflict(_request, exc):
        if isinstance(exc, MonthlyBudgetConflict):
            return JSONResponse({"detail": str(exc), "code": "monthly_budget_unavailable",
                                 "budget": exc.amounts}, status_code=409)
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def bad_input(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(KeyError)
    async def missing(_request, exc):
        return JSONResponse({"detail": "対象が見つかりません"}, status_code=404)

    @app.get("/config")
    def configuration():
        domains = {}
        for name in ("hospital", "shift", "school-lunch"):
            cfg = config.get("domains", {}).get(name, {})
            baseline = Path(cfg.get("baseline", "/__not_configured__"))
            domains[name] = {"configured": bool(cfg), "baseline_ready": (baseline / "trial-manifest.json").is_file() and (baseline / "database.sqlite3").is_file(),
                             "data": "registered_staging_snapshot" if cfg.get('registered_source') else json.loads((baseline / "trial-manifest.json").read_text()).get("data") if (baseline / "trial-manifest.json").is_file() else None,
                             "ocr_pipeline_configured": bool(cfg.get("env", {}).get("OCR_PIPELINE_BUCKET")) if name == "hospital" else None}
        if direct:
            domains = {name: {'configured': True, 'baseline_ready': True, 'data': 'business_api'}
                       for name in sandbox.configs}
        with store.snapshot(view='configuration'):
            provider = store.provider()
            budget = budget_details()
        if actor.get() != operator:
            domains = {k:v for k,v in domains.items() if k == "hospital"}
        return {"history_cleanup": history_cleanup and actor.get() == operator, "preparation": PREPARATION if direct else {}, "trial": not direct, "direct": direct, "provider_id": provider, "provider": LABELS[provider], "providers": managed.choices(), "missing": managed.missing(), "domains": domains,
                "hospital_source": store.hospital_source(actor.get()),
                "budget": budget, "run_cap_cents": config.get("run_cap_cents",100), "notice": "通常業務のデータに反映されます。" if direct else "専用コピーを使用。既存環境への反映はありません。"}

    @app.put('/hospital-source')
    async def register_hospital_source(payload: HospitalSource, request: Request):
        await authorize(request.headers.get('authorization', ''), ['hospital'])
        from .hospital_source import inspect
        source = await run_blocking(inspect, payload.model_dump(), Path(root))
        return await run_blocking(store.hospital_source, actor.get(), source)

    @app.put('/provider')
    def select_provider(payload: ProviderChoice):
        store.provider(payload.provider)
        return configuration()

    @app.get("/tasks")
    def tasks():
        return [task for task in public_tasks()
                if actor.get() == operator or task["id"] == "hospital_pending_faxes"]

    @app.post("/tasks/{task_id}/targets")
    async def task_targets(task_id: str, payload: TargetRequest, request: Request):
        if task_id not in TASKS or (direct and task_id not in CONTRACTS):
            raise ValueError("対象選択を行う作業項目を指定してください")
        await authorize(request.headers.get("authorization", ""), [TASKS[task_id]["domain"]])
        return await tools.flow.options(task_id, payload.inputs, actor.get(), request.headers.get("authorization", ""))

    @app.post('/tasks/{task_id}/target-lookups', status_code=202)
    @_complete_request
    async def start_target_lookup(task_id: str, payload: TargetLookupRequest, request: Request):
        if task_id not in CONTRACTS:
            raise ValueError('対象選択を行う作業を選択してください')
        authorization = request.headers.get('authorization', '')
        await authorize(authorization, [TASKS[task_id]['domain']])
        row = await run_blocking(lookups.prepare, payload.request_key, actor.get(), task_id, payload.inputs)
        return lookups.result(row, authorization)

    @app.get('/target-lookups/{ident}')
    async def target_lookup(ident: str, request: Request):
        authorization = request.headers.get('authorization', '')
        # The lookup row is owner-bound. Revalidate its exact domain on every poll.
        row = await asyncio.to_thread(store.target_lookup, ident, actor.get())
        await authorize(authorization, [TASKS[row['task_id']]['domain']])
        return lookups.result(row, authorization)

    @app.get("/budget")
    def budget_details():
        with store.snapshot(view='configuration'):
            budget = store.budget()
            return {**budget, "reservations": store.reservations(actor.get(), budget["month"])}

    @app.put("/budget")
    def set_budget(payload: Budget):
        return store.set_budget(payload.monthly_cents)

    @app.get("/runs")
    async def runs(request: Request):
        def read_response():
            with store.snapshot(view='runs', owner=actor.get()):
                listing = store.listing(actor.get())
                reviews, faxes, questions = store.listing_business_inputs(listing)
                return listing, [{**run, 'business': business.projection(run, reviews.get(run['id']),
                    awaiting_fax=run['id'] in faxes, question=run['id'] in questions)} for run in listing]

        listing, response = await asyncio.to_thread(read_response)
        await business.kick_many([run['id'] for run in listing if owned(run)], request.headers.get('authorization', ''))
        return response

    @app.post('/run-history/remove')
    @_complete_request
    async def remove_history(body: HistoryRemoval):
        if not history_cleanup:
            raise HTTPException(status_code=404, detail='履歴削除は検証環境専用です')
        return {'removed': await asyncio.to_thread(store.remove_history, actor.get(), body.ids)}

    @app.get('/run-history')
    async def run_history(request: Request, before_created: str | None = Query(default=None, max_length=64),
                          before_id: str | None = Query(default=None, max_length=128), unfinished: bool = False):
        def read_response():
            with store.snapshot():
                page = store.run_history(actor.get(), before_created=before_created,
                                         before_id=before_id, unfinished=unfinished)
                reviews, faxes, questions = store.listing_business_inputs(page['items'])
                for run in page['items']:
                    version, phase = run.pop('_workflow_version'), run.pop('_workflow_phase')
                    if version == 1 and phase is None:
                        raise Conflict('業務の保存状態を確認できません。履歴を完了扱いにしません')
                    context = {**run, 'task_inputs': {'business_workflow': {'version': version, 'phase': phase}}}
                    run['business'] = business.projection(context, reviews.get(run['id']),
                        awaiting_fax=run['id'] in faxes, question=run['id'] in questions)
                return page
        result = await asyncio.to_thread(read_response)
        await business.kick_many([run['id'] for run in result['items']
                                 if run['status'] not in ('completed', 'stopped', 'rolled_back', 'failed')],
                                request.headers.get('authorization', ''))
        return result

    @app.get('/run-lookup')
    async def run_lookup(request_key: str = Query(min_length=8, max_length=128)):
        return {'run': await asyncio.to_thread(store.find_request, actor.get(), request_key)}

    async def prepare_school(run):
        ident, generation = run['id'], run['generation']
        try:
            await run_blocking(sandbox.prepare, run)
        except Exception as exc:
            async with control_lock(ident):
                current = await run_blocking(store.get, ident)
                if current['generation'] != generation or current['status'] != 'preparing':
                    return
                await run_blocking(store.update, ident, expected_generation=generation, status='failed', reserved=0)
                await run_blocking(store.event, ident, 'error', {'message': str(exc) if isinstance(exc, Conflict) else '試用データの準備に失敗しました'})
            return
        async with control_lock(ident):
            current = await run_blocking(store.get, ident)
            if current['generation'] != generation or current['status'] != 'preparing':
                return
            if run['task_id'] == 'lunch_import':
                await run_blocking(store.update, ident, expected_generation=generation, status='waiting_input')
                await run_blocking(store.event, ident, 'notice', {'message':'選択した学校・対象月と一致する原本を添付してください。添付が終わるまでエージェントは開始しません。'})
            else:
                await business.kick_many([ident])

    @app.post("/runs", status_code=201)
    @_complete_request
    async def create_run(payload: NewRun, request: Request):
        if actor.get() != operator and payload.task_id != "hospital_pending_faxes":
            raise Conflict("未処理FAXのみ依頼できます")
        provider = await asyncio.to_thread(store.provider)
        injected = gemini_client if provider == 'gemini' else managed_client
        task = TASKS.get(payload.task_id) if payload.task_id else None
        if direct and (payload.task_id not in CONTRACTS or payload.direct_approval != {
                'task': payload.task_id, 'selection': payload.pending_selection if payload.task_id == 'hospital_pending_faxes' else payload.selection_id,
                'targets': payload.target_keys, 'layout': payload.layout_id,
                'changes': PREPARATION[payload.task_id]}):
            raise Conflict('通常業務の対象と変更内容を確認して開始してください')
        if not direct and payload.direct_approval is not None:
            raise Conflict('接続先が変わりました。画面を再読み込みしてください')
        if payload.task_id and payload.task_id not in CONTRACTS:
            raise ValueError('画面に表示されている業務を選択してください')
        if await run_blocking(managed.missing) and injected is None and (not task or CONTRACTS[payload.task_id].prepare == 'agent'):
            raise Conflict("この業務の接続設定は管理者が確認しています。選択した内容は変更していません")
        if payload.task_id and (not task or payload.instruction or payload.domains):
            raise ValueError("定型業務は作業項目だけを指定してください")
        domains = [task["domain"]] if task else payload.domains
        instruction = task["label"] if task else payload.instruction.strip()
        if not instruction:
            raise ValueError("作業項目が必要です")
        await authorize(request.headers.get("authorization", ""), domains)
        task_inputs = {}
        if task and payload.task_id != "hospital_pending_faxes":
            task_inputs = await asyncio.to_thread(tools.flow.selection, payload.task_id, actor.get(), payload.selection_id, payload.target_keys, payload.layout_id)
        elif payload.selection_id or payload.target_keys or payload.layout_id is not None:
            raise ValueError("この作業では対象一覧の指定は使いません")
        if payload.task_id == 'hospital_pending_faxes':
            source = await run_blocking(store.hospital_source, actor.get())
            if payload.hospital_source_sha256 != (source or {}).get('sha256'):
                raise Conflict('病院注文の原本セットが変わりました。対象一覧を再確認してください')
            if source:
                task_inputs['hospital_source'] = source
        elif payload.hospital_source_sha256 is not None:
            raise ValueError('原本セットの指定は未処理FAXの作業専用です')
        provider = await asyncio.to_thread(store.provider)
        if direct:
            if payload.task_id == 'hospital_pending_faxes':
                with store.read() as db:
                    row = db.execute('SELECT payload FROM selections WHERE id=? AND owner=? AND task_id=?',
                                     (payload.pending_selection, actor.get(), payload.task_id)).fetchone()
                if not row or json.loads(row['payload']).get('direct_api') != sandbox.binding:
                    raise Conflict('未処理FAX一覧を再取得してください')
                task_inputs['approved_faxes'] = [x['data'] for x in json.loads(row['payload'])['choices']]
            task_inputs.update(direct_api=sandbox.binding, direct_approved=True, start_approval=payload.direct_approval)
        school_copy = task and domains == ['school-lunch'] and sandbox.durable_store is not None
        initial_business = business.initial_state(payload.task_id) if school_copy else None
        run, fresh = await run_blocking(store.create, actor.get(), payload.request_key, instruction, domains, payload.cap_cents if payload.cap_cents is not None else config.get("run_cap_cents", 100), task_id=payload.task_id, task_inputs=task_inputs, provider=provider, initial_business=initial_business)
        if fresh:
            tools.authorizations[run["id"]] = request.headers.get("authorization", "")
            if task and not school_copy:
                await run_blocking(business.initialize, run)
            if school_copy:
                job = asyncio.create_task(prepare_school(run))
                school_preparations[run['id']] = job
                def settled(task):
                    school_preparations.pop(run['id'], None)
                    if not task.cancelled() and task.exception() is not None:
                        asyncio.get_running_loop().call_exception_handler({
                            'message': 'Could not finalize school trial preparation', 'exception': task.exception()})
                job.add_done_callback(settled)
                return await run_blocking(store.get, run['id'], actor.get())
            try:
                await run_blocking(sandbox.prepare, run)
            except Exception as exc:
                await run_blocking(store.update, run["id"], expected_generation=run['generation'], status="failed", reserved=0)
                await run_blocking(store.event, run["id"], "error", {"message": str(exc) if isinstance(exc, Conflict) else "試用データの準備に失敗しました"})
                return await asyncio.to_thread(store.get, run["id"], actor.get())
            if payload.task_id == "lunch_import":
                await run_blocking(store.update, run["id"], expected_generation=run['generation'], status="waiting_input")
                await run_blocking(store.event, run["id"], "notice", {"message":"選択した学校・対象月と一致する原本を添付してください。添付が終わるまでエージェントは開始しません。"})
                return await asyncio.to_thread(store.get, run["id"], actor.get())
            if task:
                await business.kick_many([run['id']])
                return await asyncio.to_thread(store.get, run['id'], actor.get())
            # Remote create/send must not be retried after an unknown outcome.
            try:
                await managed.start(run)
            except asyncio.CancelledError:
                current = await asyncio.to_thread(store.get, run["id"], actor.get())
                if current["status"] in ("stopping", "stopped", "stop_pending", "rolled_back", "rollback_stop_pending"):
                    return current
                raise
            except Exception as exc:
                current = await asyncio.to_thread(store.get, run['id'])
                if current['generation'] != run['generation'] or current['status'] in ('completed', 'stopping', 'stopped', 'rolled_back', 'stop_pending', 'rollback_stop_pending'):
                    return current
                await run_blocking(store.event, run["id"], "error", {"message": LABELS[run["provider"]]+"の開始に失敗しました。管理画面で依頼の状態を確認してください。", "class": type(exc).__name__})
                await managed.stop(run["id"], expected_generation=run['generation'])
        return await asyncio.to_thread(store.get, run["id"], actor.get())

    @app.get("/runs/{ident}")
    async def run_detail(ident: str, request: Request, events_after: int = Query(default=0, ge=0),
                         faxes_after: int = Query(default=0, ge=0), fax_state: str = '',
                         artifacts_after: int = Query(default=0, ge=0)):
        if fax_state not in ('', 'awaiting_approval'):
            raise ValueError('FAXの取得範囲が不正です')
        run = await asyncio.to_thread(store.get, ident, actor.get())
        if not owned(run) and run.get('task_id') in CONTRACTS and run['status'] in ('running', 'waiting_input', 'reconciliation_required'):
            await authorize(request.headers.get('authorization', ''), run['domains'])
            await asyncio.to_thread(business.adopt, run)
            run = await asyncio.to_thread(store.get, ident, actor.get())
        if owned(run):
            await business.kick_many([ident], request.headers.get('authorization', ''))

        def read_response():
            with store.snapshot(view='run', owner=actor.get(), identities=[ident]):
                current = store.get(ident, actor.get())
                from .execution_binding import native_upgrade
                from .managed import SYSTEM
                upgrade = native_upgrade(store, tools, current, SYSTEM,
                    output_only=current['status']=='completed' and current.get('task_id')=='hospital_pending_faxes')
                with store.read() as db:
                    artifact_rows = db.execute('SELECT rowid,id,name,sha256,size FROM artifacts '
                        'WHERE run_id=? AND rowid>? ORDER BY rowid LIMIT 51', (ident, artifacts_after)).fetchall()
                    artifacts = [{key: row[key] for key in ('id', 'name', 'sha256', 'size')} for row in artifact_rows[:50]]
                page = store.event_page(ident, after=events_after)
                from .conversation import display_events
                events = display_events(page['events'])
                from .shift_review import build_shift_review
                from .lunch_review import build_lunch_review
                review = tools.flow.review(ident) if current['status'] not in ('rolled_back','rollback_stop_pending') else None
                reference_event = store.latest_event(ident, 'shift_reference', first=True)
                reference = reference_event['payload'] if reference_event else None
                shift_review = build_shift_review(review,reference) if review and (current.get('task_id') or '').startswith('shift_') else None
                lunch_review = build_lunch_review(review,current.get('task_inputs',{}).get('process_questions')) if current.get('task_id')=='lunch_daily_bundle' else None
                fax_page = tools.faxes.page(ident, after=faxes_after, state=fax_state) if tools.faxes.active(current) and current["status"] not in ("rolled_back", "rollback_stop_pending") else {
                    'items': [], 'summary': {'total': 0, 'states': {}}, 'next_after': None, 'state': fax_state}
                faxes = fax_page['items']
                fax_labels = tools.faxes.labels(ident, events)
                source_event = store.latest_event(ident, 'source')
                provisional = store.latest_event(ident, 'trial_provisional_menu_amount')
                area_names = store.latest_event(ident, 'trial_area_names')
                invoice_columns = store.latest_event(ident, 'trial_invoice_columns')
                current = {**current, 'provisional_menu_amount':provisional['payload'] if provisional else None,
                           'trial_area_names':area_names['payload'] if area_names else None,
                           'trial_invoice_columns':invoice_columns['payload'] if invoice_columns else None}
                # Old clients also use this immutable binding to distinguish a
                # source-upload question from an ordinary operator question.
                context = [source_event] if source_event and all(event['id'] != source_event['id'] for event in events) else []
                return {**current, 'native_upgrade': upgrade, 'business': business.projection(current, review, detail=True, awaiting_fax=fax_page['summary']['states'].get('awaiting_approval', 0) > 0), 'business_messages': business_conversation(events, fax_labels) if owned(current) else [], "lunch_review": lunch_review, "shift_review": shift_review, "conversation": conversation(events), "pending_question": store.pending_question(ident) if current["status"] == "waiting_input" else None, "events": context + events, "artifacts": artifacts, "local_jobs": sandbox.local_jobs(current), "task_review": review, "fax_items": faxes,
                        'fax_page': {key: value for key, value in fax_page.items() if key != 'items'},
                        'artifact_page': {'next_after': artifact_rows[49]['rowid'] if len(artifact_rows) > 50 else None},
                        'source_attached': source_event is not None, 'source_event': source_event,
                        'event_page': {key: value for key, value in page.items() if key != 'events'}}

        return await asyncio.to_thread(read_response)

    @app.get('/runs/{ident}/events')
    async def event_history(ident: str, before: int | None = Query(default=None, ge=1)):
        def read_response():
            with store.snapshot():
                run = store.get(ident, actor.get())
                page = store.event_page(ident, before=before)
                labels = tools.faxes.labels(ident, page['events'])
                from .conversation import display_events
                return {**page, 'events': display_events(page['events']), 'conversation': conversation(page['events']),
                        'business_messages': business_conversation(page['events'], labels) if owned(run) else []}
        return await asyncio.to_thread(read_response)

    @app.post("/runs/{ident}/faxes/{fax_id}/decision")
    @_complete_request
    async def decide_fax(ident: str, fax_id: str, payload: FaxDecision, request: Request):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        await authorize(request.headers.get("authorization", ""), run["domains"], run["owner"])
        tools.authorizations[ident] = request.headers.get("authorization", "")
        async with tools.lock(ident):
            if payload.cell_edits is not None or payload.restore_source:
                if payload.approve or payload.message or (payload.restore_source and payload.cell_edits is not None):
                    raise ValueError("セル訂正と確定・訂正依頼は同時に行えません")
                current = await asyncio.to_thread(store.get, ident, actor.get())
                summary = ("保存済みの正本に確認案を戻しました。確定前に確認してください。" if payload.restore_source
                           else "利用者が原本と照合してセルを訂正しました。確定前に確認してください。")
                return await tools.faxes.submit(current, fax_id, summary, cell_edits=payload.cell_edits,
                                                operator_review_id=payload.review_id, restore_source=payload.restore_source)
            item = await asyncio.to_thread(tools.faxes.item, ident, fax_id)
            decision = {'review_id': payload.review_id, 'approve': payload.approve, 'message': payload.message}
            if owned(run) and item and item.get('decision') and all(item['decision'].get(key) == value for key, value in decision.items()):
                result = {'ok': True, 'replayed': True}
            else:
                current = await asyncio.to_thread(store.get, ident, actor.get())
                result = await tools.faxes.decide(current, fax_id, payload.review_id, payload.approve, payload.message)
        if owned(run):
            if await run_blocking(business.decision_ready, ident, payload.approve, schedule=False):
                await business.kick_many([ident])
        return result

    @app.post("/runs/{ident}/decision")
    @_complete_request
    async def task_decision(ident: str, payload: FaxDecision, request: Request):
        if payload.restore_source or payload.cell_edits is not None:
            raise ValueError("セル訂正はFAXごとの確認案から実行してください")
        run = await asyncio.to_thread(store.get, ident, actor.get())
        await authorize(request.headers.get("authorization", ""),run["domains"])
        tools.authorizations[ident]=request.headers.get("authorization", "")
        async with tools.lock(ident):
            review = await asyncio.to_thread(tools.flow.review, ident)
            if review and review['id'] == payload.review_id and review.get('decision') == {'approve': payload.approve, 'message': payload.message}:
                result = {'ok': True, 'replayed': True}
            else:
                current = await asyncio.to_thread(store.get, ident, actor.get())
                result = await tools.flow.decide(current,payload.review_id,payload.approve,payload.message)
        if owned(run):
            if await run_blocking(business.decision_ready, ident, payload.approve, review_id=payload.review_id, schedule=False):
                await business.kick_many([ident])
        return result

    @app.post("/runs/{ident}/reply")
    @_complete_request
    async def reply(ident: str, payload: Reply, request: Request):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        tools.authorizations[ident] = request.headers.get("authorization", "")
        await authorize(request.headers.get('authorization', ''), run['domains'])
        if owned(run):
            events = await asyncio.to_thread(store.events, ident, kinds=('operator_reply',))
            replies = [event['payload'] for event in events if event['kind'] == 'operator_reply']
            if payload.question_id and any(item.get('question_id') == payload.question_id and item.get('message') == payload.message and item.get('option') == payload.option for item in replies):
                return await asyncio.to_thread(store.get, ident, actor.get())
            answered = await run_blocking(business.shift_questions.answer, run, payload.message, payload.question_id, payload.option, schedule=False)
            if not answered:
                answered = await run_blocking(business.answer_layout, run, payload.message, payload.question_id, payload.option, schedule=False)
            if answered:
                await business.kick_many([ident])
                return await asyncio.to_thread(store.get, ident, actor.get())
            state = await asyncio.to_thread(business.state, ident) if run['task_id'] == 'lunch_import' else None
            if state is not None and state['phase'] == 'source':
                events = await asyncio.to_thread(store.events, ident, kinds=('source',))
                if not any(event['kind'] == 'source' for event in events):
                    raise Conflict('選択した学校・月と一致する原本を添付してください')
                await run_blocking(business.source_ready, run, schedule=False)
                await business.kick_many([ident])
                return await asyncio.to_thread(store.get, ident, actor.get())
            if business.budget_paused(await run_blocking(store.get, ident, actor.get())):
                raise Conflict('AI利用上限に達したため、この回答は受け付けられません。作業一覧で依頼の状態を確認してください。')
            await managed.reply(ident, payload.message, payload.question_id, payload.option)
            await run_blocking(business.checkpoint, ident, phase='analysing')
            await business.kick_many([ident])
            return await asyncio.to_thread(store.get, ident, actor.get())
        if run.get("task_id")=="lunch_import" and not run["session_id"]:
            await authorize(request.headers.get("authorization", ""),run["domains"])
            events = await asyncio.to_thread(store.events, ident, kinds=('source',))
            if run["status"] != "waiting_input" or not any(e["kind"]=="source" for e in events):
                raise Conflict("原本を添付してから開始してください")
            async with control_lock(ident):
                current = await asyncio.to_thread(store.get, ident)
                if current["status"] != "waiting_input" or current["session_id"]:
                    raise Conflict("既に開始済み、または停止されています")
                await run_blocking(store.update, ident,expected_generation=run['generation'],status="preparing")
            try:
                await managed.start(await asyncio.to_thread(store.get, ident))
            except asyncio.CancelledError:
                current = await asyncio.to_thread(store.get, ident)
                if current["status"] not in ("stopping","stopped","rolled_back","stop_pending","rollback_stop_pending"): raise
            except Exception:
                current = await asyncio.to_thread(store.get, ident)
                if current['generation'] != run['generation'] or current['status'] in ('completed', 'stopping', 'stopped', 'rolled_back', 'stop_pending', 'rollback_stop_pending'):
                    return current
                await run_blocking(store.event, ident,"error",{"message":"開始結果を照合してください。自動再送は行いません。"})
                await managed.stop(ident, expected_generation=run['generation'])
                return await asyncio.to_thread(store.get, ident, actor.get())
            return await asyncio.to_thread(store.get, ident, actor.get())
        await managed.reply(ident, payload.message, payload.question_id, payload.option)
        return await asyncio.to_thread(store.get, ident, actor.get())

    @app.post("/runs/{ident}/resume")
    @_complete_request
    async def resume(ident: str, request: Request):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        await authorize(request.headers.get('authorization', ''), run['domains'])
        async with control_lock(ident):
            if owned(run) and business.budget_paused(run):
                await run_blocking(business.begin_reconciliation, run)
                await business.kick_many([ident], request.headers.get('authorization', ''))
                return await run_blocking(store.get, ident, actor.get())
            tools.authorizations[ident] = request.headers.get('authorization', '')
            return await managed.resume(ident)

    @app.post('/runs/{ident}/upgrade-native')
    @_complete_request
    async def upgrade_native(ident: str, payload: NativeUpgrade, request: Request):
        run = await run_blocking(store.get, ident, actor.get())
        await authorize(request.headers.get('authorization', ''), run['domains'])
        async with control_lock(ident):
            if managed.tasks.get(ident) and not managed.tasks[ident].done():
                raise Conflict('処理中の依頼の業務API版は変更できません')
            from .execution_binding import approve_native_upgrade
            from .managed import SYSTEM
            await run_blocking(approve_native_upgrade, store, tools, run, SYSTEM, **payload.model_dump())
            tools.authorizations[ident] = request.headers.get('authorization', '')
            await run_blocking(business.begin_reconciliation, run)
            if owned(run) and business.budget_paused(run):
                await business.kick_many([ident], request.headers.get('authorization', ''))
                return await run_blocking(store.get, ident, actor.get())
            return await managed.resume(ident)

    @app.post('/runs/{ident}/reconcile-business')
    @_complete_request
    async def reconcile_business(ident: str, request: Request):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        await authorize(request.headers.get('authorization', ''), run['domains'])
        if not owned(run):
            raise Conflict('共通業務進行を利用している依頼ではありません')
        await run_blocking(business.begin_reconciliation, run)
        await business.kick_many([ident], request.headers.get('authorization', ''))
        return await asyncio.to_thread(store.get, ident, actor.get())

    @app.post('/runs/{ident}/resume-fax-review')
    @_complete_request
    async def resume_fax_review(ident: str, request: Request):
        from .fax_review_resume import reopen
        from .managed import SYSTEM

        run = await run_blocking(store.get, ident, actor.get())
        authorization = request.headers.get('authorization', '')
        await authorize(authorization, run['domains'])
        async with control_lock(ident), tools.lock(ident):
            current = await run_blocking(store.get, ident, actor.get())
            if current['status'] == 'running' and business.fax_review_only(current):
                return current
            if any(task is not None and not task.done() for task in (managed.tasks.get(ident), business.jobs.get(ident))):
                raise Conflict('依頼は処理中です。完了後に確認案を開いてください')
            tools.authorizations[ident] = authorization
            await reopen(business, current, SYSTEM)
        await business.kick_many([ident], authorization)
        return await run_blocking(store.get, ident, actor.get())

    @app.post('/runs/{ident}/trial-menu-amount')
    @_complete_request
    async def trial_menu_amount(ident: str, payload: TrialMenuAmount, request: Request):
        return await register_menu_amount(ident, payload, request)

    @app.post('/runs/{ident}/fax-menu-amount')
    @_complete_request
    async def fax_menu_amount(ident: str, payload: FaxMenuAmount, request: Request):
        if payload.provisional == direct or not payload.reason.strip():
            raise Conflict('登録先と数量の確認根拠を確認してください')
        return await register_menu_amount(ident, payload, request)

    async def register_menu_amount(ident, payload, request):
        inline = isinstance(payload, FaxMenuAmount)
        run=await run_blocking(store.get,ident,actor.get())
        await authorize(request.headers.get('authorization',''),run['domains'])
        tasks = ('hospital_pending_faxes', 'hospital_review_faxes') if inline else ('hospital_pending_faxes',)
        if not owned(run) or run.get('task_id') not in tasks or run['domains'] != ['hospital'] or run['status'] in (
                'completed','stopped','rolled_back','stopping','stop_pending','rollback_stop_pending'):
            raise Conflict('未完了の病院試用コピーだけ変更できます')
        async with control_lock(ident):
            async with tools.workflow_locks.setdefault(ident,asyncio.Lock()):
                run=await run_blocking(store.get,ident,actor.get())
                if run['status'] in ('completed','stopped','rolled_back','stopping','stop_pending','rollback_stop_pending'):
                    raise Conflict('停止済み・完了済みの試用コピーは変更しません')
                await run_blocking(business.require_copy,run)
                tools.authorizations[ident]=request.headers.get('authorization','')
                from .business_contracts import OWNER_INPUT_EXECUTION,SERVER_EXECUTION
                if inline:
                    from .fax_guidance import current_block, registration_names
                    state = run['task_inputs']['business_workflow']
                    if state.get('phase') == 'fax_input':
                        block = await run_blocking(store.latest_event, ident, 'fax_completion_blocked')
                        ready = state.get('block_id') == payload.block_id
                    else:
                        block = await run_blocking(current_block, store, ident)
                        ready = state.get('phase') == 'support' and state.get('attempts', 0) >= 4
                    if (not ready
                            or not block or block['id'] != payload.block_id
                            or payload.name.strip() not in registration_names(block['payload']['items'])):
                        raise Conflict('修正対象が変わりました。依頼を開き直してください')
                    await business.require_binding(run)
                    await tools.sandbox.start(run)
                    # Check the native resolution again before committing a shared setting.
                    order_ids = {row.get('order_id') for row in block['payload']['items']
                                 if payload.name.strip() in registration_names([row])}
                    matching = [item for item in await run_blocking(tools.faxes.items, ident)
                                if item['snapshot'].get('order_id') in order_ids and item['state'] == 'approved']
                    for candidate in matching:
                        captured = await tools.faxes.capture(run, candidate)
                        decision = candidate.get('decision') or {}
                        if (not decision.get('approve') or decision.get('native_signature') != captured['signature']
                                or decision.get('approved_revision') != captured['revision']):
                            raise Conflict('承認後に注文が変わりました。登録前に最新の内容を再確認してください')
                        if payload.name.strip() in registration_names([captured['workflow']]):
                            break
                    else:
                        raise Conflict('現在の注文に該当する不足がありません。登録せずに再照合してください')
                command='owner-menu-'+hashlib.sha256(json.dumps(payload.model_dump(),sort_keys=True).encode()).hexdigest()
                old_status=run['status']
                await run_blocking(store.update,ident,expected_generation=run['generation'],status='running')
                owner_token=OWNER_INPUT_EXECUTION.set(True)
                server_token=SERVER_EXECUTION.set(True)
                try:
                    result=await tools.execute(ident,run['generation'],'hospital_create_menu_master',{'parameters':{
                        'body':{'name':payload.name.strip(),'qty_per_serving':payload.quantity,
                                'unit_type':payload.unit,'category':'添え'},
                        'reason':payload.reason}},command)
                    if result.get('ok') is not True:
                        await run_blocking(store.update,ident,expected_generation=run['generation'],status=old_status)
                        if inline:
                            status = result.get('status')
                            if status in (401, 403):
                                raise HTTPException(status_code=status, detail='メニューマスターの登録権限を確認してください。登録は行われていません。')
                            raise HTTPException(status_code=400, detail='一人量を登録できませんでした。同名の登録、数量、単位を確認し、登録済みの場合は再照合してください。')
                        raise HTTPException(status_code=400,detail=result)
                    item=result['data']['item']
                    checked=await tools.execute(ident,run['generation'],'hospital_get_menu_master',{'parameters':{
                        'ids':{'item_id':item['id']}}},command+'-readback-'+secrets.token_hex(8))
                    actual=checked.get('data',{}).get('item',{})
                    if (checked.get('ok') is not True or actual.get('name') != payload.name.strip()
                            or actual.get('qty_per_serving') != payload.quantity or actual.get('unit_type') != payload.unit):
                        raise Conflict('登録した一人量の再読込みが一致しません')
                    await run_blocking(store.event,ident,'fax_registered_menu_amount' if direct else 'trial_provisional_menu_amount',{
                        **payload.model_dump(),'menu_master_id':item['id'],'command_id':command,
                        'readback_command_id':checked['command_id']})
                except HTTPException:
                    raise
                except Exception:
                    await run_blocking(store.update,ident,expected_generation=run['generation'],status='reconciliation_required')
                    raise
                finally:
                    OWNER_INPUT_EXECUTION.reset(owner_token)
                    SERVER_EXECUTION.reset(server_token)
                if inline and any(item['state'] == 'awaiting_approval' for item in await run_blocking(tools.faxes.items, ident)):
                    return await run_blocking(store.get, ident, actor.get())
                await run_blocking(business.begin_reconciliation,run)
        await business.kick_many([ident],request.headers.get('authorization',''))
        return await run_blocking(store.get,ident,actor.get())

    @asynccontextmanager
    async def completed_invoice_context(run, order_id):
        from .business_contracts import COMPLETED_INVOICE_EXECUTION,SERVER_EXECUTION,OWNER_INPUT_EXECUTION
        ident=run['id']
        scope=COMPLETED_INVOICE_EXECUTION.set((ident,run['generation'],order_id))
        server,owner_input=SERVER_EXECUTION.set(True),OWNER_INPUT_EXECUTION.set(True)
        sandbox.completed_invoice_runs.add(ident)
        try:
            yield
        finally:
            sandbox.completed_invoice_runs.discard(ident)
            COMPLETED_INVOICE_EXECUTION.reset(scope)
            SERVER_EXECUTION.reset(server)
            OWNER_INPUT_EXECUTION.reset(owner_input)
            await sandbox.release_completed(ident,expected_generation=run['generation'])

    async def register_trial_order_input(ident, payload, request, *, invoice=False):
        run = await run_blocking(store.get, ident, actor.get())
        await authorize(request.headers.get('authorization', ''), run['domains'])
        if not owned(run) or run.get('task_id') != 'hospital_pending_faxes' or run['domains'] != ['hospital']:
            raise Conflict('病院試用コピーだけ変更できます')
        async with control_lock(ident):
            async with AsyncExitStack() as execution:
                await execution.enter_async_context(tools.workflow_locks.setdefault(ident,asyncio.Lock()))
                run = await run_blocking(store.get, ident, actor.get())
                output_only = invoice and run['status']=='completed'
                if run['status'] in ('stopped','rolled_back','stopping','stop_pending','rollback_stop_pending') or (run['status']=='completed' and not output_only):
                    raise Conflict('停止済み・完了済みの試用コピーは変更しません')
                if output_only:
                    await execution.enter_async_context(completed_invoice_context(run,payload.order_id))
                items = await run_blocking(tools.faxes.items, ident)
                matches = [item for item in items if item['snapshot'].get('order_id') == payload.order_id]
                allowed = ('approved','completed') if invoice else ('approved',)
                if len(matches) != 1 or matches[0]['state'] not in allowed:
                    raise Conflict('この試用コピーの承認済み注文を指定してください')
                tools.authorizations[ident] = request.headers.get('authorization', '')
                if output_only and business.jobs.get(ident) and not business.jobs[ident].done():
                    raise Conflict('元の帳票処理の終了確認が必要です。再開やOCRは実行しません')
                from .execution_binding import approve_native_upgrade, record
                from .managed import SYSTEM
                upgrade = payload.native_upgrade if invoice else None
                if upgrade is not None:
                    if managed.tasks.get(ident) and not managed.tasks[ident].done():
                        raise Conflict('処理中の依頼の業務API版は変更できません')
                    await run_blocking(approve_native_upgrade, store, tools, run, SYSTEM,
                        **upgrade.model_dump(), **({'output_only':True} if output_only else {}))
                    if not output_only:
                        await managed.resume(ident)
                        run = await run_blocking(store.get, ident, actor.get())
                current_binding = None
                if await run_blocking(store.latest_event, ident, 'execution_binding'):
                    current_binding = await run_blocking(record, store, tools, run, SYSTEM)
                if output_only and not current_binding:
                    raise Conflict('業務API版の記録がない完了済みコピーは再出力しません')
                await run_blocking(business.require_copy, run)
                before = await tools.faxes.capture(run, matches[0])
                decision = matches[0].get('decision') or {}
                if not decision.get('approve') or before['signature'] != decision.get('native_signature'):
                    raise Conflict('承認後に原本・保存シートが変わっています。訂正を登録しません')
                sheet_id = before['workflow'].get('saved_sheet_id')
                if not sheet_id:
                    raise Conflict('保存済みシートが必要です')
                if invoice and before['workflow'].get('state') != 'confirmed':
                    raise Conflict('確定済みの保存シートだけ納品書列を訂正できます')
                from .business_contracts import OWNER_INPUT_EXECUTION, SERVER_EXECUTION
                values = payload.model_dump(exclude={'native_upgrade'})
                event_kind = 'trial_invoice_columns' if invoice else 'trial_area_names'
                command = ('owner-invoice-' if invoice else 'owner-areas-') + hashlib.sha256(json.dumps({**values, 'saved_sheet_id':sheet_id}, sort_keys=True).encode()).hexdigest()
                old_status = run['status']
                if not output_only:
                    await run_blocking(store.update, ident, expected_generation=run['generation'], status='running')
                owner_token, server_token = OWNER_INPUT_EXECUTION.set(True), SERVER_EXECUTION.set(True)
                try:
                    operation = 'hospital_register_trial_invoice_columns' if invoice else 'hospital_register_trial_area_names'
                    result = await tools.execute(ident, run['generation'], operation, {'parameters':{
                        'ids':{'order_id':payload.order_id}, 'body':{**{k:v for k,v in values.items() if k != 'order_id'},'saved_sheet_id':sheet_id},
                        'reason':payload.reason}}, command)
                    if result.get('ok') is not True:
                        if not output_only:
                            await run_blocking(store.update, ident, expected_generation=run['generation'], status=old_status)
                        raise HTTPException(status_code=400, detail=result)
                    after = await tools.faxes.capture(run, matches[0])
                    key, expected = ('columns',payload.invoice_columns) if invoice else ('names',payload.names)
                    if after['signature'] != before['signature'] or after['sheet'] != before['sheet'] or result.get('data', {}).get(key) != expected:
                        raise Conflict('保存済みシート・原本の照合が一致しません')
                    await run_blocking(store.event, ident, event_kind, {**values, 'saved_sheet_id':sheet_id, 'command_id':command})
                    if output_only:
                        binding_hash=hashlib.sha256(json.dumps(current_binding,sort_keys=True).encode()).hexdigest()
                        exported=await tools.execute(ident,run['generation'],'hospital_export_delivery_notes',
                            {'parameters':{'query':{'order_id':payload.order_id}}},command+'-output-'+binding_hash)
                        if exported.get('ok') is not True or not exported.get('artifact'):
                            raise HTTPException(status_code=400,detail=exported)
                        final=await tools.faxes.capture(run,matches[0])
                        if final['signature'] != before['signature'] or final['sheet'] != before['sheet']:
                            raise Conflict('再出力後の保存済みシート・原本の照合が一致しません')
                        await run_blocking(store.event,ident,'trial_invoice_output',{'order_id':payload.order_id,
                            'artifact':exported['artifact'],'binding_sha256':binding_hash,'saved_sheet_id':sheet_id})
                except HTTPException:
                    raise
                except Exception:
                    if not output_only:
                        await run_blocking(store.update, ident, expected_generation=run['generation'], status='reconciliation_required')
                    raise
                finally:
                    OWNER_INPUT_EXECUTION.reset(owner_token)
                    SERVER_EXECUTION.reset(server_token)
                if not output_only:
                    await run_blocking(business.begin_reconciliation, run)
        if not output_only:
            await business.kick_many([ident], request.headers.get('authorization', ''))
        return await run_blocking(store.get, ident, actor.get())

    @app.post('/runs/{ident}/trial-area-names')
    @_complete_request
    async def trial_area_names(ident: str, payload: TrialAreaNames, request: Request):
        return await register_trial_order_input(ident, payload, request)

    @app.post('/runs/{ident}/trial-invoice-columns')
    @_complete_request
    async def trial_invoice_columns(ident: str, payload: TrialInvoiceColumns, request: Request):
        return await register_trial_order_input(ident,payload,request,invoice=True)

    @app.post("/runs/{ident}/stop")
    async def stop(ident: str):
        await asyncio.to_thread(store.get, ident, actor.get())
        async with control_lock(ident):
            await managed.stop(ident)
        return await asyncio.to_thread(store.get, ident, actor.get())

    @app.post("/runs/{ident}/rollback")
    @_complete_request
    async def rollback(ident: str):
        async with control_lock(ident):
            return await restore_run(ident)

    async def restore_run(ident):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        if run["status"] == "rolled_back":
            return run
        if run["status"] == "rollback_stop_pending":
            await managed.stop(ident)
            return await asyncio.to_thread(store.get, ident, actor.get())
        await managed.stop(ident)
        async with tools.lock(ident):
            stopped = await asyncio.to_thread(store.get, ident, actor.get())
            result = await sandbox.restore(stopped)
            await run_blocking(store.finish_rollback, ident, stopped['generation'], result)
        return await asyncio.to_thread(store.get, ident, actor.get())

    @app.post("/runs/{ident}/refresh-usage")
    async def refresh(ident: str):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        if run.get("task_id")=="lunch_import" and not run["session_id"] and run["status"] in ("waiting_input","stopped","rolled_back"):
            return {"run":run,"budget":await asyncio.to_thread(store.budget),"notice":"モデル開始前のためモデル利用料金はありません。"}
        release = (run["status"] == "completed"
                   and run["task_inputs"].get("business_workflow", {}).get("phase") == "completed")
        if run["reserved"] and release and not run["session_id"]:
            await run_blocking(store.release_unstarted_model, ident, run["generation"])
        else:
            await managed.refresh_usage(ident, release=bool(run["reserved"] and release),
                                        terminal_generation=run["generation"])
        return {"run": await asyncio.to_thread(store.get, ident), "budget": await asyncio.to_thread(store.budget)}

    @app.post("/runs/{ident}/sources")
    @_complete_request
    async def source(ident: str, request: Request, file: UploadFile = File(), domain: str = Form(), binding: str = Form()):
        run = await asyncio.to_thread(store.get, ident, actor.get())
        if run["status"] != "waiting_input":
            raise Conflict("確認待ちの依頼に原本を添付してください")
        if domain not in run["domains"]:
            raise Conflict("依頼対象の業務ではありません")
        values = json.loads(binding)
        required = {"facility_hint", "week_hint"} if domain == "hospital" else {"facility_id", "month"}
        if not isinstance(values, dict) or set(values) != required or not all(isinstance(v, str) and v.strip() for v in values.values()):
            raise ValueError("原本と照合した施設・期間を明示してください")
        if run.get("task_id")=="lunch_import":
            await authorize(request.headers.get("authorization", ""),run["domains"])
            inputs=run["task_inputs"]["inputs"]
            if values != {"facility_id":str(inputs["facility_id"]),"month":inputs["month"]}:
                raise Conflict("選択した学校・月と原本の照合内容が一致しません")
        content = await file.read(20*1024*1024+1)
        if not content or len(content) > 20*1024*1024:
            raise ValueError("原本は20MB以下で指定してください")
        if domain == "hospital" and not content.startswith(b"%PDF-"):
            raise ValueError("病院注文はPDF原本が必要です")
        def save_source():
            if hasattr(store, "ensure_local_run"):
                store.ensure_local_run(ident)
            source_id = secrets.token_hex(16)
            folder = sandbox.path(ident) / "sources"
            folder.mkdir(exist_ok=True)
            (folder / source_id).write_bytes(content)
            (folder / (source_id+".json")).write_text(json.dumps({"domain": domain, "binding": values,
                    "name": Path(file.filename or "source.pdf").name, "mime": file.content_type or "application/octet-stream"}))
            artifact = tools.artifact(ident, content, Path(file.filename or "source.pdf").name)
            store.event(ident, "source", {"source_id": source_id, "domain": domain, "binding": values, "artifact": artifact, "confirmed_by": actor.get()})
            return {"source_id": source_id, "artifact": artifact}

        return await run_blocking(save_source)

    @app.get("/runs/{ident}/question-drawings/{digest}")
    def question_drawing(ident: str, digest: str, question_id: str):
        run = store.get(ident, actor.get())
        question = store.pending_question(ident) if run['status'] == 'waiting_input' else None
        if not question or question.get('question_id') != question_id or question.get('question_map', {}).get('sha256') != digest:
            raise Conflict('現在表示中の質問の原本ではありません')
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise Conflict('原本の識別情報が不正です')
        path = sandbox.path(ident) / 'question-drawings' / (digest + '.svg')
        if not path.is_file() and hasattr(store, 'materialize_file'):
            store.materialize_file(path, expected=digest)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise Conflict('原本図面を確認できません')
        return FileResponse(path, media_type='image/svg+xml', headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "sandbox; default-src 'none'; style-src 'unsafe-inline'"})

    @app.get("/runs/{ident}/faxes/{fax_id}/preview/{review_id}")
    async def fax_preview(ident: str, fax_id: str, review_id: str, request: Request,
                          page: int | None = Query(None, ge=1)):
        from .fax_preview import read_overlay, render_original_page, review_evidence_id

        run = await run_blocking(store.get, ident, actor.get())
        authorization = request.headers.get("authorization", "")
        await authorize(authorization, run["domains"])
        item = await run_blocking(tools.faxes.item, ident, fax_id)
        review = item.get("review") if item else None
        if (not tools.faxes.active(run) or run["status"] in ("rolled_back", "rollback_stop_pending")
                or not review or review["id"] != review_id):
            raise Conflict("最新のFAX確認案を開いてください")
        headers = {"Cache-Control": "private, no-store"}
        if page is not None:
            def original_page():
                original = review["original"]
                row, _, pdf = verified_artifact(ident, original["id"])
                if row["sha256"] != item["snapshot"].get("sha256") or row["sha256"] != original.get("sha256"):
                    raise Conflict("確認案と原本PDFが一致しません")
                return render_original_page(pdf, page)
            data, count = await run_blocking(original_page)
            headers["X-Fax-Page-Count"] = str(count)
        else:
            evidence_id = review_evidence_id(review)
            order_id = item["snapshot"].get("order_id")
            if any(not isinstance(value, str) or not value.isalnum() or not value.isascii()
                   for value in (order_id, evidence_id)):
                raise Conflict("このOCR結果の重ね表示画像はありません")
            response = await sandbox.request(run, "hospital", "GET",
                f"/orders/{order_id}/workflow-v2/ocr-results/{evidence_id}", authorization=authorization)
            if not response.is_success:
                raise Conflict("このOCR結果の重ね表示画像を取得できません")
            if direct:
                overlay = await sandbox.request(run, 'hospital', 'GET',
                    f'/orders/{order_id}/workflow-v2/ocr-results/{evidence_id}/overlay', authorization=authorization)
                if not overlay.is_success:
                    raise Conflict('対象のOCR画像を取得できません')
                data = read_overlay(None, item, response.json(), remote=overlay.content)
            else:
                data = await run_blocking(read_overlay, sandbox.path(ident) / "data" / "hospital", item, response.json())
        current = await run_blocking(tools.faxes.item, ident, fax_id)
        latest = await run_blocking(store.get, ident, actor.get())
        if (latest["generation"] != run["generation"] or latest["status"] in ("rolled_back", "rollback_stop_pending")
                or not current or (current.get("review") or {}).get("id") != review_id):
            raise Conflict("最新のFAX確認案を開いてください")
        return Response(data, media_type="image/png", headers=headers)

    def verified_artifact(ident, artifact_id):
        run = store.get(ident, actor.get())
        if run["status"] in ("rolled_back", "rollback_stop_pending"):
            raise Conflict("復元前の出力は旧版です。履歴は保持されていますが業務出力として配布しません")
        with store.read() as db:
            row = db.execute("SELECT * FROM artifacts WHERE id=? AND run_id=?", (artifact_id, ident)).fetchone()
        if not row:
            raise KeyError(artifact_id)
        path = Path(row["path"])
        if not path.is_file() and hasattr(store, 'materialize_file'):
            store.materialize_file(path, expected=row['sha256'])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise Conflict("出力ファイルが変更されています")
        return row, path, data

    @app.get("/runs/{ident}/artifacts/{artifact_id}")
    def artifact(ident: str, artifact_id: str):
        row, path, _ = verified_artifact(ident, artifact_id)
        return FileResponse(path, filename=row["name"], headers={"X-Content-SHA256": row["sha256"]})

    @app.get("/assistant-workflow.css")
    def workflow_styles():
        return FileResponse(Path(__file__).resolve().parents[2] / "frontend/public/assistant-workflow.css", media_type="text/css", headers={"Cache-Control":"no-cache"})

    app.mount("/mcp", mcp.streamable_http_app())
    return app


def main():
    import uvicorn
    config_path = os.environ.get("SAWA_ASSISTANT_TRIAL_CONFIG")
    config = json.loads(Path(config_path).read_text()) if config_path else {"domains": {}}
    root = Path(__file__).resolve().parents[2] / "tmp" / "agent-assistant-trial"
    app = create_app(config, root)
    # This listener cannot be enabled on 0.0.0.0 by configuration.
    uvicorn.run(app, host="127.0.0.1", port=8128)


if __name__ == "__main__":
    main()
