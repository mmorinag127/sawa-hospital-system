"""Skip only the redundant worker replacement on an identical staging retry."""
from copy import deepcopy
import os
import re
import sys

from stg_backend_cache import cache_image
from stg_serving_image import describe


def desired_env(args):
    result = {}
    for arg in args:
        if not arg.startswith('--update-env-vars='):
            raise ValueError('unexpected worker option')
        raw = arg.split('=', 1)[1]
        delimiter = ','
        if raw.startswith('^'):
            _, delimiter, raw = raw.split('^', 2)
        for pair in raw.split(delimiter):
            key, value = pair.split('=', 1)
            if not re.fullmatch('[A-Z_][A-Z0-9_]*', key) or key in result:
                raise ValueError('ambiguous worker environment')
            result[key] = value
    if not {'FACILITY_MASTER_URI', 'TEMPLATE_BUCKET', 'PORTAL_AUTH_ME_URL'} <= result.keys():
        raise ValueError('missing dependency configuration')
    return result


def template_matches(service, revision):
    template = service['spec']['template']
    if service['metadata']['generation'] != service['status']['observedGeneration']:
        return False
    # Only server identities may appear exclusively on the revision.
    generated = {
        'annotations': {'run.googleapis.com/operation-id'},
        'labels': {'cloud.googleapis.com/location', 'serving.knative.dev/configuration',
                   'serving.knative.dev/configurationGeneration', 'serving.knative.dev/route',
                   'serving.knative.dev/service', 'serving.knative.dev/serviceUid'},
    }
    for group, identity in generated.items():
        expected = dict(template['metadata'][group])
        if group == 'annotations':
            expected['serving.knative.dev/creator'] = service['metadata'][group]['serving.knative.dev/lastModifier']
            key = 'run.googleapis.com/ingress'
            if key in service['metadata'].get(group, {}):
                expected[key] = service['metadata'][group][key]
        actual = {k:v for k,v in revision['metadata'][group].items() if k in expected or k not in identity}
        if expected != actual:
            return False
    actual = deepcopy(revision['spec'])
    desired = template['spec']
    # Cloud Run supplies a name for an unnamed single container.
    if len(desired['containers']) != 1 or len(actual['containers']) != 1:
        return False
    if 'name' not in desired['containers'][0]:
        actual['containers'][0].pop('name', None)
    return desired == actual


def matches(service, revision, image, labels, sha, limits, changes):
    status = service['status']
    spec = revision['spec']
    if (not template_matches(service, revision) or cache_image('backend', service, revision) != image
            or not re.fullmatch('[0-9a-f]{40}', sha)
            or labels.get('sawa.git_sha') != sha or labels.get('sawa.release_branch') != 'develop'
            or len(status['traffic']) != 1 or status['traffic'][0].get('tag')
            or not any(c['type'] == 'Ready' and c['status'] == 'True' for c in status['conditions'])):
        return False
    container = spec['containers'][0]
    requested_cpu, memory, timeout, concurrency = limits
    resources = container['resources']['limits']
    if (resources['cpu'] not in (requested_cpu, str(int(requested_cpu)*1000)+'m')
            or resources['memory'] != memory or str(spec['timeoutSeconds']) != timeout
            or str(spec['containerConcurrency']) != concurrency):
        return False
    env = {entry['name']: entry.get('value') for entry in container['env']}
    return len(env) == len(container['env']) and all(env.get(k) == v for k, v in desired_env(changes).items())


def main():
    from registry_image_digest import resolve_image_digest
    from staging_db_target import image_config, _access_token
    image = resolve_image_digest(sys.argv[1])
    service = describe('services', 'worker-stg')
    name = service['status']['latestReadyRevisionName']
    revision = describe('revisions', name)
    if cache_image('backend', service, revision) != image:
        return 1
    labels = image_config(image, 'backend', _access_token())['Labels']
    source = os.environ['ORDER_SOURCE_SHA']
    if os.getenv('STG_RETAIN_WORKER') == 'true':
        from stg_independent_build import verify
        verified, proof = verify('backend')
        if verified != image or proof != os.environ['REUSE_PROOF']:
            return 1
        source = labels['sawa.git_sha']
    args = sys.stdin.buffer.read().decode().split('\0')
    if args.pop() or not matches(service, revision, image, labels, source, sys.argv[2:], args):
        return 1
    if describe('services', 'worker-stg') != service:
        return 1
    print(name)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        # Never expose runtime values. Unverified inputs require ordinary deployment.
        sys.exit(1)
