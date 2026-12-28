#!/usr/bin/env python3
"""GitHub Actions-only service spec, preserving current env/auth/IAM."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from hospital_release_context import require_context as release_context


def web_service(environment):
    return {"stg": "order-web-stg", "prod": "web-prod"}[environment]


def require_context(env):
    environment = release_context(env)
    expected={'WEB_SERVICE':web_service(environment),'WORKER_SERVICE':'worker-'+environment}
    if any(env.get(k)!=v for k,v in expected.items()):
        raise RuntimeError('agent service/environment mismatch')
    return environment


def service(name):
    result=subprocess.run(['gcloud','run','services','describe',name,'--project=sawahospitalsystem',
        '--region=asia-northeast2','--format=json'],capture_output=True,text=True,check=True)
    return json.loads(result.stdout)


def envmap(container): return {item['name']:item for item in container.get('env',[])}
def value(name,text): return {'name':name,'value':text}


def configure(web,worker,config,frontend_image,agent_image,*,private_agent,invoker_policy,portal=None,portal_origin=None,portal_auth_target=None,environment='stg'):
    if environment not in {'stg', 'prod'}:
        raise RuntimeError('unsupported deployment environment')
    if web.get('metadata',{}).get('name') != web_service(environment) or worker.get('metadata',{}).get('name') != 'worker-'+environment:
        raise RuntimeError('service/environment mismatch')
    if '@sha256:' not in frontend_image or '@sha256:' not in agent_image:
        raise RuntimeError('immutable image digests are required')
    from copy import deepcopy
    web = deepcopy(web)
    spec=web['spec']['template']['spec']; containers=spec['containers']
    ingress=[c for c in containers if c.get('ports')]
    if len(ingress)!=1 or containers[0] is not ingress[0]:
        raise RuntimeError('canonical ingress container is unresolved')
    front=ingress[0]; front.setdefault('name','web')
    front['image']=frontend_image
    front_env=envmap(front); backend_env=envmap(worker['spec']['template']['spec']['containers'][0])
    if environment == 'prod' and 'GEMINI_API_KEY' not in backend_env:
        backend_env['GEMINI_API_KEY'] = {
            'name': 'GEMINI_API_KEY',
            'valueFrom': {'secretKeyRef': {'name': 'gemini-api-key', 'key': 'latest'}},
        }
    if portal_origin is not None:
        if portal_origin != f'https://web-{environment}-avlnzjjrca-dt.a.run.app':
            raise RuntimeError('portal origin is unresolved')
        front_env['PORTAL_PUBLIC_ORIGIN']=value('PORTAL_PUBLIC_ORIGIN',portal_origin)
    front_env["API_PROXY_TARGET"] = value("API_PROXY_TARGET", f"https://worker-{environment}-avlnzjjrca-dt.a.run.app")
    if portal_auth_target:
        front_env['PORTAL_AUTH_PROXY_TARGET']=value('PORTAL_AUTH_PROXY_TARGET',portal_auth_target)
    if environment == "stg":
        if len(containers) != 1 or "SAWA_TRIAL_WEB_TOKEN" in front_env:
            raise RuntimeError("hospital Web must remain isolated from the agent secret")
        if web["spec"]["template"]["metadata"].get("annotations", {}).get("run.googleapis.com/cloudsql-instances"):
            raise RuntimeError("unexpected database attachment on hospital Web")
        if (not portal or portal["metadata"]["name"] != "web-stg"
                or portal["metadata"]["namespace"] != web["metadata"]["namespace"]):
            raise RuntimeError("invalid staging portal")
        portal_spec = portal["spec"]["template"]["spec"]
        gateway, = portal_spec["containers"]
        existing, = private_agent["spec"]["template"]["spec"]["containers"]
        caller = envmap(gateway)
        token = caller.get("SAWA_TRIAL_WEB_TOKEN", {})
        ref = token.get("valueFrom", {}).get("secretKeyRef", {})
        if (not ref.get("name") or not re.fullmatch("[1-9][0-9]*", ref.get("key", ""))
                or token != envmap(existing).get("SAWA_TRIAL_WEB_TOKEN")
                or caller.get("SAWA_ASSISTANT_TRIAL_URL", {}).get("value") != private_agent["status"]["url"]
                or portal_spec["serviceAccountName"] != spec["serviceAccountName"]):
            raise RuntimeError("staging portal and agent identity or pinned secret mismatch")
        front["env"] = list(front_env.values())
        web["spec"]["template"]["metadata"].pop("name", None)
        web.pop("status", None)
        for key in ("run.googleapis.com/operation-id", "run.googleapis.com/urls"):
            web["metadata"].get("annotations", {}).pop(key, None)
        # Preserve the independent agent's database, ledger and model configuration.
        runtime = deepcopy(existing)
        runtime["image"] = agent_image
        return independent_services(web, private_agent, invoker_policy, runtime)
    required=('DB_HOST','DB_NAME','DB_USER','DB_PASSWORD','GEMINI_API_KEY','GOOGLE_OAUTH_CLIENT_ID','OCR_PIPELINE_BUCKET')
    if any(name not in backend_env for name in required):
        raise RuntimeError('existing database/model settings are incomplete')
    if backend_env['DB_HOST'].get('value') != f'/cloudsql/sawahospitalsystem:asia-northeast2:orders-{environment}':
        raise RuntimeError('agent hospital database environment mismatch')
    if len(containers) != 1:
        # Only consume an immutable previous revision. No output embeds the agent.
        if (len(containers) != 2 or containers[1].get("name") != "agent-runtime"
                or containers[1].get("ports") or not re.fullmatch(
                    r"asia-northeast2-docker\.pkg\.dev/sawahospitalsystem/backend/agent-runtime@sha256:[a-f0-9]{64}",
                    containers[1].get("image", ""))):
            raise RuntimeError("unverified previous Web revision")
        spec["containers"] = [front]
        annotations = web["spec"]["template"]["metadata"]["annotations"]
        deps = json.loads(annotations.get("run.googleapis.com/container-dependencies", "{}"))
        if deps and deps != {front["name"]: ["agent-runtime"]}:
            raise RuntimeError("unrecognized container dependency")
        annotations.pop("run.googleapis.com/container-dependencies", None)
        annotations.pop("sawa.dev/agent-runtime", None)
        instance = f"sawahospitalsystem:asia-northeast2:orders-{environment}"
        if annotations.get("run.googleapis.com/cloudsql-instances") == instance + f",sawahospitalsystem:asia-northeast2:school-lunch-{environment}":
            annotations["run.googleapis.com/cloudsql-instances"] = instance
        # The private service is provisioned with the shared, versioned secret.
        prior, = private_agent["spec"]["template"]["spec"]["containers"]
        front_env["SAWA_TRIAL_WEB_TOKEN"] = envmap(prior)["SAWA_TRIAL_WEB_TOKEN"]
    token = front_env.get("SAWA_TRIAL_WEB_TOKEN", {}).get("valueFrom", {}).get("secretKeyRef")
    existing = private_agent["spec"]["template"]["spec"]["containers"]
    if (len(existing) != 1 or not token or not token.get("name")
            or not re.fullmatch("[1-9][0-9]*", token.get("key", ""))
            or envmap(existing[0]).get("SAWA_TRIAL_WEB_TOKEN") != front_env["SAWA_TRIAL_WEB_TOKEN"]):
        raise RuntimeError("matching pinned Web and agent secret references required")
    front_env["SAWA_ASSISTANT_TRIAL_ENABLED"] = value("SAWA_ASSISTANT_TRIAL_ENABLED", "true")
    front_env["SAWA_TRIAL_OPERATOR_ACCOUNT"] = value("SAWA_TRIAL_OPERATOR_ACCOUNT", config["operator_account"])
    front['env']=list(front_env.values())
    env=[backend_env[k] for k in required]
    env.append(front_env["SAWA_TRIAL_WEB_TOKEN"])
    env.extend(backend_env[k] for k in ('OCR_PIPELINE_URL','OCR_PIPELINE_TARGET_AUDIENCE') if k in backend_env)
    env.extend(value(k,v) for k,v in {
        'SAWA_TRIAL_OPERATOR_ACCOUNT':config['operator_account'],
        'PORTAL_AUTH_ME_URL':f'https://portal-auth-{environment}-avlnzjjrca-dt.a.run.app/portal/auth/me',
        'SAWA_AGENT_ENVIRONMENT':environment,
        'GEMINI_AGENT_MODEL':config['gemini_model'],
        'GEMINI_AGENT_INPUT_USD_PER_MILLION':config['input_usd_per_million'],
        'GEMINI_AGENT_OUTPUT_USD_PER_MILLION':config['output_usd_per_million'],
        'GEMINI_AGENT_MAX_OUTPUT_TOKENS':config['max_output_tokens']}.items())
    env.extend(value(k,v) for k,v in {
            'SAWA_ASSISTANT_MODE':'direct',
            'SAWA_ASSISTANT_LEDGER':'cloud-sql-direct',
            'SAWA_ASSISTANT_HOSPITAL_URL':f'https://worker-{environment}-avlnzjjrca-dt.a.run.app',
            'SAWA_ASSISTANT_SHIFT_URL':f'https://shift-api-{environment}-avlnzjjrca-dt.a.run.app',
            'SAWA_ASSISTANT_SCHOOL_LUNCH_URL':f'https://price-api-{environment}-avlnzjjrca-dt.a.run.app',
        }.items())
    # No additional identity, IAM grant, public endpoint, or business DB migration.
    agent={'name':'agent-runtime','image':agent_image,'env':env,
        'resources':{'limits':{'cpu':'4','memory':'8Gi'}},
        'startupProbe':{'tcpSocket':{'port':8128},'periodSeconds':1,'failureThreshold':240}}
    annotations=web['spec']['template'].setdefault('metadata',{}).setdefault('annotations',{})
    if annotations.get('run.googleapis.com/cloudsql-instances') != f'sawahospitalsystem:asia-northeast2:orders-{environment}':
        raise RuntimeError('existing Cloud SQL attachment is unresolved')
    web['spec']['template']['metadata'].pop('name',None)
    # Preserve existing service identity, mounts, secret refs, ingress, and traffic.
    clean={'apiVersion':'serving.knative.dev/v1','kind':'Service',
        'metadata':{'name':web_service(environment),'namespace':web['metadata']['namespace'],
                    'annotations':web['metadata'].get('annotations',{}),
                    'labels':web['metadata'].get('labels',{})},'spec':web['spec']}
    for key in ('run.googleapis.com/operation-id','run.googleapis.com/urls'):
        clean['metadata']['annotations'].pop(key,None)
    return independent_services(clean, private_agent, invoker_policy, agent)


def independent_services(configured, private_agent, invoker_policy, runtime):
    """Validate both existing services and preserve their separate identities."""
    from copy import deepcopy

    web, agent = deepcopy(configured), deepcopy(private_agent)
    environment = web["metadata"]["name"].rsplit("-", 1)[-1]
    if environment not in ("stg", "prod") or web["metadata"]["name"] != web_service(environment):
        raise ValueError("invalid web environment")
    name = "agent-" + environment
    target = f"https://{name}-avlnzjjrca-dt.a.run.app"
    metadata = agent["metadata"]
    if (metadata["name"] != name or metadata["namespace"] != web["metadata"]["namespace"]
            or agent["status"]["url"] != target
            or metadata.get("annotations", {}).get("run.googleapis.com/invoker-iam-disabled", "false") != "false"):
        raise ValueError("unverified agent destination")
    web_template = web["spec"]["template"]
    agent_template = agent["spec"]["template"]
    front, = web_template["spec"]["containers"]
    runtime = deepcopy(runtime)
    if (runtime["name"] != "agent-runtime" or len(agent_template["spec"]["containers"]) != 1
            or not web_template["spec"].get("serviceAccountName")
            or web_template["spec"]["serviceAccountName"] != agent_template["spec"]["serviceAccountName"]):
        raise ValueError("unexpected service topology")
    invoker = "serviceAccount:" + web_template["spec"]["serviceAccountName"]
    bindings = invoker_policy["bindings"]
    if (any(member in {"allUsers", "allAuthenticatedUsers"}
            for binding in bindings for member in binding["members"])
            or not any(binding["role"] == "roles/run.invoker" and "condition" not in binding
                       and invoker in binding["members"] for binding in bindings)):
        raise ValueError("private invocation is not verified")
    settings = envmap(front)
    if settings["API_PROXY_TARGET"]["value"] != f"https://worker-{environment}-avlnzjjrca-dt.a.run.app":
        raise ValueError("unexpected worker destination")
    if environment == "prod":
        settings["SAWA_ASSISTANT_TRIAL_URL"] = value("SAWA_ASSISTANT_TRIAL_URL", target)
        settings["SAWA_ASSISTANT_IAM"] = value("SAWA_ASSISTANT_IAM", "1")
    front["env"] = list(settings.values())
    web_template["spec"]["containers"] = [front]
    runtime["ports"] = [{"containerPort": 8128}]
    agent_template["spec"]["containers"] = [runtime]
    agent_template["metadata"].pop("name", None)
    annotations = agent_template["metadata"].setdefault("annotations", {})
    if environment == "stg":
        orders = "sawahospitalsystem:asia-northeast2:orders-stg"
        if (annotations.get("run.googleapis.com/cloudsql-instances") not in
                {orders, orders + ",sawahospitalsystem:asia-northeast2:school-lunch-stg"}
                or envmap(runtime).get("DB_HOST", {}).get("value") != "/cloudsql/" + orders
                or envmap(runtime).get("SAWA_ASSISTANT_MODE", {}).get("value") != "direct"
                or envmap(runtime).get("SAWA_ASSISTANT_HOSPITAL_URL", {}).get("value") != settings["API_PROXY_TARGET"]["value"]):
            raise ValueError("unexpected staging agent database or destination")
    elif annotations.get("run.googleapis.com/cloudsql-instances") != web_template["metadata"]["annotations"].get("run.googleapis.com/cloudsql-instances"):
        raise ValueError("agent database attachment differs")
    for key in ("run.googleapis.com/operation-id", "run.googleapis.com/urls"):
        metadata.get("annotations", {}).pop(key, None)
    agent.pop("status")
    return web, agent


def policy(environment):
    return json.loads(subprocess.check_output([
        "gcloud", "run", "services", "get-iam-policy", "agent-" + environment,
        "--project=sawahospitalsystem", "--region=asia-northeast2", "--format=json"], text=True))


def replace(document):
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", dir=os.environ["RUNNER_TEMP"], suffix=".json") as output:
        json.dump(document, output)
        output.flush()
        subprocess.run(["gcloud", "run", "services", "replace", output.name,
                        "--project=sawahospitalsystem", "--region=asia-northeast2", "--quiet"], check=True)


def serving_revision(service_doc):
    traffic = service_doc["status"]["traffic"]
    active = [t["revisionName"] for t in traffic if t.get("percent") == 100]
    if len(active) != 1 or any(t.get("tag") for t in traffic):
        raise RuntimeError("ambiguous staging traffic")
    return active[0]


def restore_staging(name, previous, image):
    live = service(name)
    template = live["spec"]["template"]
    source = template["metadata"].get("annotations", {}).get("sawa.dev/source")
    if serving_revision(live) != previous or live["status"]["latestCreatedRevisionName"] != previous:
        if source != os.environ["ORDER_SOURCE_SHA"] or template["spec"]["containers"][0]["image"] != image:
            raise RuntimeError("unrelated staging release detected")
        subprocess.run(["gcloud", "run", "services", "update-traffic", name,
                        "--to-revisions=" + previous + "=100", "--project=sawahospitalsystem",
                        "--region=asia-northeast2", "--quiet"], check=True)
        if serving_revision(service(name)) != previous:
            raise RuntimeError("staging rollback not confirmed")


def main():
    environment = require_context(os.environ)
    config=(json.loads(Path('agent_runtime/staging.json').read_text()) if environment == 'stg'
            else json.loads(os.environ['PROD_AGENT_RUNTIME_CONFIG']))
    required = ('operator_account', 'gemini_model', 'input_usd_per_million',
                'output_usd_per_million', 'max_output_tokens')
    if any(not isinstance(config.get(key), str) or not config[key].strip() for key in required):
        raise RuntimeError('explicit agent runtime configuration required')
    web = service(web_service(environment))
    if environment == 'prod' and os.environ.get('PRODUCTION_MAINTENANCE') == '1':
        from production_maintenance import restore_frontend_entrypoint
        web = restore_frontend_entrypoint(web)
    document, assistant=configure(web,service('worker-'+environment),config,os.environ['IMAGE'],
                       os.environ['SAWA_AGENT_RUNTIME_IMAGE'],private_agent=service('agent-'+environment),
                       invoker_policy=policy(environment),portal=service("web-stg") if environment == "stg" else None,
                       portal_origin=os.environ['PORTAL_PUBLIC_ORIGIN'],portal_auth_target=os.environ.get('PORTAL_AUTH_PROXY_TARGET'),environment=environment)
    if environment == 'prod' and os.environ.get('PRODUCTION_MAINTENANCE') == '1':
        from production_maintenance import load
        _, record = load()
        document['spec']['traffic'] = [{'revisionName': record['maintenance_revision'], 'percent': 100}]
        document['metadata'].setdefault('labels', {})['sawa-maintenance-run'] = os.environ['GITHUB_RUN_ID']
        front = document['spec']['template']['spec']['containers'][0]
        front['env'] = [entry for entry in front.get('env', []) if entry['name'] != 'SAWA_RELEASE_READ_ONLY']
        front['env'].append(value('SAWA_RELEASE_READ_ONLY', '1'))
        assistant["spec"]["template"]["spec"]["containers"][0]["env"].append(value("SAWA_RELEASE_READ_ONLY", "1"))
    if environment == "stg":
        previous_web = serving_revision(web)
        if not re.fullmatch("order-web-stg-[a-z0-9-]+", previous_web) or previous_web != web["status"]["latestCreatedRevisionName"]:
            raise RuntimeError("web identity or traffic changed")
        document["metadata"]["resourceVersion"] = web["metadata"]["resourceVersion"]
        for doc, role, image in ((document, "frontend", os.environ["IMAGE"]),
                                 (assistant, "agent-runtime", os.environ["SAWA_AGENT_RUNTIME_IMAGE"])):
            annotations = doc["spec"]["template"]["metadata"].setdefault("annotations", {})
            annotations.update({"sawa.dev/source": os.environ["ORDER_SOURCE_SHA"], "sawa.dev/" + role: image})
    original = service("agent-" + environment)
    status = original["status"]
    previous = status["latestReadyRevisionName"]
    if (not re.fullmatch("agent-" + environment + "-[a-z0-9-]+", previous)
            or status.get("latestCreatedRevisionName") != previous
            or [(t.get("revisionName"), t.get("percent")) for t in status["traffic"] if t.get("percent")] != [(previous, 100)]
            or any(t.get("tag") for t in status["traffic"])
            or original["metadata"]["resourceVersion"] != assistant["metadata"]["resourceVersion"]):
        raise RuntimeError("agent identity or traffic changed")
    retained = os.environ.get("SAWA_RETAIN_STG_AGENT_REVISION")
    if retained:
        if environment != "stg" or retained != previous or document["metadata"]["name"] != "order-web-stg":
            raise RuntimeError("retained staging agent revision changed")
        try:
            replace(document)
            if serving_revision(service("agent-stg")) != retained:
                raise RuntimeError("retained agent traffic changed")
        except Exception:
            restore_staging("order-web-stg", previous_web, os.environ["IMAGE"])
            raise
        return
    assistant["spec"]["traffic"] = [{"latestRevision": True, "percent": 100}]
    try:
        replace(assistant)
        if environment == "prod" and os.environ.get("PRODUCTION_MAINTENANCE") == "1":
            from production_maintenance import resume_writer
            resume_writer("agent-prod", os.environ["SAWA_AGENT_RUNTIME_IMAGE"])
        current = service("agent-" + environment)
        ready = current["status"]["latestReadyRevisionName"]
        if (current["status"]["latestCreatedRevisionName"] != ready
                or current["spec"]["template"]["spec"]["containers"][0]["image"] != os.environ["SAWA_AGENT_RUNTIME_IMAGE"]
                or [(t.get("revisionName"), t.get("percent")) for t in current["status"]["traffic"] if t.get("percent")] != [(ready, 100)]):
            raise RuntimeError("new agent revision is not serving")
        replace(document)
    except Exception:
        # Production rollback is coordinated by the maintenance controller.
        if environment == "stg":
            restore_staging("order-web-stg", previous_web, os.environ["IMAGE"])
            restore_staging("agent-stg", previous, os.environ["SAWA_AGENT_RUNTIME_IMAGE"])
        raise


if __name__=='__main__':main()
