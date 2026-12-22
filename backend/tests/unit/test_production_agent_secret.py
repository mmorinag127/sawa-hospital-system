import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
from configure_private_agent import configure


@pytest.mark.parametrize('existing', [False, True])
def test_approved_production_secret_without_worker_mutation(existing):
    instance = 'sawahospitalsystem:asia-northeast2:'
    names = ('DB_HOST', 'DB_NAME', 'DB_USER', 'DB_PASSWORD', 'GOOGLE_OAUTH_CLIENT_ID', 'OCR_PIPELINE_BUCKET')
    entries = [{'name': n, 'value': '/cloudsql/' + instance + 'orders-prod' if n == 'DB_HOST' else 'test'} for n in names]
    if existing: entries.append({'name': 'GEMINI_API_KEY', 'valueFrom': {'secretKeyRef': {'name': 'existing', 'key': '1'}}})
    worker = {'metadata': {'name': 'worker-prod'}, 'spec': {'template': {'spec': {'containers': [{'env': entries}]}}}}
    before = copy.deepcopy(worker)
    web = {'metadata': {'name': 'web-prod', 'namespace': 'test'}, 'spec': {'template': {'metadata': {'annotations': {'run.googleapis.com/cloudsql-instances': instance + 'orders-prod'}}, 'spec': {'containers': [{'ports': [{'containerPort': 8080}]}]}}}}
    token = {"name": "SAWA_TRIAL_WEB_TOKEN", "valueFrom": {"secretKeyRef": {"name": "shared", "key": "1"}}}
    web["spec"]["template"]["spec"]["serviceAccountName"] = "private"
    web["spec"]["template"]["spec"]["containers"][0]["env"] = [token]
    agent = copy.deepcopy(web)
    agent["metadata"]["name"] = "agent-prod"
    agent["status"] = {"url": "https://agent-prod-avlnzjjrca-dt.a.run.app"}
    policy = {"bindings": [{"role": "roles/run.invoker", "members": ["serviceAccount:private"]}]}
    config = {n: 'test' for n in ('operator_account', 'gemini_model', 'input_usd_per_million', 'output_usd_per_million', 'max_output_tokens')}
    image = 'registry/image@sha256:' + 'a' * 64
    agent["spec"]["template"]["spec"]["containers"][0]["env"] = []
    with pytest.raises(RuntimeError, match="matching pinned"):
        configure(web, worker, config, image, image, private_agent=agent, invoker_policy=policy, environment="prod")
    agent["spec"]["template"]["spec"]["containers"][0]["env"] = [token]
    frontend, result = configure(web, worker, config, image, image, private_agent=agent, invoker_policy=policy, environment="prod")
    assert len(frontend["spec"]["template"]["spec"]["containers"]) == 1
    assert len(result["spec"]["template"]["spec"]["containers"]) == 1
    env = result['spec']['template']['spec']['containers'][-1]['env']
    key = next(x for x in env if x['name'] == 'GEMINI_API_KEY')
    assert key['valueFrom']['secretKeyRef'] == {'name': 'existing' if existing else 'gemini-api-key', 'key': '1' if existing else 'latest'}
    assert worker == before
    # Retained revisions can supply migration input, never another embedded output.
    retained = copy.deepcopy(web)
    retained['spec']['template']['spec']['containers'].append({
        'name': 'agent-runtime',
        'image': 'asia-northeast2-docker.pkg.dev/sawahospitalsystem/backend/agent-runtime@sha256:' + 'a' * 64})
    annotations = retained['spec']['template']['metadata']['annotations']
    annotations['run.googleapis.com/cloudsql-instances'] += ',' + instance + 'school-lunch-prod'
    annotations['run.googleapis.com/container-dependencies'] = '{"web":["agent-runtime"]}'
    old = copy.deepcopy(retained)
    split, private = configure(retained, worker, config, image, image, private_agent=agent, invoker_policy=policy, environment='prod')
    assert retained == old
    assert len(split['spec']['template']['spec']['containers']) == 1
    assert split['spec']['template']['metadata']['annotations'] == {'run.googleapis.com/cloudsql-instances': instance + 'orders-prod'}
    assert private['metadata']['name'] == 'agent-prod'
