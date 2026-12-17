"""Each request owns copies of local trial databases and file stores.

Rollback discards the request's copies, never restores over a shared database.
Child processes are terminated and reaped before swapping directories.
"""
import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import sqlite3
import sys
import subprocess
from time import monotonic
import psutil

import httpx

from .store import Conflict
from .runtime import SCHOOL_RUNTIME_SETTINGS

MODULES = {"hospital": "src.main:app", "shift": "shift_scheduler_backend.main:app", "school-lunch": "src.main:app"}
# No inherited cloud/database credentials or queue destinations.
ENV_ALLOW = {"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_IDS", "AUTH_PROVIDER", "PORTAL_AUTH_ME_URL",
             "GEMINI_API_KEY", "GOOGLE_API_KEY", "PROCESS_GEMINI_MODEL", "WORKFLOW_V2_LLM_MODEL",
             "GOOGLE_APPLICATION_CREDENTIALS", "OCR_PIPELINE_BUCKET", "OCR_PIPELINE_URL", "OCR_PIPELINE_TARGET_AUDIENCE"} | set(SCHOOL_RUNTIME_SETTINGS)


def copy_tree(source, target):
    source, target = Path(source).resolve(), Path(target)
    if any(p.is_symlink() for p in source.rglob("*")):
        raise Conflict("試用データ内のシンボリックリンクは使用できません")
    shutil.copytree(source, target)


async def settle_process_task(task):
    """Keep ownership cleanup alive through repeated caller cancellation."""
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    return task.result(), cancelled


async def run_blocking(function, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    result, cancelled = await settle_process_task(task)
    if cancelled is not None:
        raise cancelled
    return result


def require_process_group_owner(pid, run_id, created=None):
    try:
        process = psutil.Process(pid)
        command = process.cmdline()
        if (created is not None and process.create_time() != created
                or run_id not in command
                or str(Path(__file__).with_name("domain_host.py")) not in command
                or os.getpgid(pid) != pid):
            raise Conflict("試用APIのプロセス所有権を確認できません")
    except (psutil.AccessDenied, PermissionError) as exc:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        raise Conflict("試用APIのプロセス所有権確認がOSに拒否されました。終了未確認です") from exc
    except psutil.NoSuchProcess:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            raise Conflict("残存プロセスグループの確認がOSに拒否されました。終了未確認です") from exc
        raise Conflict("残存プロセスグループの所有権を確認できません")
    return True


async def terminate_process_group(pid, wait, owner):
    waiting = asyncio.create_task(wait())
    try:
        # Reap an already-exited child before inspecting its command line.
        # A completed wait alone never proves that its process group is gone.
        await asyncio.sleep(0)
        if waiting.done():
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                await waiting
                return
            except PermissionError as exc:
                raise Conflict("試用APIの終了確認がOSに拒否されました。終了未確認です") from exc
        for action in (signal.SIGTERM, signal.SIGKILL):
            try:
                if owner():
                    os.killpg(pid, action)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                raise Conflict("試用APIの停止がOSに拒否されました。終了未確認です") from exc
            deadline = asyncio.get_running_loop().time() + 8
            while True:
                try:
                    os.killpg(pid, 0)
                    exists = True
                except ProcessLookupError:
                    exists = False
                except PermissionError as exc:
                    raise Conflict("試用APIの終了確認がOSに拒否されました。終了未確認です") from exc
                if not exists and waiting.done():
                    await waiting
                    return
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(.05)
        raise Conflict("試用APIのプロセスグループの終了を確認できません")
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)


class Sandbox:
    def __init__(self, root, configs, *, durable_store=None, run_store=None):
        self.root = Path(root).resolve()
        self.configs = configs
        self.durable_store = durable_store
        self.run_store = run_store if run_store is not None else durable_store
        self.children = {}
        self.tokens = {}
        self.urls = {}
        self.logs = {}
        self.completed_invoice_runs = set()
        self.lock = asyncio.Lock()

    def path(self, run_id):
        if len(run_id) != 32 or any(ch not in "0123456789abcdef" for ch in run_id):
            raise ValueError("invalid run id")
        return self.root / "runs" / run_id

    def prepare(self, run):
        school = run['domains'] == ['school-lunch']
        started = monotonic()
        directory = self.path(run["id"])
        directory.mkdir(parents=True, mode=0o700)
        before = directory / "before"
        before.mkdir()
        source_copy = run.get('task_inputs',{}).get('source_copy')
        for domain in run["domains"]:
            cfg = self.configs.get(domain)
            if not cfg:
                raise Conflict(f"{domain} の試用用データと実行設定が未設定です")
            if source_copy is not None:
                if (domain!='hospital' or run['domains']!=['hospital']
                        or run.get('task_id') not in ('hospital_review_faxes','hospital_outputs')
                        or source_copy.get('owner')!=run.get('owner') or self.durable_store is None):
                    raise Conflict('同じ利用者の病院作業コピーだけを引き継げます')
                self.durable_store.materialize_copy(source_copy,before/domain)
                if not (before/domain/'database.sqlite3').is_file():
                    raise Conflict('引継ぎ元の保存済みDBがありません')
                # Delivery receipts bind the original request root. Never replay
                # them or carry its transport identity into a new request.
                deliveries = before / domain / "local-deliveries"
                if deliveries.exists():
                    for receipt in deliveries.iterdir():
                        if receipt.name.startswith("."):
                            continue
                        if json.loads(receipt.read_text()).get("state") != "returned":
                            raise Conflict("未完了の配送があるため、元の依頼の処理結果を確認してください")
                    shutil.rmtree(deliveries)
                from .hospital_source import migrate_copy
                migrate_copy(before / domain / "database.sqlite3",
                             Path(cfg["baseline"]) / "database.sqlite3", cfg)
                continue
            baseline = Path(cfg["baseline"]).resolve()
            marker = baseline / "trial-manifest.json"
            if not marker.is_file() or json.loads(marker.read_text()).get("purpose") != "sawa-agent-isolated-trial":
                raise Conflict("試用専用と明示したbaselineが必要です")
            if not (baseline / "database.sqlite3").is_file():
                raise Conflict("試用DBがありません")
            hospital_source = run.get('task_inputs', {}).get('hospital_source')
            if domain == 'hospital' and hospital_source is not None:
                from .hospital_source import copy_registered
                copy_registered(before / domain, baseline, hospital_source, runtime=cfg)
                continue
            copy_tree(baseline, before / domain)
            # Online SQLite backup includes committed WAL contents, without copying locks.
            for suffix in ("-wal", "-shm"):
                (before / domain / ("database.sqlite3"+suffix)).unlink(missing_ok=True)
            with sqlite3.connect(f"file:{baseline / 'database.sqlite3'}?mode=ro", uri=True) as src:
                with sqlite3.connect(before / domain / "database.sqlite3") as dst:
                    src.backup(dst)
            if cfg.get('registered_source'):
                if domain != 'school-lunch':
                    raise Conflict('登録学校のコピー元は学校給食専用です')
                from .school_source import copy_registered
                copy_registered(before / domain)
        copy_tree(before, directory / "data")
        initialized = False
        for domain in run["domains"]:
            cfg = self.configs[domain]
            if not cfg.get("initialize_pending_sources"):
                continue
            if source_copy is not None:
                continue
            if domain != "hospital":
                raise Conflict("この試用初期化は病院注文専用です")
            worktree = Path(cfg["worktree"]).resolve()
            from .runtime import verify_source
            verify_source(worktree, cfg["source_manifest"])
            data = directory / "data" / domain
            token = self.tokens.setdefault((run["id"], domain), secrets.token_urlsafe(32))
            env = self.environment(run, domain, cfg, data, worktree, token, include_models=False)
            log = directory / "initialization.log"
            with log.open("wb") as output:
                result = subprocess.run([cfg["python"], str(Path(__file__).with_name("domain_host.py")), "--initialize", run["id"]],
                    cwd=data, env=env, stdout=output, stderr=output, timeout=60)
            if result.returncode:
                raise Conflict("試用原本の正規登録に失敗しました。初期化ログを確認してください")
            initialized = True
        if initialized:
            copy_tree(directory / "data", directory / "registered-before")
            os.replace(before, directory / "baseline-before-registration")
            os.replace(directory / "registered-before", before)
        if self.durable_store is not None and run.get('purpose') != 'target_lookup':
            if school:
                copied = monotonic()
                log = logging.getLogger('uvicorn.error')
                log.info('school_trial_source_ready run=%s seconds=%.3f', run['id'], copied-started)
                self.durable_store.persist_files(run['id'], expected_generation=run['generation'])
                log.info('school_trial_checkpoint_ready run=%s seconds=%.3f', run['id'], monotonic()-copied)
            else:
                self.durable_store.persist_files(run['id'])

    def environment(self, run, domain, cfg, data, worktree, token, *, include_models=True):
        if set(cfg.get("env", {})) - ENV_ALLOW:
            raise Conflict("試用プロセスに許可されていない環境設定があります")
        env = {k: os.environ[k] for k in ("PATH", "LANG", "SYSTEMROOT") if k in os.environ}
        env.update(cfg.get("env", {}))
        env["HOME"] = str(data / "home")
        Path(env["HOME"]).mkdir(exist_ok=True)
        if include_models and cfg.get("model_cache"):
            source_cache = Path(cfg["model_cache"]).resolve()
            target_cache = Path(env["HOME"]) / "model-cache"
            if not source_cache.is_dir():
                raise Conflict("固定OCRモデルのキャッシュが見つかりません")
            if any(p.is_symlink() and not p.resolve().is_relative_to(source_cache) for p in source_cache.rglob("*")):
                raise Conflict("OCRモデルのキャッシュが保存範囲外を参照しています")
            if not target_cache.exists():
                # Fixed image blobs are read-only. Only cache directories and
                # lock files belong to the request; copying weights consumes RAM
                # on Cloud Run's writable filesystem for no business benefit.
                def link_weight(source, destination):
                    if Path(source).name.endswith('.lock'):
                        Path(destination).touch()
                    else:
                        Path(destination).symlink_to(Path(source).resolve())
                shutil.copytree(source_cache, target_cache, copy_function=link_weight)
            env["HF_HOME"] = str(target_cache)
        uri = "sqlite:///"+str(data / "database.sqlite3")
        env.update({"DB_URI": uri, "DATABASE_URL": uri, "SAWA_TRIAL_TOKEN": token,
                    "ORT_DISABLE_TELEMETRY": "1",
                    "SAWA_ENVIRONMENT": "test",
                    "SAWA_TRIAL_MODULE": MODULES[domain], "SAWA_TRIAL_SOURCE": str(worktree / "backend"),
                    "SAWA_TRIAL_DATA": str(data), "SAWA_API_SERVICE_TOKEN": token,
                    "SAWA_REQUIRE_API_AUTH": "true",
                    "SAWA_AGENT_TRIAL_TRANSPORT": "request_local",
                    "OCR_ARTIFACT_DIR": str(data / "ocr-artifacts"),
                    "HOSPITAL_WORKFLOW_OCR_DELIVERY_PROCESS_LEASE_SECONDS": "1800",
                    "LOCAL_STORAGE_ROOT": str(data / "storage"), "STORAGE_ROOT": str(data / "storage"),
                    "OUTPUT_DIR": str(data / "outputs"), "ORDERS_OUTPUT_DIR": str(data / "outputs"),
                    "UPLOAD_DIR": str(data / "uploads"),
                    "ENABLE_DEV_SEED": "false", "AUTO_CREATE_SCHEMA": "false"})
        if domain == "hospital":
            # Native output services have separate storage settings. Bind every
            # one before import; their global /tmp defaults are outside this run.
            for setting, folder in {
                "ORDER_FORM_OUTPUT_DIR": "order-forms",
                "FAX_ORDER_FORM_OUTPUT_DIR": "fax-order-forms",
                "FAX_SOURCE_TEMPLATE_MATERIALIZED_DIR": "source-workbooks",
                "SYSTEM_EXPORT_DIR": "system-exports",
                "SHIPPING_OUTPUT_DIR": "shipping-outputs",
                "SHIPPING_EXPORT_DIR": "shipping-exports",
                "OCR_TRAINING_EXPORT_DIR": "ocr-training-exports",
            }.items():
                env[setting] = str(data / "outputs" / folder)
            if not cfg.get("facility_master_file"):
                raise Conflict("病院注文の試用用正本JSONの指定が必要です")
            master = (data / cfg["facility_master_file"]).resolve()
            if not master.is_relative_to(data) or not master.is_file():
                raise Conflict("試用コピー内の正本JSONが見つかりません")
            env["FACILITY_MASTER_PATH"] = str(master)
            # Native OCR needs its real storage/pipeline setup. Namespaces are
            # owned by this request even when an operator explicitly configures it.
            env["OCR_PIPELINE_INPUT_PREFIX"] = f"agent-trial/{run['id']}/input/"
            env["OCR_PIPELINE_OUTPUT_PREFIX"] = f"agent-trial/{run['id']}/output/"
        return env

    def require_active_run(self, run):
        if self.run_store is None or run.get("purpose") == "target_lookup":
            return
        current = self.run_store.get(run["id"])
        from .business_contracts import completed_invoice_order
        if current['generation']==run['generation'] and completed_invoice_order(current):
            return
        if current["generation"] != run["generation"] or current["status"] in (
                "completed", "stopping", "stopped", "rolled_back", "stop_pending", "rollback_stop_pending"):
            raise Conflict("依頼は停止または変更されました")

    async def start(self, run):
        await run_blocking(self.require_active_run, run)
        await self.release_completed()
        if self.durable_store is not None and run.get('purpose') != 'target_lookup':
            ensure_local = getattr(self.durable_store, 'ensure_local_run', None)
            if ensure_local is not None:
                await run_blocking(ensure_local, run['id'])
        async with self.lock:
            await run_blocking(self.require_active_run, run)
            processes = [process for key, process in self.children.items() if key[0] == run["id"]]
            known = {process.pid for process in processes}
            orphaned = any(json.loads(marker.read_text())["pid"] not in known
                           for marker in self.path(run["id"]).glob("*.process.json"))
            if orphaned or any(process.returncode is not None for process in processes):
                _, cancelled = await settle_process_task(asyncio.create_task(self._stop(run["id"])))
                if cancelled is not None:
                    raise cancelled
            await run_blocking(self.require_active_run, run)
        for domain in run["domains"]:
            await run_blocking(self.require_active_run, run)
            key = (run["id"], domain)
            if key in self.children and self.children[key].returncode is None:
                continue
            cfg = self.configs[domain]
            data = self.path(run["id"]) / "data" / domain
            worktree = Path(cfg["worktree"]).resolve()
            # Only the operator's dedicated named worktree can supply source.
            if cfg.get("source_manifest"):
                from .runtime import verify_source
                await run_blocking(verify_source, worktree, cfg["source_manifest"])
            elif not (worktree / ".git").is_file():
                raise Conflict("業務APIには専用Git worktreeを指定してください")
            token = self.tokens.setdefault(key, secrets.token_urlsafe(32))
            env = await run_blocking(self.environment, run, domain, cfg, data, worktree, token,
                                     include_models=self.needs_models(run, domain))
            if domain == "school-lunch":
                worker_key = (run["id"], "school-lunch-worker")
                if worker_key not in self.children or self.children[worker_key].returncode is not None:
                    worker_env = {**env, "SAWA_TRIAL_SOURCE": str(worktree / "worker"),
                                  "SAWA_TRIAL_MODULE": "service.main:app",
                                  "OCR_PIPELINE_ROOT": str(worktree / "ocr_pipeline"),
                                  "IMPLEMENTATION_PRICE_OCR_DISPATCH_MODE": "local",
                                  "IMPLEMENTATION_PRICE_OCR_LOCAL_TOKEN": token}
                    await self.launch(run, "school-lunch-worker", cfg["python"], data, worker_env)
                worker_token = self.tokens[worker_key]
                env.update(IMPLEMENTATION_PRICE_OCR_DISPATCH_MODE="local",
                           IMPLEMENTATION_PRICE_OCR_LOCAL_TOKEN=worker_token,
                           IMPLEMENTATION_PRICE_OCR_WORKER_URL=self.urls[worker_key],
                           IMPLEMENTATION_PRICE_OCR_WORKER_TIMEOUT_SECONDS="1800")
                # Worker validation reads the same captured local URL and timeout.
                # These are set in its child process before importing the native app.
            await self.launch(run, domain, cfg["python"], data, env)
            if domain == 'hospital' and cfg.get('initialize_pending_sources') and run.get('purpose') != 'target_lookup':
                async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
                    response = await client.post(self.urls[key] + '/__trial_resume_deliveries',
                        headers={'X-Trial-Token': self.tokens[key]})
                    response.raise_for_status()

    async def launch(self, run, domain, python, data, env):
        key = (run["id"], domain)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if domain == "school-lunch-worker":
            env.update(IMPLEMENTATION_PRICE_OCR_WORKER_URL=f"http://127.0.0.1:{port}",
                       IMPLEMENTATION_PRICE_OCR_WORKER_TIMEOUT_SECONDS="1800")
        # Stop must not finish between process creation and ownership registration.
        # Health polling stays outside the lock so stop never waits for readiness.
        async with self.lock:
            await run_blocking(self.require_active_run, run)
            if key in self.children and self.children[key].returncode is None:
                return
            log = open(self.path(run["id"]) / f"{domain}.log", "ab")
            cancelled = None
            try:
                creation = asyncio.create_task(asyncio.create_subprocess_exec(
                    python, str(Path(__file__).with_name("domain_host.py")), str(port), run["id"],
                    cwd=data, env=env, stdout=log, stderr=log, start_new_session=True))
                proc, cancelled = await settle_process_task(creation)
            except BaseException:
                log.close()
                raise
            self.logs[key] = log
            self.children[key] = proc
            marker = self.path(run["id"]) / f"{domain}.process.json"
            temporary = marker.with_name(f"{domain}.{proc.pid}.process.tmp")
            created = None
            try:
                token = env["SAWA_TRIAL_TOKEN"]
                self.tokens[key] = token
                self.urls[key] = f"http://127.0.0.1:{port}"
                created = psutil.Process(proc.pid).create_time()
                temporary.write_text(json.dumps({"pid": proc.pid, "created": created}))
                os.replace(temporary, marker)
            except BaseException:
                owner = lambda: require_process_group_owner(proc.pid, run["id"], created)
                await settle_process_task(asyncio.create_task(terminate_process_group(proc.pid, proc.wait, owner)))
                self.children.pop(key, None)
                self.logs.pop(key, None)
                self.tokens.pop(key, None)
                self.urls.pop(key, None)
                log.close()
                temporary.unlink(missing_ok=True)
                raise
            if cancelled is not None:
                await settle_process_task(asyncio.create_task(self._stop(run["id"])))
                raise cancelled
        try:
            async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
                for _ in range(600):
                    await run_blocking(self.require_active_run, run)
                    if proc.returncode is not None:
                        raise Conflict(f"{domain} のAPIが起動できません。試用ログを確認してください")
                    try:
                        response = await client.get(self.urls[key]+"/__trial_identity", headers={"X-Trial-Token": token})
                        if response.status_code == 200 and response.json().get("data") == str(data):
                            return
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(.1)
                raise Conflict(f"{domain} のAPI起動が時間切れです")
        except BaseException:
            await self.stop(run["id"], expected_generation=run.get("generation"))
            raise

    @staticmethod
    def needs_models(run, domain):
        if run.get('purpose') == 'target_lookup' or domain == 'shift':
            return False
        from .tasks import TASKS
        task_id = run.get('task_id')
        if task_id not in TASKS:
            return True
        return task_id in {'hospital_pending_faxes', 'hospital_review_faxes', 'lunch_import'}

    async def release_completed(self, run_id=None, *, expected_generation=None):
        if self.run_store is None:
            return False
        candidates = {run_id} if run_id else {key[0] for key in self.children}
        if run_id is None:
            candidates.update(marker.parent.name for marker in (self.root / 'runs').glob('*/*.process.json'))
        for ident in candidates:
            if ident in self.completed_invoice_runs:
                continue
            try:
                current = await run_blocking(self.run_store.get, ident)
            except KeyError:
                if run_id is not None:
                    raise
                # Target lookups have owned temporary processes, not ledger runs.
                # Never stop them (or any unrecognized process) as completed work.
                continue
            if current['status'] != 'completed' or (expected_generation is not None and current['generation'] != expected_generation):
                if run_id is not None:
                    return False
                continue
            resources = any(key[0] == ident for key in self.children) or any(self.path(ident).glob('*.process.json'))
            resources = resources or any((self.path(ident) / 'data' / domain / 'home' / 'model-cache').exists() for domain in self.configs)
            if not await self.stop(ident, expected_generation=current['generation']):
                return False
            if resources and self.durable_store is not None:
                await run_blocking(self.durable_store.persist_files, ident)
            if resources:
                await run_blocking(self.run_store.event, ident, 'native_completed_cleanup',
                                   {'generation': current['generation'], 'processes_remaining': 0, 'model_caches_remaining': 0})
        return True

    async def stop(self, run_id, *, expected_generation=None):
        stopped, cancelled = await settle_process_task(asyncio.create_task(self._locked_stop(run_id, expected_generation)))
        if cancelled is not None:
            raise cancelled
        return stopped

    async def _locked_stop(self, run_id, expected_generation=None):
        async with self.lock:
            if expected_generation is not None and self.run_store is not None:
                if (await run_blocking(self.run_store.get, run_id))["generation"] != expected_generation:
                    return False
            await self._stop(run_id)
            return True

    async def _stop(self, run_id):
        # After a gateway restart, identify our own children by PID, creation time
        # and exact launch marker. Never kill another task's reused PID.
        failures = []
        for marker in self.path(run_id).glob("*.process.json"):
            try:
                info = json.loads(marker.read_text())
                if any(key[0] == run_id and process.pid == info["pid"]
                       for key, process in self.children.items()):
                    continue
                try:
                    process = psutil.Process(info["pid"])
                    await terminate_process_group(process.pid, lambda: asyncio.to_thread(process.wait, 16),
                        lambda: require_process_group_owner(process.pid, run_id, info["created"]))
                except psutil.NoSuchProcess:
                    try:
                        os.killpg(info["pid"], 0)
                    except ProcessLookupError:
                        pass
                    else:
                        raise Conflict("試用APIの子プロセスが残っています。復元を停止しました")
                marker.unlink()
            except Exception as exc:
                failures.append(exc)
        keys = [key for key in self.children if key[0] == run_id]
        async def terminate_owned(key):
            process = self.children[key]
            info = json.loads((self.path(run_id) / f"{key[1]}.process.json").read_text())
            if info["pid"] != process.pid:
                raise Conflict("試用APIのプロセス所有権が一致しません")
            await terminate_process_group(process.pid, process.wait,
                lambda: require_process_group_owner(process.pid, run_id, info["created"]))
        outcomes = await asyncio.gather(*(terminate_owned(key) for key in keys), return_exceptions=True)
        failures.extend(outcome for outcome in outcomes if isinstance(outcome, BaseException))
        if failures:
            raise failures[0]
        for key in keys:
            self.children.pop(key)
            self.urls.pop(key, None)
            self.tokens.pop(key, None)
            self.logs.pop(key).close()
            (self.path(run_id) / f"{key[1]}.process.json").unlink(missing_ok=True)
        # These are rebuildable execution caches, never rollback or output data.
        # Stop all native writers before reclaiming Cloud Run's memory-backed disk.
        for domain in self.configs:
            cache = self.path(run_id) / 'data' / domain / 'home' / 'model-cache'
            if cache.exists():
                shutil.rmtree(cache)

    async def restore(self, run):
        result, cancelled = await settle_process_task(asyncio.create_task(self._restore(run)))
        if cancelled is not None:
            raise cancelled
        return result

    async def _restore(self, run):
        async with self.lock:
            if self.run_store is not None:
                current = await run_blocking(self.run_store.get, run['id'])
                if current['generation'] != run['generation'] or current['status'] not in ('stopped', 'stop_pending', 'rollback_stop_pending'):
                    raise Conflict('復元対象の依頼が変更されています')
            await self._stop(run['id'])
            if self.run_store is not None and (await run_blocking(self.run_store.get, run['id']))['generation'] != run['generation']:
                raise Conflict('停止中に復元対象の依頼が変更されています')
            return await run_blocking(self.restore_files, run)

    def restore_files(self, run):
        if self.durable_store is not None:
            ensure_local = getattr(self.durable_store, 'ensure_local_run', None)
            if ensure_local is not None:
                ensure_local(run['id'])
        directory = self.path(run["id"])
        if not (directory / "before").is_dir():
            raise Conflict("復元元がありません。元に戻したとは扱いません")
        replacement = directory / "restored"
        if replacement.exists():
            raise Conflict("前の復元が未確定です")
        copy_tree(directory / "before", replacement)
        # The original modified data remains available for inspection.
        archive = directory / ("discarded-"+secrets.token_hex(6))
        os.replace(directory / "data", archive)
        try:
            os.replace(replacement, directory / "data")
        except BaseException:
            os.replace(archive, directory / "data")
            raise
        return {"restored": True, "scope": "this_request_sandbox", "archive": archive.name,
                "notice": "試用データを依頼開始前へ戻しました。API利用料金は戻りません。"}

    def local_jobs(self, run):
        jobs = []
        if self.durable_store is not None and hasattr(self.durable_store, 'has_local_run') and not self.durable_store.has_local_run(run['id']):
            prefixes = [domain + '/local-deliveries/' for domain in run['domains']]
            for relative, content in self.durable_store.checkpoint_files(run['id'], prefixes):
                parts = Path(relative).parts
                if len(parts) != 3 or parts[-1].startswith('.'):
                    continue
                receipt = json.loads(content)
                contract = receipt.pop('contract', {})
                jobs.append({'domain': parts[0], 'receipt': parts[-1], **receipt,
                             'kind': contract.get('kind', 'solve'), 'generation': contract.get('generation')})
            return jobs
        for domain in run["domains"]:
            for path in (self.path(run["id"]) / "data" / domain / "local-deliveries").glob("*"):
                if path.name.startswith("."):
                    continue
                receipt = json.loads(path.read_text())
                contract = receipt.pop("contract", {})
                jobs.append({"domain": domain, "receipt": path.name, **receipt,
                             "kind": contract.get("kind", "solve"), "generation": contract.get("generation")})
        return jobs

    async def ensure_domain(self, run, domain):
        key = (run["id"], domain)
        if domain not in run["domains"]:
            raise Conflict("依頼対象の試用APIが起動していません")
        process = self.children.get(key)
        if key not in self.urls or (process is not None and process.returncode is not None):
            # Restored approvals also call native reads without a model resume.
            # Starting the owned copy does not retry the HTTP/business operation.
            await self.start(run)
        if key not in self.urls:
            raise Conflict("依頼対象の試用APIが起動していません")

    async def request(self, run, domain, method, path, *, params=None, body=None, authorization=None, files=None, revision=None):
        await self.ensure_domain(run, domain)
        key = (run['id'], domain)
        headers = {"X-Trial-Token": self.tokens[key], "X-Sawa-Service-Token": self.tokens[key]}
        if authorization:
            headers["Authorization"] = authorization
        if revision is not None:
            headers["If-Match"] = str(revision)
        async with httpx.AsyncClient(timeout=180, follow_redirects=False, trust_env=False) as client:
            return await client.request(method, self.urls[key]+path, params=params, json=body if files is None else None,
                                        data=body if files is not None else None, files=files, headers=headers)
