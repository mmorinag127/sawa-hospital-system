"""Offline workflow routing checks; never invoke cloud or deployment commands."""
import os
from pathlib import Path
import subprocess

import pytest
import yaml
from scripts.tls_workflow_test_contract import before_ca_upgrade

ROOT = Path(__file__).resolve().parents[3]
BASE = '1088dc633e7203e0bce2203d45c165da50d38ba5'
PATH = '.github/workflows/deploy-stg.yml'


def baseline(path):
    return yaml.safe_load(subprocess.check_output(
        ['git', 'show', f'{BASE}:{path}'], cwd=ROOT, text=True))


def central_step(step):
    import json
    step = json.loads(json.dumps(step).replace("GITHUB_SHA", "ORDER_SOURCE_SHA")
                      .replace("GCP_DEPLOY_SERVICE_ACCOUNT_STG", "GCP_DEPLOY_SERVICE_ACCOUNT")
                      .replace("GCP_WORKLOAD_IDENTITY_PROVIDER_STG", "GCP_WORKLOAD_IDENTITY_PROVIDER")
                      .replace("= mmorinag127/sawa-hospital-system", "= mmorinag127/sawa-platform")
                      .replace("= refs/heads/develop", "= refs/heads/main"))
    if step.get("id") == "build":
        step["run"] = "".join(line for line in step["run"].splitlines(True)
                              if not line.strip().startswith(("--build-arg SHIFT_WEB_PROXY_TARGET=", "--build-arg SCHOOL_LUNCH_WEB_PROXY_TARGET=")))
    if step.get("uses") == "actions/checkout@v6":
        step.setdefault("with", {}).update(repository="mmorinag127/sawa-hospital-system",
                                           ref="${{ inputs.expected_source_sha }}")
    return step


def workflow():
    return yaml.safe_load((ROOT / PATH).read_text())


def test_normal_jobs_dependencies_and_checks_unchanged():
    from scripts.tls_workflow_test_contract import before_ca_upgrade
    approved_base = "c504c11cb49fcc6372f7fd11798e9cbfbd43ac56"
    subprocess.run(["git", "merge-base", "--is-ancestor", approved_base, "HEAD"], cwd=ROOT, check=True)
    baseline = yaml.safe_load(subprocess.check_output(
        ["git", "show", f"{approved_base}:.github/workflows/deploy-stg.yml"], cwd=ROOT))
    copy_job_workflow = before_ca_upgrade(yaml.safe_load(subprocess.check_output(
        ["git", "show", "85904cb1c494a1d8a91b799232ff55c63538c24a:.github/workflows/deploy-stg.yml"], cwd=ROOT)))
    copy_worker_step = next(step for step in copy_job_workflow["jobs"]["deploy-backend"]["steps"]
                            if step.get("name") == "Deploy worker-stg")
    assert copy_worker_step["run"].count("AUTH_PROVIDER=local,") == 1
    phase4_worker_step = {
        **copy_worker_step,
        "run": copy_worker_step["run"].replace("--task-timeout=7200s", "--task-timeout=14400s", 1).replace(
            "AUTH_PROVIDER=local,",
            "AUTH_PROVIDER=portal,PORTAL_AUTH_ME_URL=${PORTAL_AUTH_URL}/portal/auth/me,",
            1,
        ),
    }
    current = before_ca_upgrade(workflow())
    assert set(current[True]) == {'workflow_call'}
    for name in ('build-backend', 'build-frontend', 'deploy-backend', 'deploy-frontend'):
        assert current['jobs'][name]['permissions'] == baseline['jobs'][name]['permissions']
        for step in baseline['jobs'][name]['steps']:
            if step.get('id') in ('auth-backend', 'auth-frontend') or step.get('name', '').startswith('Deploy '):
                expected = phase4_worker_step if step.get('name') == 'Deploy worker-stg' else step
                expected = central_step(expected)
                if step.get('name') == 'Deploy and verify same-source OCR producer before worker':
                    steps = current['jobs'][name]['steps']
                    guard = next(s for s in steps if 'stg_independent_build.py check' in s.get('run', ''))
                    assert guard['if'] == "needs.build-backend.outputs.reused != ''"
                    assert guard['env']['REUSE_PROOF'] == '${{ needs.build-backend.outputs.reuse_proof }}'
                    assert not any('stg_ocr_producer_deploy.py' in s.get('run', '') for s in steps)
                    worker = next(s for s in steps if s.get('name') == 'Deploy worker-stg')
                    assert steps.index(guard) < steps.index(worker)
                    continue
                if step.get('name') == 'Deploy worker-stg':
                    expected = {**expected, 'env': {**expected['env'],
                        'STG_RETAIN_WORKER': "${{ needs.build-backend.outputs.reused == 'backend' }}",
                        'PREVIOUS_BACKEND_SOURCE': '${{ needs.source-gate.outputs.previous_backend_source }}',
                        'VERIFIED_BASE': '${{ needs.build-backend.outputs.verified_base }}',
                        'REUSE_PROOF': '${{ needs.build-backend.outputs.reuse_proof }}'}}
                if step.get("name") == "Deploy web-stg":
                    expected = {**expected, "name": "Deploy order-web-stg"}
                    actual = next(item for item in current["jobs"][name]["steps"] if item.get("id") == "deploy-web")
                    assert {**actual, "run": expected["run"]} == expected
                    before, after = expected["run"].split('IMAGE="$(uv run', 1)
                    assert actual["run"].startswith(before)
                    assert actual["run"].endswith('IMAGE="$(uv run' + after)
                    extra = actual["run"][len(before):].removesuffix('IMAGE="$(uv run' + after)
                    assert extra.splitlines() == [
                        'test -n "$IMAGE"', 'test -n "$SAWA_AGENT_RUNTIME_IMAGE"',
                        'SAWA_AGENT_RUNTIME_IMAGE="$(uv run --project backend --extra dev --frozen python scripts/registry_image_digest.py --image "$SAWA_AGENT_RUNTIME_IMAGE")"',
                        'uv run --project backend --extra dev --frozen python scripts/stg_image_protection.py --image "$SAWA_AGENT_RUNTIME_IMAGE" --component agent-runtime',
                    ]
                else:
                    assert expected in current['jobs'][name]['steps']
    assert current['jobs']['recover-web']['needs'] == 'source-gate'
    assert {'expected_source_sha', 'local_test_receipt'} <= set(current[True]['workflow_call']['inputs'])


def test_recovery_is_in_authorized_workflow_with_original_steps():
    current = before_ca_upgrade(workflow())
    recovery = current['jobs']['recover-web']
    old = baseline('.github/workflows/recover-stg-web-image.yml')
    expected_steps = yaml.safe_load(subprocess.check_output(
        ['git', 'show', '6b3ee83058c72bd7c2857fd3034191f575495a05:.github/workflows/deploy-stg.yml'],
        cwd=ROOT))['jobs']['recover-web']['steps']
    for actual, expected in zip(recovery['steps'], expected_steps, strict=True):
        expected = central_step(expected)
        if expected.get('name') == 'Require explicit staging source and recovery approval':
            assert expected['env'].items() <= actual['env'].items()
            for line in expected['run'].splitlines():
                assert line in actual['run'].splitlines()
            assert 'local_hospital_test_runner.py --validate' in actual['run']
        else:
            expected = dict(expected)
            if expected.get('name') == 'Recover image only and verify runtime database and cleanup protection':
                expected['env'] = {**expected['env'], 'RETAINED_REVISION': '${{ inputs.retained_revision }}'}
            assert actual == expected
    assert recovery['needs'] == 'source-gate'
    assert recovery['permissions'] == old['permissions']
    assert recovery['if'] == ("github.ref == 'refs/heads/main' && "
                             "github.event_name == 'workflow_dispatch' && "
                             "inputs.mode == 'recover-web-image'")
    assert not (ROOT / '.github/workflows/recover-stg-web-image.yml').exists()
    assert 'uses' not in recovery
    inputs = current[True]['workflow_call']['inputs']
    assert inputs['mode']['default'] == 'normal'
    assert inputs['mode']['type'] == 'string'
    validation = current['jobs']['source-gate']['steps'][0]['run']
    for mode in [
        'normal', 'recover-web-image', 'rehearse-retained-worker', 'restore-ocr-selection',
    ]:
        assert 'workflow_dispatch:' + mode + ')' in validation


def environment():
    return {
        'PATH': os.defpath,
        'GITHUB_WORKFLOW_REF': 'mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main',
        'GITHUB_ACTOR': 'mmorinag127', 'GITHUB_TRIGGERING_ACTOR': 'mmorinag127',
        'GITHUB_REPOSITORY_OWNER': 'mmorinag127', 'ORDER_SOURCE_SHA': 'a' * 40,
        'GITHUB_REPOSITORY': 'mmorinag127/sawa-platform',
        'GITHUB_REF': 'refs/heads/main',
        'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'DEPLOY_MODE': 'recover-web-image',
        'RECOVERY_CONFIRMATION': 'RECOVER_WEB_STG_IMAGE_AND_KEEP_STG_IMAGES',
        'EXPECTED_REVISION': 'order-web-stg-00365-n99',
        'RETAINED_REVISION': '',
        'EXPECTED_IMAGE': 'asia-northeast2-docker.pkg.dev/sawahospitalsystem/backend/frontend@sha256:' + 'a' * 64,
        'OCR_MANIFEST': '', 'MENU_MANIFEST': '', 'VERIFY_MENU': 'false',
        'OUTPUT_ORDER': '', 'OUTPUT_DATE': '',
    }


def validate(env):
    step = workflow()['jobs']['source-gate']['steps'][0]
    assert step['name'] == 'Validate deployment mode and recovery inputs'
    return subprocess.run(['bash', '-c', step['run']], env=env, capture_output=True).returncode


@pytest.mark.parametrize('key,value', [
    ('GITHUB_WORKFLOW_REF', 'other'), ('ORDER_SOURCE_SHA', 'develop'),
    ('GITHUB_TRIGGERING_ACTOR', 'foreign'), ('GITHUB_ACTOR', 'foreign'),
    ('GITHUB_REPOSITORY', 'other/repo'), ('GITHUB_REF', 'refs/heads/develop'),
    ('GITHUB_EVENT_NAME', 'push'), ('DEPLOY_MODE', 'unknown'),
    ('RECOVERY_CONFIRMATION', ''), ('EXPECTED_REVISION', ''),
    ('EXPECTED_REVISION', 'web-prod-00365-n99'), ('EXPECTED_IMAGE', ''),
    ('EXPECTED_IMAGE', 'frontend:latest'),
])
def test_invalid_recovery_stops_before_checkout_or_auth(key, value):
    env = environment()
    env[key] = value
    assert validate(env) != 0


def test_valid_recovery_disables_all_normal_deploy_surfaces(tmp_path):
    env = environment()
    assert validate(env) == 0
    output = tmp_path / 'output'
    env['GITHUB_OUTPUT'] = str(output)
    step = next(s for s in workflow()['jobs']['source-gate']['steps'] if s.get('id') == 'changes')
    subprocess.run(['bash', '-c', step['run']], env=env, check=True)
    assert output.read_text() == 'backend_changed=false\nfrontend_changed=false\n'


@pytest.mark.parametrize('event,mode', [('push', ''), ('workflow_dispatch', ''), ('workflow_dispatch', 'normal')])
def test_normal_default_preserved(event, mode):
    env = environment()
    env.update(GITHUB_EVENT_NAME=event, DEPLOY_MODE=mode,
               RECOVERY_CONFIRMATION='', EXPECTED_REVISION='', EXPECTED_IMAGE='')
    if event == 'push':
        assert validate(env) != 0
        return
    assert validate(env) == 0
    env['EXPECTED_REVISION'] = 'order-web-stg-00365-n99'
    assert validate(env) != 0


def test_diagnostic_and_ui_dispatch_inputs_are_removed():
    current = workflow()
    inputs = current[True]['workflow_call']['inputs']
    assert not any(name.startswith(('diagnose_', 'verify_', 'ocr_', 'menu_')) for name in inputs)
    assert not any(name.startswith('diagnose-') for name in current['jobs'])


def test_only_platform_can_start_the_pinned_hospital_checkout():
    document = workflow()
    assert set(document[True]) == {"workflow_call"}
    assert document["env"]["ORDER_SOURCE_SHA"] == "${{ inputs.expected_source_sha }}"
    jobs = document["jobs"]
    for name, job in jobs.items():
        assert job["environment"] == "staging"
        if name != "source-gate":
            assert "source-gate" in job["needs"]
        checkout, = [step["with"] for step in job["steps"] if step.get("uses") == "actions/checkout@v6"]
        assert checkout["repository"] == "mmorinag127/sawa-hospital-system"
        assert checkout["ref"] == "${{ inputs.expected_source_sha }}"
        if "always()" in job.get("if", ""):
            assert "!failure()" in job["if"] and "!cancelled()" in job["if"]
    assert "menu-master-migration" in jobs["deploy-backend"]["needs"]
    assert "deploy-backend" in jobs["deploy-frontend"]["needs"]
    assert "needs.deploy-backend.result == 'success'" in jobs["deploy-frontend"]["if"]
