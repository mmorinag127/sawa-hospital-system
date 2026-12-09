import json
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import Response

from src.http_middleware import configure_http_middleware
from src.lib.rate_limit import SlidingWindowLimiter, limiter
from src.lib.request_observability import outgoing_request_id_headers


def client():
    app = FastAPI()
    @app.api_route('/portal/auth/start', methods=['GET', 'POST'])
    def start():
        return outgoing_request_id_headers()
    @app.get('/health')
    def health():
        return {'status': 'ok'}
    @app.get('/pdf')
    def pdf():
        return Response(b'pdf', media_type='application/pdf')
    configure_http_middleware(app, portal_only=True)
    return TestClient(app)


def test_security_request_id_logging(monkeypatch, capsys):
    monkeypatch.setenv('LOG_FORMAT', 'json')
    response = client().get('/health', headers={'X-Request-Id': 'valid_123', 'Authorization': 'secret', 'X-Cloud-Trace-Context': 'a'*32+'/1;o=1'})
    assert response.headers['x-request-id'] == 'valid_123'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['x-frame-options'] == 'DENY'
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event['request_id'] == 'valid_123' and event['status_code'] == 200
    assert 'secret' not in json.dumps(event)
    assert event['logging.googleapis.com/trace'].endswith('/traces/'+'a'*32)


def test_pdf_frame_and_invalid_identifier():
    response = client().get('/pdf', headers={'X-Request-Id': 'invalid space'})
    assert len(response.headers['x-request-id']) == 32
    assert response.headers['x-frame-options'] == 'SAMEORIGIN'
    assert response.headers['content-security-policy'] == "frame-ancestors 'self'"


def test_read_only_portal_exemption(monkeypatch):
    monkeypatch.setenv('SAWA_RELEASE_READ_ONLY', '1')
    assert client().post('/portal/auth/start').status_code == 200


def test_rate_limit_and_ip_isolation(monkeypatch):
    monkeypatch.setenv('RATE_LIMIT_ENABLED', 'true')
    monkeypatch.setenv('PORTAL_AUTH_RATE_LIMIT_MAX', '1')
    limiter.windows.clear()
    c = client()
    assert c.get('/portal/auth/start', headers={'X-Forwarded-For': 'one, proxy'}).status_code == 200
    response = c.get('/portal/auth/start', headers={'X-Forwarded-For': 'one, proxy'})
    assert response.status_code == 429 and response.json() == {'detail': 'Too many requests'}
    assert response.headers['retry-after'] and response.headers['cache-control'] == 'no-store'
    assert c.get('/portal/auth/start', headers={'X-Forwarded-For': 'two'}).status_code == 200


def test_window_expiry_and_concurrency():
    limited = SlidingWindowLimiter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: limited.retry_after(('auth', 'ip'), 5, 60, now=1), range(20)))
    assert results.count(0) == 5
    assert limited.retry_after(('auth', 'ip'), 5, 60, now=61) == 0


def test_worker_cookie_forwarding_and_local_csrf(monkeypatch):
    import io
    import pytest
    from fastapi import HTTPException
    from starlette.requests import Request
    from src.api import auth
    monkeypatch.setattr(auth, 'AUTH_PROVIDER', 'portal')
    monkeypatch.setattr(auth, 'PORTAL_AUTH_ME_URL', 'https://portal.invalid/portal/auth/me')
    captured = []
    def upstream(request, timeout):
        captured.append((request, timeout))
        return io.BytesIO(b'{"role":"operator","account":"human@example.com","systems":["hospital"]}')
    monkeypatch.setattr(auth.urllib.request, 'urlopen', upstream)
    def request(csrf):
        return Request({'type': 'http', 'method': 'POST', 'path': '/ingest/upload', 'headers': [
            (b'cookie', b'__Host-sawa_session=ps_test; __Host-sawa_csrf=test'),
            (b'x-sawa-csrf', csrf), (b'origin', b'https://public.invalid'), (b'x-request-id', b'correlation')],
            'scheme':'https', 'server': ('worker.invalid',443), 'query_string':b''})
    with pytest.raises(HTTPException) as error:
        auth._portal_user(request(b'wrong'))
    assert error.value.status_code == 403 and captured == []
    assert auth._portal_user(request(b'test')).role == 'operator'
    forwarded, timeout = captured[0]
    headers = {key.lower(): value for key, value in forwarded.header_items()}
    assert timeout == 5 and headers['authorization'] == 'Bearer ps_test'
    assert headers['x-sawa-cookie-method'] == 'POST'
    assert headers['x-sawa-origin'] == 'https://public.invalid'
    assert headers['cookie'] == '__Host-sawa_csrf=test'
    assert headers['x-request-id'] == 'correlation'


def test_ocr_scopes_and_disable(monkeypatch):
    from starlette.requests import Request
    from src.lib.rate_limit import rate_limit_response
    monkeypatch.setenv('RATE_LIMIT_ENABLED', 'true')
    monkeypatch.setenv('OCR_RATE_LIMIT_MAX', '1')
    limiter.windows.clear()
    def request(path):
        return Request({'type': 'http', 'method': 'POST', 'path': path, 'headers': [],
                        'scheme': 'https', 'server': ('worker.invalid',443), 'query_string':b'', 'client': ('127.0.0.1',1)})
    assert rate_limit_response(request('/ingest/upload-preview')) is None
    for path in ['/ingest/upload', '/ingest/uploads/id/start', '/ingest/uploads/id/retry', '/ingest/retry']:
        assert rate_limit_response(request(path)).status_code == 429
    monkeypatch.setenv('RATE_LIMIT_ENABLED', 'false')
    assert rate_limit_response(request('/ingest/retry')) is None


def test_deploy_portal_auth_resolves_pushed_digest_without_containeranalysis(monkeypatch):
    import importlib
    from pathlib import Path
    import pytest

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'scripts'))
    subject = importlib.import_module('deploy_portal_auth')
    repo = 'asia-northeast2-docker.pkg.dev/sawahospitalsystem/backend/portal-auth'
    image = repo + ':stg-deadbeef'
    digest = repo + '@sha256:' + 'a' * 64
    calls = []

    def fake_run(args):
        calls.append(args)
        return json.dumps([digest, 'other-registry/portal-auth@sha256:' + 'b' * 64])

    monkeypatch.setattr(subject, 'run', fake_run)
    assert subject.resolve_pushed_digest(image) == digest
    assert calls == [['docker', 'image', 'inspect', image, '--format={{json .RepoDigests}}']]

    for bad_output in (
        '[]',
        json.dumps([digest, repo + '@sha256:' + 'c' * 64]),
        json.dumps(['other-registry/portal-auth@sha256:' + 'b' * 64]),
    ):
        monkeypatch.setattr(subject, 'run', lambda _args, out=bad_output: out)
        with pytest.raises(RuntimeError, match='immutable portal image required'):
            subject.resolve_pushed_digest(image)

    with pytest.raises(RuntimeError, match='immutable portal image required'):
        subject.resolve_pushed_digest(digest)
