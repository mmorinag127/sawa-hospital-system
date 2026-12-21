#!/usr/bin/env python3
"""Run the existing PG suites serially under one exclusively owned PG16 server."""
import os
import json
from pathlib import Path

from local_hospital_test_runner import ROOT, focused_staging, reject_hosted_runner
from run_readonly_pg_tests import owned_root, run, require_authority_results


def main():
    reject_hosted_runner()
    suites = ['readonly', 'c1', 'c1-guards', 'menu-identity', 'output']
    if not focused_staging():
        suites.append('formal')
    suites.extend(['online-projection', 'hospital-authority'])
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
