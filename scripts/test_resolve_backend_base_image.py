import json
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

import resolve_backend_base_image as resolver


class BackendBaseResolutionTest(unittest.TestCase):
    fingerprint = 'a' * 64
    digest = 'sha256:' + 'b' * 64

    def inventory(self):
        return json.dumps([dict(package=resolver.REPOSITORY, version=self.digest,
            tags=['stg-backend-base-yomitoku-cpu-' + self.fingerprint[:12] + '-20261026-212804'])])

    def config(self):
        return {'Os': 'linux', 'Architecture': 'amd64',
            'Config': {'Labels': {'sawa.backend_base_fingerprint': self.fingerprint}},
            'RepoDigests': [resolver.REPOSITORY + '@' + self.digest]}

    def test_staging_gemini_excludes_legacy_images_and_producer(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/deploy-stg.yml').read_text()
        self.assertIn('--target fax-staging -f backend/Dockerfile.base', workflow)
        self.assertNotIn('stg_ocr_producer_deploy.py', workflow)
        self.assertNotIn('ocr_pipeline/Dockerfile', workflow)
        with patch.object(resolver.subprocess, 'check_output', return_value=self.inventory()), \
             patch.object(resolver.subprocess, 'run') as pull:
            self.assertEqual(resolver.resolve(self.fingerprint, gemini=True), '')
            pull.assert_not_called()
        with patch.object(resolver.subprocess, 'check_output', side_effect=[
                self.inventory().replace('yomitoku-cpu', 'gemini'), json.dumps(self.config())]), \
             patch.object(resolver.subprocess, 'run'):
            self.assertEqual(resolver.resolve(self.fingerprint, gemini=True), resolver.REPOSITORY + '@' + self.digest)

    def test_complete_fingerprint_and_digest_are_verified_before_reuse(self):
        for prefix in ('stg', 'prod'):
            with self.subTest(prefix=prefix), \
                 patch.object(resolver.subprocess, 'check_output', side_effect=[
                     self.inventory().replace('stg-backend', prefix + '-backend'), json.dumps(self.config())]) as read, \
                 patch.object(resolver.subprocess, 'run') as pull:
                image = resolver.resolve(self.fingerprint)
                self.assertEqual(image, resolver.REPOSITORY + '@' + self.digest)
                self.assertEqual(read.call_args_list[1].args[0][-1], image)
                self.assertEqual(pull.call_args.args[0], ['docker', 'pull', '--platform', 'linux/amd64', image])
                self.assertTrue(pull.call_args.kwargs['check'])

    def test_missing_fingerprint_returns_empty_without_docker_or_build(self):
        with patch.object(resolver.subprocess, 'check_output', return_value='[]'), \
             patch.object(resolver.subprocess, 'run') as run:
            self.assertEqual(resolver.resolve(self.fingerprint), '')
            run.assert_not_called()

    def test_wrong_full_fingerprint_platform_digest_or_config_is_rejected(self):
        invalid = []
        for key, value in [('Os', 'windows'), ('Architecture', 'arm64'), ('RepoDigests', []), ('Config', None)]:
            config = self.config()
            config[key] = value
            invalid.append(config)
        config = self.config()
        config['Config']['Labels']['sawa.backend_base_fingerprint'] = 'a' * 63 + 'b'
        invalid.append(config)
        invalid.append([])
        for config in invalid:
            with self.subTest(config=config), \
                 patch.object(resolver.subprocess, 'check_output', side_effect=[self.inventory(), json.dumps(config)]), \
                 patch.object(resolver.subprocess, 'run'):
                with self.assertRaises(ValueError):
                    resolver.resolve(self.fingerprint)

    def test_invalid_inventory_and_identity_are_rejected_before_pull(self):
        row = json.loads(self.inventory())[0]
        variants = [{}, [None], [{**row, 'tags': [None]}], [{**row, 'package': 'foreign/repository'}],
                    [{**row, 'version': '../untrusted'}]]
        for value in variants:
            with self.subTest(value=value), patch.object(resolver.subprocess, 'check_output', return_value=json.dumps(value)), \
                 patch.object(resolver.subprocess, 'run') as pull:
                with self.assertRaises(ValueError):
                    resolver.resolve(self.fingerprint)
                pull.assert_not_called()

    def test_invalid_fingerprint_does_not_start_cloud_command(self):
        with patch.object(resolver.subprocess, 'check_output') as read:
            with self.assertRaises(ValueError):
                resolver.resolve('a' * 12)
            read.assert_not_called()

    def test_cloud_or_pull_failure_is_not_reinterpreted_as_cache_miss(self):
        with patch.object(resolver.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, 'gcloud')):
            with self.assertRaises(subprocess.CalledProcessError):
                resolver.resolve(self.fingerprint)
        with patch.object(resolver.subprocess, 'check_output', return_value=self.inventory()), \
             patch.object(resolver.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'docker')):
            with self.assertRaises(subprocess.CalledProcessError):
                resolver.resolve(self.fingerprint)

    def test_cache_is_bound_to_the_single_serving_revision_and_repository(self):
        from stg_backend_cache import SERVICES, PREFIX, cache_image
        for component, service in SERVICES.items():
            name = service + '-001'
            image = PREFIX + component + '@' + self.digest
            status = dict(latestReadyRevisionName=name, latestCreatedRevisionName=name,
                          traffic=[dict(revisionName=name, percent=100)])
            live = dict(metadata=dict(name=service), status=status)
            revision = dict(metadata=dict(name=name), status=dict(imageDigest=image),
                            spec=dict(containers=[dict(image=image)]))
            self.assertEqual(cache_image(component, live, revision), image)
            for other in set(SERVICES) - {component}:
                self.assertIsNone(cache_image(other, live, revision))
            for key, value in [('latestCreatedRevisionName', name+'x'),
                               ('traffic', [dict(revisionName=name, percent=99)])]:
                with patch.dict(status, {key: value}):
                    self.assertIsNone(cache_image(component, live, revision))
            revision['status']['imageDigest'] = image+'x'
            self.assertIsNone(cache_image(component, live, revision))

    def test_every_private_base_pull_authenticates_in_its_own_step(self):
        workflows = Path(__file__).resolve().parents[1] / '.github/workflows'
        for environment in ('stg', 'prod'):
            source = (workflows / f'deploy-{environment}.yml').read_text()
            steps = re.split(r'^      - ', source, flags=re.MULTILINE)
            lookups = [step for step in steps if 'scripts/resolve_backend_base_image.py' in step]
            self.assertGreaterEqual(len(lookups), 2, environment)
            for step in lookups:
                with self.subTest(environment=environment, step=step.splitlines()[0]):
                    before_pull = step.split('scripts/resolve_backend_base_image.py', 1)[0]
                    self.assertRegex(
                        before_pull,
                        r'(?m)^ +gcloud auth configure-docker (?:"\$\{REGION\}-docker\.pkg\.dev"|asia-northeast2-docker\.pkg\.dev) --quiet$',
                    )

    def test_both_workflows_resolve_before_build_and_preserve_deploy_gates(self):
        root = Path(__file__).resolve().parents[1]
        for environment in ('stg', 'prod'):
            source = (root / f'.github/workflows/deploy-{environment}.yml').read_text()
            start = source.index('name: Ensure backend base image')
            end = source.index('- id: prepare', start)
            step = source[start:end]
            self.assertLess(step.index('resolve_backend_base_image.py'), step.index('docker build'))
            self.assertIn('if [ -n "$existing_image" ]; then', step)
            self.assertIn('echo "image=$existing_image"', step)
            self.assertIn('sawa.backend_base_fingerprint=${current_base_fingerprint}', step)
            self.assertNotIn('BACKEND_BASE_FINGERPRINT', source)
            self.assertIn('workflow_dispatch:', source)
            if environment == 'prod':
                self.assertIn('release/prod-', source)


if __name__ == '__main__':
    unittest.main()


def test_worker_retry_requires_immutable_configuration():
    import pytest
    from copy import deepcopy
    from stg_worker_retry import matches
    from stg_serving_image import PREFIX
    name = 'worker-stg-001'
    image = PREFIX + 'backend@sha256:' + 'b'*64
    sha = 'a'*40
    status = dict(latestReadyRevisionName=name, latestCreatedRevisionName=name,
                  conditions=[dict(type='Ready', status='True')],
                  traffic=[dict(revisionName=name, percent=100)])
    live = dict(metadata=dict(name='worker-stg'), status=status)
    env = dict(FACILITY_MASTER_URI='gs://bucket/file', TEMPLATE_BUCKET='templates',
               PORTAL_AUTH_ME_URL='https://portal/auth/me', DB_NAME='orders')
    args = ['--update-env-vars=TEMPLATE_BUCKET=templates',
            '--update-env-vars=DB_NAME=orders,PORTAL_AUTH_ME_URL=https://portal/auth/me',
            '--update-env-vars=^|^FACILITY_MASTER_URI=gs://bucket/file']
    container = dict(image=image, resources=dict(limits=dict(memory='8Gi', cpu='2000m')),
                     env=[dict(name=k, value=v) for k,v in env.items()])
    rev = dict(metadata=dict(name=name), status=dict(imageDigest=image),
               spec=dict(containers=[container], timeoutSeconds=1800, containerConcurrency=2))
    live['metadata']['generation'] = status['observedGeneration'] = 4
    rev['metadata'].update(annotations={'network':'internal'}, labels={'env':'stg'})
    rev['spec']['serviceAccountName'] = 'worker'
    live['spec'] = dict(template=deepcopy(rev))
    live['metadata']['annotations'] = {'serving.knative.dev/lastModifier':'deploy'}
    rev['metadata']['annotations']['serving.knative.dev/creator'] = 'deploy'
    container['name'] = 'backend-1'
    tags = {'sawa.git_sha':sha, 'sawa.release_branch':'develop'}
    limits = ['2','8Gi','1800','2']
    def check():
        return matches(live, rev, image, tags, sha, limits, args)
    assert check()
    for target, change in [(status, dict(observedGeneration=3)),
                           (rev['metadata']['annotations'], {'serving.knative.dev/creator':'other'}),
                           (rev['metadata']['annotations'], dict(network='external')),
                           (rev['metadata']['annotations'], dict(unexpected='extra')),
                           (rev['metadata']['labels'], dict(unexpected='extra')),
                           (rev['metadata']['labels'], dict(env='other')),
                           (rev['spec'], dict(serviceAccountName='other')),
                           (rev['spec'], dict(volumes=[{'name':'new'}])),
                           (status, dict(latestCreatedRevisionName='other')),
                           (status, dict(traffic=[dict(revisionName=name, percent=80)])),
                           (status, dict(conditions=[])), (rev['status'], dict(imageDigest=image+'x')),
                           (tags, {'sawa.git_sha':'b'*40}), (tags, {'sawa.release_branch':'main'}),
                           (rev['spec'], dict(timeoutSeconds=300)), (rev['spec'], dict(containerConcurrency=4)),
                           (container['resources']['limits'], dict(memory='4Gi')),
                           (container['resources']['limits'], dict(cpu='1000m'))]:
        with patch.dict(target, change):
            assert not check()
    # Even a consistent service/revision must match the requested update.
    with patch.dict(live['spec']['template'], spec=rev['spec']):
        with patch.dict(container['resources']['limits'], memory='4Gi'):
            assert not check()
        with patch.dict(container['env'][0], value='changed'):
            assert not check()
    for entry in container['env']:
        with patch.dict(entry, value='changed'):
            assert not check()
    with pytest.raises(ValueError):
        matches(live, rev, image, tags, sha, limits, args + args[:1])
