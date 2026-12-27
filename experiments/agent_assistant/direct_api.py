"""Run the named workflows against registered services without a native worker."""
import hashlib
import json
from urllib.parse import urlsplit

import httpx

from .sandbox import Sandbox, run_blocking
from .store import Conflict


PREPARATION = {
    'hospital_pending_faxes': '未処理FAXのOCRを開始し、採用可能な結果が一つなら選択します。',
    'hospital_review_faxes': '原本と認識結果を確認します。訂正の採用と再OCRには別途承認が必要です。',
    'hospital_outputs': '確定済み注文を確認します。注文内容は変更しません。',
    'shift_absence': '対象職員の欠勤を勤務条件に登録し、勤務案を保存します。',
    'shift_next_month': '勤務案を作成して保存します。勤務表はまだ確定しません。',
    'shift_wishes': '登録済みの希望休・勤務条件を使い、勤務案を作成して保存します。',
    'shift_check': '人員不足と勤務条件を確認します。勤務表は変更しません。',
    'shift_export': '確定済み勤務表を確認します。勤務表は変更しません。',
    'lunch_import': '添付原本と抽出結果を保存します。献立への反映は確定承認後です。',
    'lunch_daily_bundle': '工程、作業工程表、厨房図面、動線図、実施価格を保存します。',
    'lunch_procurement': '発注案を保存します。発注の確定・送信は行いません。',
    'lunch_month_exports': '月間帳票の対象を確認します。登録内容は変更しません。',
}


class DirectAPI(Sandbox):
    direct = True

    def __init__(self, root, endpoints, store, *, transport=None):
        if set(endpoints) != {'hospital', 'shift', 'school-lunch'}:
            raise ValueError('3業務のAPI接続先を設定してください')
        for url in endpoints.values():
            p = urlsplit(url)
            if (not p.hostname or p.username is not None or p.password is not None or p.query or p.fragment
                    or p.scheme != 'https' and not (p.scheme == 'http' and p.hostname in ('127.0.0.1', 'localhost'))):
                raise ValueError('業務APIの接続先が不正です')
        super().__init__(root, {d: {'url': url.rstrip('/')} for d, url in endpoints.items()}, run_store=store)
        self.binding = hashlib.sha256(json.dumps(self.configs, sort_keys=True).encode()).hexdigest()
        # Bind saved requests to their business services. The shift web proxy
        # checks the user's Portal role and supplies the API's service token.
        self.request_urls = {domain: cfg['url'] for domain, cfg in self.configs.items()}
        for environment in ('stg', 'prod'):
            if self.request_urls['shift'] == f'https://shift-api-{environment}-avlnzjjrca-dt.a.run.app':
                self.request_urls['shift'] = f'https://shift-web-{environment}-avlnzjjrca-dt.a.run.app/api/backend'
                break
        self.transport = transport
        self.authorizations = {}

    def prepare(self, run):
        self.check_binding(run)
        self.path(run['id']).mkdir(parents=True, exist_ok=True)

    def check_binding(self, run):
        if run.get('purpose') != 'target_lookup' and run['task_inputs'].get('direct_api') != self.binding:
            raise Conflict('開始時と接続先が異なります。依頼の履歴を確認してください')

    async def start(self, run):
        self.check_binding(run)
        await run_blocking(self.require_active_run, run)

    async def ensure_domain(self, run, domain):
        if run['domains'] != [domain] or domain not in self.configs:
            raise Conflict('依頼の業務と接続先が一致しません')
        await self.start(run)

    def local_jobs(self, run):
        return []

    async def stop(self, run_id, *, expected_generation=None):
        if expected_generation is not None:
            current = await run_blocking(self.run_store.get, run_id)
            if current['generation'] != expected_generation:
                return False
        # Stop dispatch only. Committed work belongs to the business service.
        return True

    async def restore(self, run):
        raise Conflict('業務APIに保存された内容は巻き戻せません')

    async def request(self, run, domain, method, path, *, params=None, body=None,
                      authorization=None, files=None, revision=None):
        if method == 'GET' and run.get('status') == 'completed' and run['domains'] == [domain]:
            self.check_binding(run)
        else:
            await self.ensure_domain(run, domain)
        authorization = authorization or self.authorizations.get(run['id'])
        if not authorization or not authorization.startswith('Bearer '):
            raise Conflict('SAWAへ再ログインしてください')
        if (not path.startswith('/') or any(c in path for c in ('//', '..', '?', '#', '\\', '%'))
                or 'trial-' in path or method not in ('GET', 'POST', 'PUT')):
            raise Conflict('業務APIの操作先が不正です')
        if method != 'GET' and (run.get('purpose') == 'target_lookup'
                                or run['task_inputs'].get('direct_approved') is not True):
            raise Conflict('対象と変更内容の確認が必要です')
        headers = {'Authorization': authorization}
        if revision is not None:
            headers['If-Match'] = str(revision)
        async with httpx.AsyncClient(timeout=180, trust_env=False, follow_redirects=False,
                                     transport=self.transport) as client:
            return await client.request(method, self.request_urls[domain] + path, headers=headers,
                                        params=params, json=None if files else body,
                                        data=body if files else None, files=files)
