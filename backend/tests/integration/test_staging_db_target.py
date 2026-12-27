"""Credential-free cloud fixtures; both callers must stop before opening a DB."""
from copy import deepcopy
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
import staging_db_target as gate
import verify_stg_menu_master_ui as live
import run_stg_menu_master_migration as migration


@pytest.mark.parametrize('options, expected', [({}, 20), ({'timeout': 60}, 60)])
def test_http_timeout_and_complete_body_preserved(monkeypatch, options, expected):
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    response.read.return_value = b'{"complete":true}'
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(gate.urllib.request, 'build_opener', Mock(return_value=opener))
    assert gate.read_http('https://example.invalid', 'private-token', **options) == (200, b'{"complete":true}')
    opener.open.assert_called_once()
    assert opener.open.call_args.kwargs == {'timeout': expected}
    assert opener.open.call_args.args[0].get_header('Authorization') == 'Bearer private-token'
    response.read.assert_called_once_with(2_000_001)


@pytest.mark.parametrize('timeout', [0, -1, float('nan'), float('inf'), -float('inf'), True, None, '60'])
def test_http_invalid_timeout_stops_before_transport(monkeypatch, timeout):
    build = Mock()
    monkeypatch.setattr(gate.urllib.request, 'build_opener', build)
    with pytest.raises(gate.StagingConfigBlocked, match='^staging-db-http-timeout-invalid$'):
        gate.read_http('https://example.invalid', timeout=timeout)
    build.assert_not_called()


@pytest.mark.parametrize('phase', ['open', 'body'])
def test_http_timeout_propagates_without_retry(monkeypatch, phase):
    from unittest.mock import MagicMock
    error = TimeoutError('private-token')
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    opener = Mock()
    opener.open.return_value = response
    if phase == 'open':
        opener.open.side_effect = error
    else:
        response.read.side_effect = error
    monkeypatch.setattr(gate.urllib.request, 'build_opener', Mock(return_value=opener))
    with pytest.raises(TimeoutError) as caught:
        gate.read_http('https://example.invalid', timeout=60)
    assert caught.value is error
    opener.open.assert_called_once()
    assert response.read.call_count == (1 if phase == 'body' else 0)


DOWNLOAD = '/artifacts-downloads/namespaces/sawahospitalsystem/repositories/backend/downloads/synthetic-download-id'
BLOB = 'https://' + gate.REGISTRY + '/v2/sawahospitalsystem/backend/backend/blobs/sha256:' + 'a' * 64


def redirect_transport(monkeypatch, location, *, code=302, second_status=200):
    from io import BytesIO
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = second_status
    response.read.return_value = b'complete-config'
    opener = Mock()
    opener.open.side_effect = [gate.urllib.error.HTTPError(BLOB, code, 'synthetic redirect',
                                                       {'Location': location}, BytesIO()), response]
    monkeypatch.setattr(gate.urllib.request, 'build_opener', Mock(return_value=opener))
    return opener


@pytest.mark.parametrize('code', [301, 302, 303, 307, 308])
@pytest.mark.parametrize('location, expected', [
    (DOWNLOAD, 'https://' + gate.REGISTRY + DOWNLOAD),
    ('https://storage.googleapis.com/synthetic/config?signature=synthetic',
     'https://storage.googleapis.com/synthetic/config?signature=synthetic'),
])
def test_registry_blob_redirect_keeps_complete_bytes_and_drops_authorization(monkeypatch, code, location, expected):
    opener = redirect_transport(monkeypatch, location, code=code)
    assert gate.read_http(BLOB, 'private-access-sentinel', blob_redirect=True, timeout=60) == (200, b'complete-config')
    first, second = opener.open.call_args_list
    assert first.args[0].get_header('Authorization') == 'Bearer private-access-sentinel'
    assert second.args[0].get_header('Authorization') is None
    assert second.args[0].full_url == expected
    assert first.kwargs == second.kwargs == {'timeout': 60}


@pytest.mark.parametrize('location', [
    '', '//storage.googleapis.com/config', 'http://storage.googleapis.com/config',
    'https://storage.googleapis.com.evil.invalid/config',
    'https://storage.googleapis.com:8443/config', 'https://storage.googleapis.com:invalid/config',
    'https://user:private-access-sentinel@storage.googleapis.com/config',
    'https://storage.googleapis.com/config#private-access-sentinel',
    'https://' + gate.REGISTRY + DOWNLOAD,
    DOWNLOAD + '?signature=private-access-sentinel', DOWNLOAD + '#private-access-sentinel',
    DOWNLOAD.replace('sawahospitalsystem', 'other-project'),
    DOWNLOAD.replace('/backend/', '/other-repository/'),
    DOWNLOAD.replace('synthetic-download-id', '../synthetic-download-id'),
    DOWNLOAD.replace('synthetic-download-id', '%2e%2e%2fsynthetic-download-id'),
    '/other/..' + DOWNLOAD, '/.' + DOWNLOAD, DOWNLOAD.replace('/downloads/', '/other/../downloads/'),
    DOWNLOAD.replace('synthetic-download-id', '..'), DOWNLOAD.replace('synthetic-download-id', '.'),
    '\n' + DOWNLOAD, DOWNLOAD.replace('synthetic-download-id', 'synthetic\tdownload'),
    '/v2/sawahospitalsystem/backend/backend/blobs/synthetic-download-id',
])
def test_registry_blob_unknown_redirect_stops_without_leaking_location(monkeypatch, location):
    opener = redirect_transport(monkeypatch, location)
    with pytest.raises(gate.StagingConfigBlocked) as caught:
        gate.read_http(BLOB, 'private-access-sentinel', blob_redirect=True)
    assert str(caught.value) == 'staging-db-registry-blob-redirect-target-rejected'
    opener.open.assert_called_once()


@pytest.mark.parametrize('source', [
    BLOB.replace(gate.REGISTRY, 'other.invalid'),
    BLOB.replace('https:', 'http:'),
    BLOB.replace('/v2/sawahospitalsystem/backend/', '/v2/other-project/backend/'),
])
def test_relative_download_requires_the_original_pinned_registry(monkeypatch, source):
    opener = redirect_transport(monkeypatch, DOWNLOAD)
    with pytest.raises(gate.StagingConfigBlocked, match='^staging-db-registry-blob-redirect-target-rejected$'):
        gate.read_http(source, blob_redirect=True)
    opener.open.assert_called_once()


def test_blob_redirect_does_not_follow_a_second_redirect(monkeypatch):
    opener = redirect_transport(monkeypatch, DOWNLOAD, second_status=302)
    assert gate.read_http(BLOB, 'private-access-sentinel', blob_redirect=True) == (302, b'complete-config')
    assert opener.open.call_count == 2
    assert opener.open.call_args.args[0].get_header('Authorization') is None


def test_image_config_still_rejects_redirected_content_with_a_wrong_digest(monkeypatch):
    import hashlib
    import json
    expected_config = 'sha256:' + hashlib.sha256(b'expected-config').hexdigest()
    manifest = json.dumps({'config': {'digest': expected_config}}).encode()
    manifest_digest = 'sha256:' + hashlib.sha256(manifest).hexdigest()
    read = Mock(side_effect=[(200, manifest), (200, b'different-config')])
    monkeypatch.setattr(gate, 'read_http', read)
    with pytest.raises(gate.StagingConfigBlocked, match='^staging-db-image-config-digest-mismatch$'):
        gate.image_config(gate.REGISTRY + '/sawahospitalsystem/backend/backend@' + manifest_digest,
                          'backend', 'private-access-sentinel')
    assert read.call_args.kwargs['blob_redirect'] is True


def install_cloud(monkeypatch):
    documents, images, calls = {}, {}, []
    for service, component in [('order-web-stg', 'frontend'), ('worker-stg', 'backend')]:
        name = service + '-r1'
        image = gate.REGISTRY + '/sawahospitalsystem/backend/' + component + '@sha256:' + 'a' * 64
        env = [{'name': k, 'value': v} for k,v in {
            'DB_HOST':'/cloudsql/' + gate.INSTANCE, 'DB_NAME':'orders', 'DB_USER':'orders_app',
            'API_PROXY_TARGET':gate.WORKER_URL}.items()]
        env.append({'name':'DB_PASSWORD','valueFrom':{'secretKeyRef':{'name':'test-secret','key':'1'}}})
        template = {'metadata':{'annotations':{'run.googleapis.com/cloudsql-instances':gate.INSTANCE}},
                    'spec':{'containers':[{'image':image, 'env':env}]}}
        documents['services',service] = {'metadata':{'generation':1},'spec':{'template':deepcopy(template)},
            'status':{'url':gate.SERVICE_URLS[service], 'observedGeneration':1,'latestCreatedRevisionName':name,'latestReadyRevisionName':name,
                      'traffic':[{'percent':100,'revisionName':name}]}}
        revision = deepcopy(template)
        revision['metadata']['name'] = name
        revision['status'] = {'conditions':[{'type':'Ready','status':'True'}], 'imageDigest':image}
        documents['revisions',name] = revision
        images[image] = {'Env':[]}
    def describe(*args):
        calls.append(args)
        assert args[0] == 'run' and args[2] == 'describe'
        assert args[4:] == ('--project=sawahospitalsystem','--region=asia-northeast2')
        return deepcopy(documents[args[1],args[3]])
    monkeypatch.setattr(gate.transport, '_run_gcloud_json', describe)
    secret = Mock(return_value='private-password-sentinel')
    monkeypatch.setattr(gate.transport, '_load_secret', secret)
    monkeypatch.setattr(gate, '_access_token', Mock(return_value='private-access-sentinel'))
    monkeypatch.setattr(gate, 'image_config', lambda digest, component, token: deepcopy(images[digest]))
    return documents, images, calls, secret


@pytest.fixture
def cloud_case(monkeypatch):
    return install_cloud(monkeypatch)


def env_set(descriptor, key, value):
    entries = descriptor['spec']['containers'][0]['env']
    entries[:] = [e for e in entries if e['name'] != key]
    if value is not None:
        entries.append({'name':key, 'value':value})


def load(service='order-web-stg', **kwargs):
    return gate.load_service_db_config(gate.PROJECT, gate.REGION, service, **kwargs)


def test_actual_shape_resolves_both_active_and_intended_without_new_env(cloud_case):
    for service in ('order-web-stg','worker-stg'):
        config = load(service)
        assert (config.instance_connection_name, config.db_name, config.db_user) == (gate.INSTANCE, 'orders', 'orders_app')
        assert config.db_password == 'private-password-sentinel'
        assert 'private-password' not in repr(config)


@pytest.mark.parametrize('service', ['order-web-stg', 'worker-stg'])
@pytest.mark.parametrize('case', ['retired', 'not-ready', 'not-retired', 'active', 'image', 'database'])
def test_retired_intended_revision_requires_ready_and_identical_runtime(cloud_case, service, case):
    documents, images, _, _ = cloud_case
    data = documents['services', service]
    active = service + '-r1'
    intended = service + '-r2'
    data['status']['latestCreatedRevisionName'] = intended
    data['status']['latestReadyRevisionName'] = service + '-profile'
    revision = deepcopy(documents['revisions', active])
    revision['metadata']['name'] = intended
    revision['status']['conditions'] = [
        {'type': 'Ready', 'status': 'True', 'reason': 'Retired'},
        {'type': 'Active', 'status': 'False', 'reason': 'Retired'},
    ]
    documents['revisions', intended] = revision
    if case == 'not-ready':
        revision['status']['conditions'][0]['status'] = 'False'
    elif case == 'not-retired':
        revision['status']['conditions'][0].pop('reason')
    elif case == 'active':
        data['status']['traffic'][0]['revisionName'] = intended
    elif case == 'image':
        digest = revision['status']['imageDigest'][:-64] + 'b' * 64
        images[digest] = {'Env': []}
        revision['status']['imageDigest'] = digest
    elif case == 'database':
        env_set(revision, 'DB_NAME', 'different-database')
        env_set(data['spec']['template'], 'DB_NAME', 'different-database')
    if case == 'retired':
        assert load(service).db_name == 'orders'
    else:
        with pytest.raises(gate.StagingConfigBlocked):
            load(service)


@pytest.mark.parametrize('attachment',[gate.INSTANCE,gate.INSTANCE+',sawahospitalsystem:asia-northeast2:school-lunch-stg'])
def test_staging_agent_sidecar_keeps_ingress_as_database_source(cloud_case,attachment):
    documents, _, _, _ = cloud_case
    for descriptor in (documents['services', 'order-web-stg']['spec']['template'],
                       documents['revisions', 'order-web-stg-r1']):
        descriptor['metadata']['annotations']['run.googleapis.com/cloudsql-instances']=attachment
        front = descriptor['spec']['containers'][0]
        front['ports'] = [{'containerPort': 8080}]
        descriptor['spec']['containers'].append({'name': 'agent-runtime',
            'image': gate.REGISTRY + '/sawahospitalsystem/backend/agent-runtime@sha256:' + 'b' * 64,
            'env': [{'name': 'DB_HOST', 'value': 'must-not-be-used-as-ingress'}]})
    del documents['revisions', 'order-web-stg-r1']['status']['imageDigest']
    assert load().db_name == 'orders'


@pytest.mark.parametrize('case', ['single', 'multiple', 'missing', 'mismatch', 'duplicate'])
def test_bootstrap_instance_cli_uses_strict_runtime_target(cloud_case, monkeypatch, capsys, case):
    documents, _, _, _ = cloud_case
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_WORKFLOW_REF', 'mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main')
    if case == 'multiple':
        test_staging_agent_sidecar_keeps_ingress_as_database_source(
            cloud_case, gate.INSTANCE + ',sawahospitalsystem:asia-northeast2:school-lunch-stg')
    for descriptor in (documents['services', 'order-web-stg']['spec']['template'], documents['revisions', 'order-web-stg-r1']):
        annotations = descriptor['metadata']['annotations']
        if case == 'missing':
            annotations.clear()
        elif case == 'duplicate':
            annotations['run.googleapis.com/cloudsql-instances'] = gate.INSTANCE + ',' + gate.INSTANCE
        elif case == 'mismatch':
            env_set(descriptor, 'DB_HOST', '/cloudsql/sawahospitalsystem:asia-northeast2:school-lunch-stg')
    result = gate.main(['--instance-only', '--project-id', gate.PROJECT, '--region', gate.REGION, '--service', 'order-web-stg'])
    output = capsys.readouterr()
    if case in ('single', 'multiple'):
        assert result == 0 and output.out == gate.INSTANCE + '\n' and output.err == ''
    else:
        assert result == 1 and output.out == '' and output.err.startswith('staging-db-')
    assert 'private-password' not in output.out + output.err
    assert 'private-access' not in output.out + output.err


def test_instance_cli_rejects_local_and_masks_unexpected_errors(monkeypatch, capsys):
    argv = ['--instance-only', '--project-id', gate.PROJECT, '--region', gate.REGION, '--service', 'order-web-stg']
    resolver = Mock(side_effect=RuntimeError('private-password'))
    monkeypatch.setattr(gate, 'load_service_db_config', resolver)
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    assert gate.main(argv) == 1
    resolver.assert_not_called()
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_WORKFLOW_REF', 'mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main')
    assert gate.main(argv) == 1
    output = capsys.readouterr()
    assert output.out == '' and 'private-password' not in output.err
    assert 'staging-db-target-resolution-failed' in output.err


def test_both_staging_bootstraps_share_the_proxy_resolver():
    from scripts import portal_automation_db_bootstrap as portal, price_automation_db_bootstrap as price
    assert portal._load_staging_service_db_config is gate.load_service_db_config
    assert price._load_service_db_config is gate.load_service_db_config
    assert portal._load_service_db_config is gate.transport._load_service_db_config
    shell = (ROOT / 'scripts/bootstrap_automation_user.sh').read_text()
    assert 'staging_db_target.py --instance-only' in shell
    assert 'cloudsql-instances' not in shell
    assert '"$proxy" --address 127.0.0.1 --port 5432 "$instance"' in shell


@pytest.mark.parametrize('case', ['single', 'multiple', 'blocked'])
@pytest.mark.parametrize('system', ['shift', 'school-lunch'])
def test_bootstrap_shell_passes_one_resolved_target_and_stops_on_failure(cloud_case, tmp_path, case, system):
    import json
    import os
    import subprocess
    if case == 'multiple':
        test_staging_agent_sidecar_keeps_ingress_as_database_source(
            cloud_case, gate.INSTANCE + ',sawahospitalsystem:asia-northeast2:school-lunch-stg')
    instance = load('worker-stg').instance_connection_name
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    (tmp_path / 'backend').mkdir()
    log = tmp_path / 'calls.jsonl'
    proxy = tmp_path / 'proxy-template'
    header = '#!' + sys.executable + '\nimport os, sys, json, time\n'
    proxy.write_text(header +
        'with open(os.environ["CALL_LOG"], "a") as f: f.write(json.dumps(["proxy", *sys.argv[1:]]) + "\\n")\n'
        'import signal\n'
        'with open(os.environ["READY_PIPE"], "wb", buffering=0) as pipe: pipe.write(b"1"*30)\n'
        'signal.pause()\n')
    programs = {
        'uv': header +
            'resolve = "--instance-only" in sys.argv\n'
            'with open(os.environ["CALL_LOG"], "a") as f: f.write(json.dumps(["resolve" if resolve else "db", *sys.argv[1:]]) + "\\n")\n'
            'if resolve:\n'
            ' if os.environ["CASE"] == "blocked": sys.exit(1)\n'
            ' print(os.environ["RESOLVED_INSTANCE"])\n',
        'curl': header + 'import shutil\nshutil.copyfile(os.environ["PROXY_TEMPLATE"], sys.argv[sys.argv.index("-o") + 1])\n',
        'sha256sum': '#!/bin/sh\ncat >/dev/null\n',
        'readiness': header +
            'import socket, signal\n'
            'signal.alarm(5)\n'
            'with open(os.environ["READY_PIPE"], "rb", buffering=0) as pipe: assert pipe.read(1) == b"1"\n'
            'with open(os.environ["CALL_LOG"], "a") as f: f.write(json.dumps(["readiness", *sys.argv[1:]]) + "\\n")\n'
            'sys.exit(1 if os.environ["READINESS"] == "timeout" else 0)\n',
        'sleep': header +
            'with open(os.environ["CALL_LOG"], "a") as f: f.write(json.dumps(["sleep", *sys.argv[1:]]) + "\\n")\n',
    }
    for name, content in programs.items():
        path = binaries / name
        path.write_text(content)
        path.chmod(0o700)
    fifo = tmp_path / 'ready.fifo'
    os.mkfifo(fifo)
    environment = {**os.environ, 'READY_PIPE': str(fifo), 'PATH': str(binaries) + os.pathsep + os.defpath,
        'GITHUB_ACTIONS': 'true', 'GITHUB_WORKFLOW_REF': 'mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main', 'GITHUB_REF': 'refs/heads/main',
        'AUTOMATION_AUTH_EMAIL': 'synthetic-shift', 'SCHOOL_LUNCH_AUTOMATION_AUTH_EMAIL': 'synthetic-school',
        'PROJECT_ID': gate.PROJECT, 'REGION': gate.REGION, 'WEB_SERVICE': 'order-web-stg', 'WORKER_SERVICE': 'worker-stg',
        'CASE': case, 'CALL_LOG': str(log), 'PROXY_TEMPLATE': str(proxy), 'RESOLVED_INSTANCE': instance}
    # Replace only Bash's socket probe in a temporary copy; exercise its real
    # resolver, proxy arguments, retry loop and DB invocation without any socket.
    source = (ROOT / 'scripts/bootstrap_automation_user.sh').read_text()
    probe = '(echo > /dev/tcp/127.0.0.1/5432)'
    assert source.count(probe) == 1
    shell = tmp_path / 'bootstrap.sh'
    shell.write_text(source.replace(probe, 'readiness 127.0.0.1 5432'))
    for readiness in (['ready'] if case == 'blocked' else ['ready', 'timeout']):
        log.unlink(missing_ok=True)
        environment['READINESS'] = readiness
        keepalive = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            result = subprocess.run(['bash', str(shell), 'stg', system],
                cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=15)
        finally:
            os.close(keepalive)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        expected = [['resolve', 'run', '--extra', 'dev', 'python',
            '../scripts/staging_db_target.py', '--instance-only',
            '--project-id', gate.PROJECT, '--region', gate.REGION, '--service', 'worker-stg']]
        if case == 'blocked':
            assert result.returncode != 0
            assert calls == expected
            continue
        expected.append(['proxy', '--address', '127.0.0.1', '--port', '5432', instance])
        if readiness == 'timeout':
            expected.extend([['readiness', '127.0.0.1', '5432'], ['sleep', '1']] * 30)
            assert result.returncode != 0
            assert 'Cloud SQL proxy did not become ready' in result.stderr
        else:
            expected.append(['readiness', '127.0.0.1', '5432'])
            expected.append(['db', 'run', '--extra', 'dev', 'python',
                ('scripts/portal_automation_db_bootstrap.py' if system == 'shift'
                 else 'scripts/price_automation_db_bootstrap.py'),
                '--environment', 'stg', '--project-id', gate.PROJECT, '--region', gate.REGION,
                '--service', 'worker-stg', '--email',
                ('synthetic-shift' if system == 'shift' else 'synthetic-school'),
                '--db-host', '127.0.0.1', '--db-port', '5432'])
            assert result.returncode == 0, result.stderr
        assert calls == expected


def test_revision_image_digest_accepts_existing_single_container_shape(cloud_case):
    documents, _, _, _ = cloud_case
    revision = documents['revisions', 'worker-stg-r1']
    assert gate.revision_image_digest(revision, 'worker-stg') == revision['spec']['containers'][0]['image']


@pytest.mark.parametrize('case', ['repository', 'tag', 'mismatch', 'noimage', 'multiple-unknown'])
def test_revision_image_digest_rejects_ambiguous_or_nonimmutable_source(cloud_case, case):
    documents, _, _, _ = cloud_case
    revision = documents['revisions', 'order-web-stg-r1']
    ingress = revision['spec']['containers'][0]
    if case == 'repository':
        ingress['image'] = ingress['image'].replace('/frontend@', '/other@')
    elif case == 'tag':
        ingress['image'] = ingress['image'].split('@')[0] + ':latest'
    elif case == 'mismatch':
        revision['status']['imageDigest'] = ingress['image'].replace('a' * 64, 'c' * 64)
    elif case == 'noimage':
        del ingress['image']
    else:
        ingress['ports'] = [{'containerPort': 8080}]
        revision['spec']['containers'].append({'name': 'unknown-runtime',
                                                'image': ingress['image']})
    with pytest.raises(gate.StagingConfigBlocked):
        gate.revision_image_digest(revision, 'order-web-stg')


def test_live_source_check_uses_ingress_digest_when_web_status_digest_is_absent(cloud_case, monkeypatch):
    documents, _, _, _ = cloud_case
    revision = documents['revisions', 'order-web-stg-r1']
    revision['spec']['containers'][0]['ports'] = [{'containerPort': 8080}]
    revision['spec']['containers'].append({'name': 'agent-runtime',
        'image': gate.REGISTRY + '/sawahospitalsystem/backend/agent-runtime@sha256:' + 'b' * 64})
    del revision['status']['imageDigest']
    monkeypatch.setattr(live, 'private_command', lambda args: 'registry-token')
    monkeypatch.setattr(live, 'cloud', lambda *args: deepcopy(documents[args[1], args[3]]))
    proof = Mock()
    monkeypatch.setattr(live, 'image_source', proof)
    sources = live.deployed_sources('c' * 40)
    assert sources['order-web-stg']['imageDigest'] == revision['spec']['containers'][0]['image']
    proof.assert_any_call(revision['spec']['containers'][0]['image'], 'frontend', 'c' * 40, 'registry-token')


@pytest.mark.parametrize('case', ['worker', 'name', 'tag', 'ports', 'order', 'third'])
def test_ambiguous_or_unknown_sidecar_stops_before_database(cloud_case, case):
    documents, _, _, _ = cloud_case
    service = 'worker-stg' if case == 'worker' else 'order-web-stg'
    for descriptor in (documents['services', service]['spec']['template'],
                       documents['revisions', service + '-r1']):
        containers = descriptor['spec']['containers']
        containers[0]['ports'] = [{'containerPort': 8080}]
        agent = {'name': 'agent-runtime',
            'image': gate.REGISTRY + '/sawahospitalsystem/backend/agent-runtime@sha256:' + 'b' * 64}
        containers.append(agent)
        if case == 'name': agent['name'] = 'unknown'
        if case == 'tag': agent['image'] = agent['image'].split('@')[0] + ':latest'
        if case == 'ports': agent['ports'] = [{'containerPort': 8128}]
        if case == 'order': containers.reverse()
        if case == 'third': containers.append(deepcopy(agent))
    with pytest.raises(gate.StagingConfigBlocked, match='single-runtime-container-required'):
        load(service)


def mutate(case, documents, images):
    service = 'worker-stg' if case == 'worker-mismatch' else 'order-web-stg'
    template = documents['services',service]['spec']['template']
    revision = documents['revisions',service+'-r1']
    if case in ('old-active-target','old-active-proxy'):
        old = deepcopy(revision); old['metadata']['name'] = service+'-old'
        env_set(old, 'DB_HOST' if case == 'old-active-target' else 'API_PROXY_TARGET', 'wrong')
        documents['revisions',service+'-old'] = old
        documents['services',service]['status']['traffic'] = [{'percent':100,'revisionName':service+'-old'}]
    elif case == 'split':
        documents['services',service]['status']['traffic'] = [{'percent':50,'revisionName':service+'-r1'}, {'percent':50,'revisionName':service+'-old'}]
    elif case == 'unobserved':
        documents['services',service]['status']['observedGeneration'] = 0
    elif case == 'service-url':
        documents['services',service]['status']['url'] = 'https://other.invalid'
    elif case == 'missing-active':
        del documents['services',service]['status']['traffic'][0]['revisionName']
    elif case == 'template-drift':
        env_set(template, 'DB_HOST', 'wrong')
    elif case.startswith('baked-'):
        digest = revision['status']['imageDigest']
        key = 'DB_URI' if case == 'baked-uri' else 'API_PROXY_TARGET' if case == 'baked-proxy' else 'DB_HOST'
        for descriptor in (template, revision):
            env_set(descriptor, key, None)
        images[digest]['Env'] = [key + '=wrong-private-value']
    else:
        key,value = {
            'uri':('DB_URI','postgresql+psycopg2://secret:private@other/other'),
            'valid-uri-unsupported':('DB_URI','postgresql+psycopg2://orders_app:private@/orders?host=/cloudsql/'+gate.INSTANCE),
            'uri-whitespace':('DB_URI',' '), 'host':('DB_HOST','127.0.0.1'),
            'host-missing':('DB_HOST',None), 'database':('DB_NAME','other'), 'role':('DB_USER','other'),
            'driver':('DB_DRIVER','sqlite'), 'port':('DB_PORT','5433'), 'proxy':('API_PROXY_TARGET','https://other.invalid'),
            'worker-mismatch':('DB_HOST','/cloudsql/other'),
        }[case]
        for descriptor in (template,revision):
            env_set(descriptor, key, value)


CASES = ['uri','valid-uri-unsupported','uri-whitespace','host','host-missing','database','role','driver','port','proxy',
         'baked-uri','baked-host','baked-proxy','old-active-target','old-active-proxy','split','unobserved','service-url','missing-active','template-drift','worker-mismatch']


@pytest.mark.parametrize('caller', ['migration','live'])
@pytest.mark.parametrize('case', CASES)
def test_shared_gate_rejects_before_either_caller_opens_database(cloud_case, monkeypatch, caller, case, tmp_path, capsys):
    from test_stg_menu_master_live import CONTEXT, SHA
    documents, images, calls, _ = cloud_case
    mutate(case, documents, images)
    for k,v in CONTEXT.items():
        monkeypatch.setenv(k,v)
    if caller == 'migration':
        # Exercise the Actions-only migration contract without invoking transport.
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
        monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
        monkeypatch.setenv('GITHUB_WORKFLOW_REF', 'mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main')
        monkeypatch.setenv('GITHUB_REF_NAME', 'main')
        monkeypatch.setenv('GITHUB_RUN_ID', '123')
    else:
        monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
        monkeypatch.delenv('CI', raising=False)
    module = migration if caller == 'migration' else live
    proxy, engine = Mock(), Mock()
    monkeypatch.setattr(module,'cloud_sql_proxy',proxy)
    monkeypatch.setattr(module,'create_engine',engine)
    if caller == 'live':
        monkeypatch.setattr(live,'private_command',lambda args: '' if 'diff' in args else SHA)
        monkeypatch.setattr(live,'check_token',Mock())
        monkeypatch.setattr(live,'deployed_sources',lambda sha:{s:{'revision':documents['services',s]['status']['traffic'][0].get('revisionName','')} for s in ('order-web-stg','worker-stg')})
        monkeypatch.setattr(live,'OUTPUT',tmp_path)
    assert module.main() == 1
    if caller == 'live':
        import json
        assert json.loads((tmp_path/'result.json').read_text())['code'].startswith('staging-db-')
    else:
        assert capsys.readouterr().err.startswith('staging-db-')
    proxy.assert_not_called(); engine.assert_not_called()
    assert calls


def test_revision_env_overrides_baked_values_including_explicit_empty_uri(cloud_case):
    documents,images,_,_ = cloud_case
    revision = documents['revisions','order-web-stg-r1']
    images[revision['status']['imageDigest']]['Env'] = ['DB_URI=private-unsupported', 'DB_HOST=wrong', 'API_PROXY_TARGET=wrong']
    for descriptor in (revision,documents['services','order-web-stg']['spec']['template']):
        env_set(descriptor,'DB_URI','')
    assert load().db_name == 'orders'


@pytest.mark.parametrize('change', ['duplicate', 'secret-uri', 'ambiguous', 'missing-password', 'wrong-instance'])
def test_unknown_sources_block_without_inference(cloud_case, change):
    documents,images,_,_ = cloud_case
    for descriptor in (documents['revisions','order-web-stg-r1'], documents['services','order-web-stg']['spec']['template']):
        entries = descriptor['spec']['containers'][0]['env']
        if change == 'duplicate': entries.append({'name':'DB_HOST','value':'wrong'})
        elif change == 'secret-uri': entries.append({'name':'DB_URI','valueFrom':{'secretKeyRef':{'name':'private','key':'1'}}})
        elif change == 'ambiguous': entries[0]['valueFrom'] = {'secretKeyRef':{'name':'private','key':'1'}}
        elif change == 'missing-password': env_set(descriptor,'DB_PASSWORD',None)
        else: descriptor['metadata']['annotations']['run.googleapis.com/cloudsql-instances'] += ',other'
    with pytest.raises(gate.StagingConfigBlocked): load()


def test_source_checked_revision_cannot_silently_change(cloud_case):
    with pytest.raises(gate.StagingConfigBlocked, match='API-source-revision-changed'):
        load(expected_revision='order-web-stg-other')


def test_different_active_revision_is_allowed_only_after_its_own_config_check(cloud_case):
    documents,_,calls,_ = cloud_case
    old = deepcopy(documents['revisions','order-web-stg-r1']); old['metadata']['name']='order-web-stg-old'
    documents['revisions','order-web-stg-old']=old
    documents['services','order-web-stg']['status']['traffic']=[{'percent':100,'revisionName':'order-web-stg-old'}]
    assert load(expected_revision='order-web-stg-old').db_name == 'orders'
    assert [c[3] for c in calls] == ['order-web-stg','order-web-stg-r1','order-web-stg-old']


@pytest.mark.parametrize("case", ["isolated", "partial", "wrong-proxy", "wrong-worker"])
def test_private_web_routes_database_checks_to_verified_worker(cloud_case, case):
    documents, images, calls, secret = cloud_case
    for web in (documents["services", "order-web-stg"]["spec"]["template"],
                documents["revisions", "order-web-stg-r1"]):
        web["metadata"]["annotations"].clear()
        web["spec"]["containers"][0]["env"] = []
        if case == "partial":
            env_set(web, "DB_USER", "orders_app")
        if case == "wrong-proxy":
            env_set(web, "API_PROXY_TARGET", "https://invalid.example")
    if case == "wrong-worker":
        env_set(documents["revisions", "worker-stg-r1"], "DB_NAME", "other")
    if case == "isolated":
        assert load().db_name == "orders"
        assert calls[-1][3] == "worker-stg-r1"
    else:
        with pytest.raises(gate.StagingConfigBlocked):
            load()
