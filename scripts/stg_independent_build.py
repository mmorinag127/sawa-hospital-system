"""Prove a live staging image can stay in place across a reviewed source delta."""
import hashlib
import json
import os
import re
import subprocess
import sys

from detect_stg_surfaces import reuse_candidate
from stg_backend_cache import SERVICES, cache_image
from stg_serving_image import describe
from stg_worker_retry import template_matches


def source_delta(base, head):
    if not all(re.fullmatch('[0-9a-f]{40}', value) for value in (base, head)):
        raise ValueError('invalid source')
    subprocess.run(['git', 'merge-base', '--is-ancestor', base, head], check=True)
    raw = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z', base, head, '--'])
    return raw.decode().split('\0')[:-1]


def check_labels(component, labels, previous, head, base_image):
    built = labels['sawa.git_sha']
    if labels.get('sawa.release_branch') != 'develop':
        raise ValueError('foreign image')
    if component == 'backend' and (not re.fullmatch(
            r'asia-northeast2-docker[.]pkg[.]dev/sawahospitalsystem/backend/backend@sha256:[0-9a-f]{64}', base_image)
            or labels.get('sawa.backend_base_image') != base_image
            or labels.get('sawa.worker_context') != 'without-producer-dockerfile-v1'):
        raise ValueError('worker base changed')
    # Count every intervening edit, including changes since earlier reuse.
    source_delta(built, previous)
    for source in {built, previous}:
        if reuse_candidate(source_delta(source, head)) != component:
            raise ValueError('shared or changed inputs')
    return built


def verify(component):
    from hospital_release_context import require_context
    from stg_image_protection import require_context as require_identity
    from staging_db_target import image_config, _access_token
    from stg_ocr_producer_deploy import ready_revision, exported, comparable, replacement
    if require_context(os.environ) != 'stg':
        raise ValueError('staging only')
    require_identity()
    service = describe('services', SERVICES[component])
    name = ready_revision(service)
    revision = describe('revisions', name)
    image = cache_image(component, service, revision)
    if not image or not template_matches(service, revision):
        raise ValueError('unverified runtime')
    labels = image_config(image, component, _access_token())['Labels']
    built = check_labels(component, labels, os.environ['PREVIOUS_BACKEND_SOURCE'],
                         os.environ['ORDER_SOURCE_SHA'], os.getenv('VERIFIED_BASE', ''))
    if component == 'ocr-pipeline':
        before = exported()
        if comparable(before) != replacement(before, image):
            raise ValueError('producer runtime needs update')
    if describe('services', SERVICES[component]) != service:
        raise ValueError('service changed during verification')
    state = [name, image, built, service['spec'], service['metadata']['generation']]
    return image, hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def main():
    component = os.environ['REUSE_CANDIDATE']
    checking = sys.argv[1] == 'check'
    try:
        image, proof = verify(component)
        if checking:
            if image != os.environ['REUSE_IMAGE'] or proof != os.environ['REUSE_PROOF']:
                raise ValueError('stale staging evidence')
        else:
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                print(f'component={component}\nimage={image}\nproof={proof}', file=output)
    except Exception:
        # Never print service configuration. A failed second check blocks promotion.
        print('Staging reuse unverified: ' + ('stop' if checking else 'build both'), file=sys.stderr)
        return 1 if checking else 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
