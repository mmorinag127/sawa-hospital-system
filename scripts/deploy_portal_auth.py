"""Actions-only portal deployment, preserving worker DB secret references without disclosure."""
import json
import os
import re
import subprocess
import sys


def run(args):
    return subprocess.check_output(args, text=True)


def resolve_pushed_digest(image):
    if ':' not in image or '@' in image:
        raise RuntimeError('immutable portal image required')
    repository = image.rsplit(':', 1)[0]
    digests = json.loads(run(['docker', 'image', 'inspect', image, '--format={{json .RepoDigests}}']))
    if not isinstance(digests, list) or not all(isinstance(item, str) for item in digests):
        raise RuntimeError('immutable portal image required')
    matches = [item for item in digests if re.fullmatch(re.escape(repository) + r'@sha256:[0-9a-f]{64}', item)]
    if len(matches) != 1:
        raise RuntimeError('immutable portal image required')
    return matches[0]


def main():
    step = 'init'
    try:
        step = 'context'
        if os.getenv('GITHUB_ACTIONS') != 'true' or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch':
            raise RuntimeError('manual Actions deployment required')
        environment, image = sys.argv[1:]
        if environment not in {'stg', 'prod'}:
            raise RuntimeError('unknown environment')
        project, region = os.environ['PROJECT_ID'], os.environ['REGION']
        step = 'describe_digest'
        image = resolve_pushed_digest(image)
        if environment == 'stg':
            step = 'protect_tag'
            subprocess.run(['gcloud', 'artifacts', 'docker', 'tags', 'add', image,
                            image.split('@')[0] + ':stg-protected-' + os.environ['ORDER_SOURCE_SHA'], f'--project={project}', '--quiet'], check=True, stdout=subprocess.DEVNULL)
        step = 'describe_worker'
        worker = json.loads(run(['gcloud', 'run', 'services', 'describe', f'worker-{environment}', f'--project={project}', f'--region={region}', '--format=json']))
        spec = worker['spec']['template']['spec']
        container = spec['containers'][0]
        prefixes = ('DB_', 'PORTAL_', 'GOOGLE_OAUTH_', 'AUTOMATION_AUTH_', 'SCHOOL_LUNCH_AUTOMATION_AUTH_')
        values, secrets = [], []
        for item in container.get('env', []):
            name = item['name']
            if not (name.startswith(prefixes) or name in {'DATABASE_URL'}):
                continue
            if name == 'PORTAL_AUTH_ME_URL':
                continue
            if 'valueFrom' in item:
                ref = item['valueFrom']['secretKeyRef']
                secrets.append(f"{name}={ref['name']}:{ref['key']}")
            else:
                values.append(f"{name}={item.get('value', '')}")
        # Release constants override any stale worker configuration.
        values = [v for v in values if v.split('=', 1)[0] not in {'PORTAL_PUBLIC_ORIGIN', 'PORTAL_SESSION_ABSOLUTE_SECONDS', 'PORTAL_SESSION_IDLE_SECONDS', 'PORTAL_LOGIN_TTL_SECONDS'}]
        for name in ('PORTAL_PUBLIC_ORIGIN', 'PORTAL_SESSION_ABSOLUTE_SECONDS', 'PORTAL_SESSION_IDLE_SECONDS', 'PORTAL_LOGIN_TTL_SECONDS'):
            values.append(f'{name}={os.environ[name]}')
        values += ['AUTH_PROVIDER=local', f'APP_ENV={environment}']
        sql = worker['spec']['template']['metadata'].get('annotations', {}).get('run.googleapis.com/cloudsql-instances')
        if not sql or not any(v.startswith(('DB_HOST=', 'DATABASE_URL=', 'DB_URI=')) for v in values):
            raise RuntimeError('worker database configuration missing')
        args = ['gcloud', 'run', 'deploy', f'portal-auth-{environment}', f'--project={project}', f'--region={region}',
                '--image', image, '--service-account', f'worker-exec-{environment}@{project}.iam.gserviceaccount.com',
                '--allow-unauthenticated', '--memory', '512Mi', '--cpu', '1', '--add-cloudsql-instances', sql,
                '--set-env-vars', '^|^' + '|'.join(values), '--quiet']
        if secrets:
            args += ['--set-secrets', ','.join(secrets)]
        step = 'deploy_portal_auth'
        subprocess.run(args, check=True, stdout=subprocess.DEVNULL)
        step = 'describe_portal_url'
        url = run(['gcloud', 'run', 'services', 'describe', f'portal-auth-{environment}', f'--project={project}', f'--region={region}', '--format=value(status.url)']).strip()
        step = 'health_check'
        subprocess.run(['curl', '--fail', '--silent', '--show-error', '--retry', '5', url + '/health'], check=True, stdout=subprocess.DEVNULL)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write(f'url={url}\n')
    except Exception as exc:
        print(f'Portal deployment failed at step={step} ({type(exc).__name__}); credential-bearing details suppressed', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
