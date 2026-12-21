#!/usr/bin/env python3
"""Run the existing PG suites serially under one exclusively owned PG16 server."""
import os
import json
from pathlib import Path

from local_hospital_test_runner import ROOT, focused_staging, git, reject_hosted_runner, staging_scope_base
from run_readonly_pg_tests import MODULES, owned_root, run, require_authority_results


def main():
    reject_hosted_runner()
    suites = ['readonly', 'c1', 'c1-guards', 'menu-identity', 'output']
    if not focused_staging() or git(
            'diff', '--name-only', staging_scope_base(), 'HEAD', '--',
            'backend/src/services/monthly_menu_identity_schema.py',
            'backend/src/maintenance/formal_migration_schema.py', 'backend/migrations',
            *MODULES['formal']):
        suites.append('formal')
    suites.extend(['online-projection', 'hospital-authority'])
    if os.environ.get('SAWA_PG_SELECTED_SUITES'):
        from local_hospital_test_runner import MANIFEST, digest, staging_test_plan
        if not focused_staging() or git('branch', '--show-current').startswith('release/prod-'):
            raise ValueError('PG subset requires focused staging')
        baseline = json.loads(Path(os.environ['SAWA_LOCAL_TEST_BASELINE_RECEIPT']).read_text())
        plan = staging_test_plan(baseline, git('rev-parse','HEAD'), digest(MANIFEST))
        requested = json.loads(os.environ['SAWA_PG_SELECTED_SUITES'])
        if not requested or not plan or plan.get('pg_suites') != requested:
            raise ValueError('PG suites differ from signed staging scope')
        suites = requested
    run_id = os.environ['SAWA_LOCAL_RUN_ID']
    result = run(ROOT, run_id, '1', 'batch', suites=suites)
    if result or 'SAWA_LOCAL_EVIDENCE_DIR' not in os.environ:
        return result
    evidence = owned_root(run_id, '1', 'batch') / 'evidence'
    authority = json.loads((evidence / 'authority-ids.json').read_text())
    require_authority_results(authority['expected'], authority['passed'], authority['skipped'])
    output = Path(os.environ['SAWA_LOCAL_EVIDENCE_DIR'])
    (output / 'authority-ids.json').write_text(json.dumps(authority, indent=2))
    return result


if __name__ == '__main__':
    raise SystemExit(main())
