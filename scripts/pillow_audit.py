"""Keep the raw advisory report and attest the installed upstream backport separately."""
import json
import os
from pathlib import Path
import subprocess
import sys

FIX = Path(__file__).resolve().parents[1]/'ocr_pipeline/scripts/pillow_backport.py'


def verified_backport(dependencies, command, evidence):
    affected = [d for d in dependencies if d.get('vulns')]
    if len(affected)!=1 or any(d.get('skip_reason') or type(d.get('vulns')) is not list for d in dependencies):
        return False
    entry=affected[0]
    if (entry['name'].lower()!='pillow' or entry['version']!='13.0.0'
            or [v['id'] for v in entry['vulns']]!=['CVE-2026-137940']):
        return False
    proof = subprocess.check_output([*command,'-I','-c',FIX.read_text(),'verify'],text=True)
    if not proof.startswith('CVE-2026-137940 backport verified '):
        return False
    evidence.write_text(proof)
    print(proof.strip())
    return True


def main():
    root = Path(os.environ['SAWA_LOCAL_EVIDENCE_DIR'])
    report = root/'backend-pip-audit.json'
    result = subprocess.run([sys.executable,'-m','pip_audit','--local','--skip-editable',
                             '--format','json','--output',report])
    if not report.is_file() or result.returncode not in (0,1):
        return 1
    deps = json.loads(report.read_text())['dependencies']
    if not deps or any(d.get('skip_reason') or not isinstance(d.get('vulns'),list) for d in deps):
        return 1
    if result.returncode == 0:
        return int(any(d['vulns'] for d in deps))
    return 0 if verified_backport(deps,
                                   [sys.executable],root/'backend-pillow-proof.txt') else 1


if __name__=='__main__':
    raise SystemExit(main())
