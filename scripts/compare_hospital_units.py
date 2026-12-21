"""Read-only replay against the pre-migration hospital and platform snapshots."""
import json
from graphlib import TopologicalSorter
from pathlib import Path
import subprocess
import sys
import types

import yaml
import detect_stg_surfaces as current
from local_hospital_test_runner import staging_path_plan

BASE = '5f6f6135'
PLATFORM = 'fc7a80e'
NAMES = {'web': 'order-web', 'worker': 'order-worker', 'producer': 'ocr-producer', 'agent': 'agent-runtime'}


def git(*args):
    return subprocess.check_output(['git', *args], text=True)


def compare(platform):
    def read(path):
        return git('-C', platform, 'show', PLATFORM + ':' + path)
    catalog = yaml.safe_load(read('catalog/deploy-units.yaml'))['deploy_units']
    components = json.loads(read('packages/components.json'))
    if not set(NAMES.values()) <= catalog.keys():
        raise ValueError('missing hospital unit')
    graph = json.loads(read('catalog/impact.json'))
    if set(graph) != set(catalog) or any(set(edges) - graph.keys() for edges in graph.values()):
        raise ValueError('unknown platform dependency')
    order = tuple(TopologicalSorter(graph).static_order())
    def impacted(direct):
        result = set(direct)
        for unit in order:
            if result.intersection(graph[unit]):
                result.add(unit)
        return sorted(result)
    previous = types.ModuleType('previous')
    exec(compile(git('show', BASE + ':scripts/detect_stg_surfaces.py'), BASE, 'exec'), previous.__dict__)
    rows = []
    def check(label, paths):
        before, after = previous.units(paths), current.units(paths)
        # Only explicitly reviewed copies can lose standalone web/portal builds.
        remaining = [p for p in paths if p not in current.ISOLATED_CONTRACTS]
        allowed = previous.units([p for p in remaining if p not in reviewed])
        if reviewed.intersection(remaining):
            allowed.update({'backend', 'agent'})
        if not allowed <= after:
            raise ValueError((label, allowed - after))
        plan = staging_path_plan(paths, BASE)
        rows.append(dict(case=label, before=sorted(before), after=sorted(after),
                         omitted=plan['omitted'] if plan else []))
    reviewed = {c['path']+'/'+f for name, item in components.items() if name in ('ocr-build', 'pdf-render')
                for c in item['consumers'] if c['feature']=='order' for f in item['files']}
    if reviewed != current.WORKER_BUILD | current.OCR_BUILD:
        raise ValueError('catalog OCR copies changed')
    for sha in git('rev-list', '--first-parent', '-100', BASE).splitlines():
        check(sha, git('diff', '--no-renames', '--name-only', '-z', sha+'^1', sha).split('\0')[:-1])
    # Derive expected consumers independently from the platform's build
    # contexts and the root-context agent Dockerfile at the historic SHA.
    contexts = {}
    for unit in NAMES.values():
        source = catalog[unit]['source']
        context = source['context']
        if context == '.':
            lines = git('show', BASE + ':' + source['dockerfile']).splitlines()
            contexts[unit] = [line.split()[1] for line in lines
                              if line.startswith('COPY ') and not line.startswith('COPY --from=')]
        else:
            contexts[unit] = [context]
    # The worker prepares a second context, and the agent inherits its base.
    prepare = git('show', BASE + ':scripts/prepare_hakodate_backend_deploy_source.sh')
    if 'DEST_BACKEND_DIR}/ocr_pipeline/' not in prepare or 'COPY ocr_pipeline ' not in git('show', BASE + ':backend/Dockerfile'):
        raise ValueError('worker preparation changed')
    contexts['order-worker'].append('ocr_pipeline')
    contexts['agent-runtime'].append('backend/scripts')
    consumers = {}
    for name, item in components.items():
        paths = [c['path']+'/'+f for c in item['consumers'] if c['feature']=='order' for f in item['files']]
        if paths:
            check(name, paths)
            consumers[name] = {}
            for path in paths:
                expected = {unit for unit, roots in contexts.items()
                            if any(path == root or path.startswith(root + '/') for root in roots)}
                selected = {NAMES[u] for u in current.affected_units(path)}
                if not expected or not expected <= selected:
                    raise ValueError(('missing platform consumer', path, expected - selected))
                consumers[name][path] = dict(expected=sorted(expected), selected=sorted(selected),
                                             extra=sorted(selected - expected),
                                             verify=impacted(expected))
    for path in sorted(current.ISOLATED_CONTRACTS):
        check(path, [path])
    return dict(base=BASE, platform=PLATFORM, consumers=consumers, rows=rows)


if __name__ == '__main__':
    print(json.dumps(compare(Path(sys.argv[1]).resolve()), indent=2))
