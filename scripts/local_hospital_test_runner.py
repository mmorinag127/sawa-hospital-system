#!/usr/bin/env python3
"""Run hospital regression commands locally and create a manually submitted receipt."""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import time
from local_receipt_signing import sign, verify_signed
from local_command_evidence import CommandEvidence, validate_proof


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "scripts/local_hospital_test_manifest.json"

READ_ONLY_AUDITS = {
    'backend-audit': 'cd backend && python3 -m pip_audit --local --skip-editable',
}
AUDIT_TRANSPORT_ERRORS = (
    b'requests.exceptions.ReadTimeout:',
    b'requests.exceptions.ConnectionError:',
    b'docker.raw.sock: connect: connection refused',
    b'unable to upgrade to h2c, received 500',
)


def execute_command(name, command, log, environment):
    for attempt in range(2):
        with log.open('wb' if attempt == 0 else 'ab') as stream:
            if attempt:
                stream.write(b'\n[read-only audit transport retry 2/2]\n')
                stream.flush()
            result = subprocess.run(['bash', '-euo', 'pipefail', '-c', command], cwd=ROOT,
                                    env=environment, stdout=stream, stderr=subprocess.STDOUT)
        if result.returncode == 0 or attempt or READ_ONLY_AUDITS.get(name) != command:
            return result
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size - 65536))
            tail = stream.read()
        if not any(error in tail for error in AUDIT_TRANSPORT_ERRORS):
            return result
        time.sleep(1)


def focused_staging():
    mode = os.environ.get('SAWA_LOCAL_TEST_MODE')
    if mode not in (None, 'full', 'impact', 'focused'):
        raise ValueError('Unknown local test mode')
    branch = git('branch', '--show-current')
    return mode == 'focused' and bool(branch) and (
        not branch.startswith('release/prod-') or bool(os.environ.get('SAWA_LOCAL_RELEASE_FOCUS_BASE')))


def staging_scope_base():
    if os.environ.get('SAWA_LOCAL_RELEASE_FOCUS_BASE') and focused_staging():
        return os.environ['SAWA_LOCAL_RELEASE_FOCUS_BASE']
    receipt_path = os.environ.get('SAWA_LOCAL_TEST_BASELINE_RECEIPT')
    if not receipt_path or not focused_staging():
        return git('merge-base', 'HEAD', 'origin/develop')
    raw = Path(receipt_path).read_bytes()
    receipt = verify_signed(json.loads(raw))
    source = receipt.get('source_sha_end') if isinstance(receipt, dict) else None
    if not isinstance(source, str) or len(source) != 40 or any(ch not in '0123456789abcdef' for ch in source):
        raise ValueError('Verified local baseline has no exact source SHA')
    validate_receipt(receipt, source, digest(MANIFEST))
    try:
        git('merge-base', '--is-ancestor', source, 'HEAD')
    except subprocess.CalledProcessError as exc:
        raise ValueError('Verified local baseline is not an ancestor of this source') from exc
    evidence = os.environ.get('SAWA_LOCAL_EVIDENCE_DIR')
    if evidence:
        (Path(evidence) / 'scope-baseline.json').write_text(json.dumps({
            'source_sha': git('rev-parse', 'HEAD'), 'base_sha': source,
            'receipt_sha256': hashlib.sha256(raw).hexdigest(),
            'definition_sha256': receipt['definition_sha256'],
            'purpose': 'change selection only; omitted tests are not claimed as passed',
        }, indent=2) + '\n')
    return source


def page_tests(paths):
    """Return extra browser specs only for reviewed, page-local changes."""
    pages = {
        "admin/users": ("admin_users",),
        "orders/index": ("orders_index", "order_confirm", "shipping_visibility", "shipping_status_manual"),
        "orders/[id]": ("orders_index", "order_confirm", "workflow_v2_sheet_edit", "shipping_history"),
        "orders/[id]/workflow-v2": ("orders_index", "order_confirm", "workflow_v2_sheet_edit",
                                   "menu_amount_recovery", "shipping_status_manual"),
        "shipping": ("shipping_history", "shipping_status_manual", "shipping_visibility"),
        "shipping-history": ("shipping_history", "shipping_visibility"),
        "menu-masters": ("menu_masters", "menu_amount_recovery"),
        "daily-delivery-notes": ("daily_delivery_notes",),
        "pdf-upload": ("pdf_upload",),
    }
    monthly = ("monthly_menu", "monthly_menu_editor", "monthly_menu_saved_import",
               "menu_amount_recovery", "menu_masters")
    pages.update({"menus/index": monthly, "menus/[monthId]": monthly})
    selected = {"admin_users"}
    local = False
    for path in paths:
        if path.startswith("docs/"):
            continue
        key = path.removeprefix("frontend/src/pages/").removesuffix(".tsx")
        if key not in pages or path != f"frontend/src/pages/{key}.tsx":
            return None
        selected.update(pages[key])
        local = True
    return sorted("tests/e2e/" + name + ".spec.ts" for name in selected) if local else None


def frontend_scope(group):
    if group not in ('config', 'e2e'):
        raise ValueError('Unknown frontend verification group')
    if not focused_staging():
        return None
    value = json.loads((ROOT / 'infra/ci/staging_frontend_scope.json').read_text())
    if (not isinstance(value, dict) or set(value) != {'version', 'scope', 'config', 'e2e'}
            or type(value['version']) is not int or value['version'] != 1
            or value['scope'] != 'staging-core-and-page-repair'):
        raise ValueError('Invalid staging frontend scope')
    for kind in ('config', 'e2e'):
        modules = value[kind]
        if (not isinstance(modules, list) or not modules
                or any(not isinstance(name, str) for name in modules)
                or len(set(modules)) != len(modules)):
            raise ValueError('Invalid staging frontend module list')
        for name in modules:
            if (not isinstance(name, str) or not name.startswith('tests/')
                    or '..' in Path(name).parts or not (ROOT / 'frontend' / name).is_file()
                    or (kind == 'e2e' and not name.endswith('.spec.ts'))
                    or (kind == 'config' and not name.endswith(('.test.cjs', '.test.mjs', '.test.js')))):
                raise ValueError('Invalid staging frontend module')
    if group == 'config':
        discovered = {
            str(path.relative_to(ROOT / 'frontend'))
            for pattern in ('tests/config/**/*.test.js', 'tests/config/**/*.test.mjs', 'tests/config/**/*.test.cjs',
                            'tests/*.test.js', 'tests/*.test.mjs', 'tests/*.test.cjs')
            for path in (ROOT / 'frontend').glob(pattern)
            if path.is_file()
        }
        return sorted(discovered | set(value[group]))
    discovered = {str(path.relative_to(ROOT / 'frontend'))
                  for pattern in ('*.spec.ts', '*.spec.tsx', '*.spec.js', '*.spec.mjs', '*.spec.cjs')
                  for path in (ROOT / 'frontend/tests/e2e').rglob(pattern) if path.is_file()}
    baseline = os.environ.get("SAWA_LOCAL_TEST_BASELINE_RECEIPT")
    if baseline and not git("branch", "--show-current").startswith("release/prod-"):
        plan = staging_test_plan(json.loads(Path(baseline).read_text()), git("rev-parse", "HEAD"), digest(MANIFEST))
        if plan and plan.get("page_tests"):
            required = set(plan["page_tests"]) | set(value[group])
            if not required <= discovered:
                raise ValueError("Required browser spec missing")
            return sorted(required)
    return sorted(discovered | set(value[group]))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reject_hosted_runner() -> None:
    if os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"):
        raise SystemExit("local hospital tests refuse GITHUB_ACTIONS=true or CI=true")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def clean_tree() -> bool:
    return not git("status", "--porcelain")


def require_frontend_dependencies() -> None:
    modules = ROOT / "frontend" / "node_modules"
    required = (".package-lock.json", ".bin/eslint", ".bin/tsc", ".bin/next",
                "@playwright/test/package.json")
    missing = [name for name in required if not (modules / name).is_file()]
    if missing:
        raise SystemExit("prepare frontend dependencies with npm ci before the local batch: "
                         + ", ".join(missing))


def public_navigation_change(before: bytes, after: bytes) -> bool:
    """Allow only adding the reviewed public flag to the existing web build."""
    flag = b'NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED'
    continuation = bytes((92, 10))
    start = b'          docker build ' + continuation
    api = b'            --build-arg "NEXT_PUBLIC_API_BASE_URL=/api/hospital" ' + continuation
    option = b'            --build-arg ' + flag + b'=true ' + continuation
    if before.count(start + api) != 1 or flag in before or after.count(flag) != 1:
        return False
    if after.replace(option, b'', 1) != before or after.count(start + api) != 1:
        return False
    for line in after.split(start + api, 1)[1].splitlines(keepends=True):
        if line == option:
            return True
        if not line.startswith(b'            --build-arg ') or not line.endswith(continuation):
            break
    return False


def production_focus(baseline, target, definition):
    prior = verify_signed(baseline)
    if not isinstance(prior, dict) or prior.get('receipt_version') != 2:
        raise ValueError('Production focus requires a direct signed full run, not a composed receipt')
    source = prior.get('source_sha_end', '')
    validate_receipt(prior, source, definition, require_full=True)
    git('merge-base', '--is-ancestor', source, target)
    paths = git('diff', '--no-renames', '--name-only', '-z', source, target).rstrip('\0').split('\0')
    removed = git('diff', '--no-renames', '--diff-filter=D', '--name-only', source, target)
    mapped = json.loads((ROOT / 'infra/ci/staging_backend_scope.json').read_text())['sources']
    assistant_ui = {
        'frontend/src/pages/assistant.tsx',
        'frontend/src/components/assistant/BusinessProgress.tsx',
    }
    from run_local_agent_tests import ASSISTANT_BUDGET_INPUTS

    def reviewed(path):
        if path == '.github/workflows/deploy-prod.yml' and paths == [path]:
            blobs = [subprocess.check_output(['git', 'show', f'{commit}:{path}'], cwd=ROOT)
                     for commit in (source, target)]
            modes = [git('ls-tree', commit, '--', path).split(' ', 1)[0] for commit in (source, target)]
            return modes == ['100644', '100644'] and public_navigation_change(*blobs)
        frontend_test = Path(path)
        return (path.startswith('backend/src/services/') and path in mapped and mapped[path] != ['*']
                or path in assistant_ui
                or path.startswith('experiments/agent_assistant/')
                and path.removeprefix('experiments/agent_assistant/') in ASSISTANT_BUDGET_INPUTS
                or path.startswith('backend/tests/') and frontend_test.name.startswith('test_') and path.endswith('.py')
                or frontend_test.parent.as_posix() == 'frontend/tests' and path.endswith('.test.cjs')
                or path.startswith('frontend/tests/e2e/') and path.endswith('.spec.ts')
                or path.startswith('docs/') and path.endswith('.md'))

    if removed or not all(paths) or not all(reviewed(path) for path in paths):
        raise ValueError('Unmapped, shared or removed files require an explicit full run')
    return {'base_sha': source, 'changed_paths': paths}


def staging_test_plan(envelope, target, definition):
    """Only a direct signed full run can cover unchanged staging commands."""
    prior = verify_signed(envelope)
    if (not isinstance(prior, dict) or prior.get("receipt_version") != 2
            or prior.get("backend_selection", {}).get("mode") != "full"):
        return None
    source = prior["source_sha_end"]
    validate_receipt(prior, source, definition, require_full=True)
    git("merge-base", "--is-ancestor", source, target)
    # Preserve whitespace and both sides of moves, including moves into docs.
    raw = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z",
                                   source, target, "--"], cwd=ROOT)
    paths = [os.fsdecode(path) for path in raw.split(b"\0") if path]
    return staging_path_plan(paths, source)


def pg_test_plan(paths, source):
    """Only dedicated test edits may narrow the database batch."""
    from run_readonly_pg_tests import MODULES
    files = {p for p in paths if not p.startswith('docs/')}
    if not files or not files <= {p for group in MODULES.values() for p in group}:
        return None
    groups = {name for name, members in MODULES.items() if files.intersection(members)}
    # Startup, authority checks and retained projection failures remain mandatory.
    groups.update({'hospital-authority', 'online-projection', 'readonly'})
    if groups.intersection({'c1', 'c1-guards', 'menu-identity'}):
        groups.update({'c1', 'c1-guards', 'menu-identity'})
    if 'formal' in groups:
        return None
    order = ['readonly', 'c1', 'c1-guards', 'menu-identity', 'output', 'online-projection', 'hospital-authority']
    optional = {'c1':'hospital-c1-pg', 'c1-guards':'hospital-c1-guard-pg',
                'menu-identity':'hospital-menu-identity-pg'}
    # The output command also owns online-projection. The signed suite list
    # distinguishes that check from the output migration and history tests.
    omitted = {cmd for group, cmd in optional.items() if group not in groups}
    omitted.update({'frontend-config','frontend-inspection-read','frontend-e2e',
                    'copy-refresh-owned-postgres','producer-tests','agent-assistant-tests'})
    return dict(base_sha=source, units=[], omitted=sorted(omitted),
                pg_suites=[g for g in order if g in groups])


def staging_path_plan(paths, source):
    from detect_stg_surfaces import ISOLATED_CONTRACTS, units
    affected = units(paths)
    pg = pg_test_plan(paths, source)
    if pg:
        return pg
    # These test modules run in the retained Python contract batch. A signed
    # baseline covers unchanged business code, browser suites and PG inputs.
    contract_only = bool(ISOLATED_CONTRACTS.intersection(paths)) and all(
        path in ISOLATED_CONTRACTS or path.startswith("docs/") for path in paths)
    # A test-only change may have no deploy target but still needs its own tests.
    # Native agent code includes other systems' schema contracts used by PG tests.
    if not contract_only and (affected - {"web", "agent"} or "frontend/public/assistant-workflow.css" in paths
            or any(not path.startswith(("frontend/", "docs/", "experiments/agent_assistant/"))
                   for path in paths)):
        return None
    omitted = {
        "copy-refresh-owned-postgres", "producer-tests", "modernization-pg-output",
        "live-schema-adoption", "hospital-readonly-pg", "hospital-c1-pg",
        "hospital-c1-guard-pg", "hospital-menu-identity-pg",
    }
    if contract_only or "agent" not in affected and not any("assistant" in path.lower() for path in paths):
        omitted.add("agent-assistant-tests")
    if contract_only or all(path.startswith("docs/") for path in paths):
        omitted.update({"frontend-config", "frontend-inspection-read", "frontend-e2e"})
    plan = {"base_sha": source, "units": sorted(affected), "omitted": sorted(omitted)}
    if contract_only:
        targets = {"scripts/test_resolve_backend_base_image.py": "image-source-contracts",
                   "scripts/test_tls_trust.py": "tls-trust-contracts",
                   "scripts/test_tls_workflows.py": "tls-workflow-contracts",
                   "scripts/test_local_runtime_audits.py": "runtime-audit-contracts"}
        plan["contract_modules"] = sorted(ISOLATED_CONTRACTS.intersection(paths))
        keep = {targets[path] for path in plan["contract_modules"]}
        plan["omitted"] = sorted(omitted | {item["name"] for item in json.loads(MANIFEST.read_text())["commands"]
                                            if item["command"] == "python3 scripts/run_local_backend_tests.py --contracts"
                                            and item["name"] not in keep})
    specs = page_tests(paths)
    if specs:
        plan["page_tests"] = specs
    return plan


def validate_receipt(receipt: dict, expected_sha: str, expected_definition_hash: str, *, require_full: bool = False) -> None:
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 13:
        if set(receipt) != {'receipt_version', 'baseline', 'scope', 'focused_run'}:
            raise ValueError('Production focus receipt fields do not match')
        scope = production_focus(receipt['baseline'], expected_sha, expected_definition_hash)
        inner = receipt['focused_run']
        if (receipt['scope'] != scope or not isinstance(inner, dict) or inner.get('receipt_version') != 2
                or not isinstance(inner.get('backend_selection'), dict)
                or inner['backend_selection'].get('mode') != 'focused'
                or inner['backend_selection'].get('reused') != 0):
            raise ValueError('Production focus must attest fresh focused execution for the exact scope')
        validate_receipt(inner, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 12:
        from documented_staging_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 11:
        from ocr_reset_release_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash, require_staging=require_full)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 10:
        from connected_ruling_release_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash, require_staging=require_full)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 9:
        from production_display_delta_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 8:
        if require_full:
            raise ValueError('Staging orientation delta is not a full production proof')
        from run_local_rotation_stg_proof import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 7:
        if require_full:
            raise ValueError('shipping frontend proof authorizes staging only')
        from run_local_shipping_stg_proof import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 6:
        from production_change_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 5:
        from production_corrective_receipt import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if isinstance(receipt, dict) and receipt.get('receipt_version') == 4:
        from production_deploy_supplement import validate
        validate(receipt, expected_sha, expected_definition_hash)
        return
    if type(receipt) is not dict:
        raise ValueError("receipt fields do not match the local receipt contract")
    omitted = set()
    if isinstance(receipt, dict) and receipt.get("receipt_version") == 14:
        if require_full or receipt.get("backend_selection", {}).get("mode") != "focused":
            raise ValueError("Staging unit selection cannot authorize production")
        plan = staging_test_plan(receipt["baseline"], expected_sha, expected_definition_hash)
        if not plan or plan != receipt.get("staging_plan"):
            raise ValueError("Staging test scope differs from the verified diff")
        omitted = set(plan["omitted"])
        receipt = {key: value for key, value in receipt.items() if key not in ("baseline", "staging_plan")}
        receipt["receipt_version"] = 3 if "command_reuse" in receipt else 2
    required = {"receipt_version", "owner_attestation", "source_sha_start", "source_sha_end", "clean_before", "clean_after", "definition_sha256", "commands"}
    if receipt.get("receipt_version") in (2, 3):
        required.add("backend_selection")
    if receipt.get("receipt_version") == 3:
        required.add("command_reuse")
    if type(receipt) is not dict or set(receipt) != required:
        raise ValueError("receipt fields do not match the local receipt contract")
    if type(receipt["receipt_version"]) is not int or receipt["receipt_version"] not in (1, 2, 3) or receipt["owner_attestation"] != "manual":
        raise ValueError("receipt must be a supported manual owner attestation")
    if receipt["receipt_version"] in (2, 3):
        selection = receipt["backend_selection"]
        if require_full and (not isinstance(selection, dict) or selection.get("mode") != "full"):
            raise ValueError("production requires full backend execution")
        if (not isinstance(selection, dict) or set(selection) != {"source_sha", "mode", "executed", "reused", "report_sha256"}
                or selection["source_sha"] != expected_sha or selection["mode"] not in ("full", "impact", "focused")
                or any(type(selection[key]) is not int or selection[key] < 0 for key in ("executed", "reused"))
                or not selection["executed"] + selection["reused"]
                or (selection["mode"] == "full" and selection["reused"])
                or not isinstance(selection["report_sha256"], str)
                or len(selection["report_sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in selection["report_sha256"])):
            raise ValueError("invalid signed backend selection evidence")
    if receipt["source_sha_start"] != expected_sha or receipt["source_sha_end"] != expected_sha or receipt["definition_sha256"] != expected_definition_hash:
        raise ValueError("receipt source SHA or command definition hash does not match")
    if receipt["clean_before"] is not True or receipt["clean_after"] is not True:
        raise ValueError("receipt requires a clean tree before and after local tests")
    if not all(isinstance(receipt[key], bool) for key in ("clean_before", "clean_after")):
        raise ValueError("receipt clean flags must be booleans")
    if len(expected_sha) != 40 or any(ch not in "0123456789abcdef" for ch in expected_sha):
        raise ValueError("expected source SHA must be a full lowercase Git SHA")
    if len(expected_definition_hash) != 64 or any(ch not in "0123456789abcdef" for ch in expected_definition_hash):
        raise ValueError("expected definition hash must be SHA256")
    commands = receipt["commands"]
    if not isinstance(commands, list) or not commands:
        raise ValueError("receipt must contain every local command")
    expected_commands = json.loads(MANIFEST.read_text())["commands"]
    expected_commands = [item for item in expected_commands if item["name"] not in omitted]
    if len(commands) != len(expected_commands):
        raise ValueError("receipt must contain every manifest command exactly once")
    for command, expected in zip(commands, expected_commands):
        if set(command) != {"name", "command_sha256", "log_sha256", "exit_code"}:
            raise ValueError("receipt command fields do not match the local receipt contract")
        if not isinstance(command["name"], str) or not isinstance(command["command_sha256"], str) or not isinstance(command["log_sha256"], str):
            raise ValueError("receipt command hashes are invalid")
        if any(len(command[key]) != 64 or any(ch not in "0123456789abcdef" for ch in command[key])
               for key in ("command_sha256", "log_sha256")):
            raise ValueError("receipt command hashes must be SHA256")
        if type(command["exit_code"]) is not int or command["exit_code"] != 0:
            raise ValueError("receipt contains an unsuccessful local command")
        if command["name"] != expected["name"] or command["command_sha256"] != hashlib.sha256(expected["command"].encode()).hexdigest():
            raise ValueError("receipt command does not match the local test manifest")
    if receipt['receipt_version'] == 3:
        reuse = receipt['command_reuse']
        if require_full or not isinstance(reuse, list) or not reuse:
            raise ValueError('full verification cannot reuse outer command results')
        by_name = {command['name']: command for command in commands}
        seen = set()
        for entry in reuse:
            if (not isinstance(entry, dict) or set(entry) != {'name', 'dependency_sha256', 'proof'}
                    or entry['name'] not in by_name or entry['name'] in seen):
                raise ValueError('invalid command reuse record')
            seen.add(entry['name'])
            command = by_name[entry['name']]
            validate_proof(entry['proof'], command_hash=command['command_sha256'],
                           dependency_hash=entry['dependency_sha256'], log_hash=command['log_sha256'])


def run(output: Path, *, full: bool = False, production_baseline: Path | None = None) -> int:
    reject_hosted_runner()
    if not clean_tree():
        raise SystemExit("local hospital tests require a clean tree before execution")
    require_frontend_dependencies()
    source_sha_start = git("rev-parse", "HEAD")
    definition_start = digest(MANIFEST)
    branch = git("branch", "--show-current")
    production_branch = branch.startswith("release/prod-")
    baseline = scope = None
    if production_baseline:
        if full or not production_branch:
            raise ValueError('--production-baseline requires a release/prod-* branch and no --full')
        baseline = json.loads(production_baseline.read_text())
        scope = production_focus(baseline, source_sha_start, definition_start)
    elif production_branch and not full:
        raise ValueError('Select --production-baseline for mapped changes or explicitly request --full')
    manifest = json.loads(MANIFEST.read_text())
    commands = manifest.get("commands")
    if manifest.get("version") != 1 or not isinstance(commands, list) or not commands:
        raise SystemExit("invalid local hospital test manifest")
    output.mkdir(parents=True, exist_ok=False)
    allowed = {
        'PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'HOME', 'TMPDIR', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
        'DOCKER_CONTEXT', 'DOCKER_BUILDKIT', 'SAWA_LOCAL_PG_BIN', 'PG_BIN', 'REFRESH_TEST_PG_BIN', 'PLAYWRIGHT_BROWSERS_PATH', 'ORT_DISABLE_TELEMETRY',
        'SAWA_LOCAL_RUN_ID', 'SAWA_LOCAL_EVIDENCE_DIR', 'SAWA_LOCAL_TEST_PUBLIC_KEY',
        'SAWA_LOCAL_TEST_BASELINE_RECEIPT', 'SAWA_LOCAL_TEST_IMAGE_BACKEND',
        'SAWA_LOCAL_TEST_IMAGE_AGENT_RUNTIME', 'SAWA_LOCAL_TEST_IMAGE_OCR_PIPELINE',
        'BUSINESS_OPTION', 'TQDM_DISABLE', 'NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED',
    }
    environment = {key: os.environ[key] for key in allowed if key in os.environ}
    environment.update(ORT_DISABLE_TELEMETRY="1", SAWA_LOCAL_RUN_ID=str(time.time_ns()),
                       SAWA_LOCAL_EVIDENCE_DIR=str(output.resolve()))
    (output / 'mode.json').write_text(json.dumps({'explicit_full': full, 'detached': not branch}))
    environment['PYTHONPATH'] = os.pathsep.join(str(ROOT / item) for item in ('backend', 'scripts', '.'))
    environment.setdefault('REFRESH_TEST_PG_BIN', environment.get('PG_BIN', '/usr/lib/postgresql/16/bin'))
    if scope is not None:
        environment['SAWA_LOCAL_RELEASE_FOCUS_BASE'] = scope['base_sha']
        (output / 'scope-baseline.json').write_text(json.dumps(scope, indent=2) + '\n')
    environment["SAWA_LOCAL_TEST_MODE"] = "full" if full or not branch else "focused"
    environment["SAWA_IMPACT_FULL"] = "1" if environment["SAWA_LOCAL_TEST_MODE"] == "full" else "0"
    evidence = CommandEvidence(ROOT, environment)
    full_cache = evidence.directory / "staging-full.json"
    plan = None
    prior_path = environment.get("SAWA_LOCAL_TEST_BASELINE_RECEIPT")
    if not production_branch and environment["SAWA_LOCAL_TEST_MODE"] == "focused":
        if prior_path:
            signed_prior = json.loads(Path(prior_path).read_text())
            plan = staging_test_plan(signed_prior, source_sha_start, definition_start)
        elif environment.get("SAWA_LOCAL_TEST_PUBLIC_KEY") and full_cache.is_file():
            try:
                signed_prior = json.loads(full_cache.read_text())
                plan = staging_test_plan(signed_prior, source_sha_start, definition_start)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
                # No trusted common baseline: retain the original command list.
                plan = None
        if plan:
            commands = [item for item in commands if item["name"] not in plan["omitted"]]
            (output / "staging-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            # Pin the same signed evidence for every child even if the caller rotates it.
            pinned = output / "staging-baseline.json"
            pinned.write_text(json.dumps(signed_prior))
            environment["SAWA_LOCAL_TEST_BASELINE_RECEIPT"] = str(pinned.resolve())
    records = []
    executed_commands = {}
    reused_commands = []
    new_baselines = []
    source_stable = True
    for index, item in enumerate(commands):
        name, command = item.get("name"), item.get("command")
        if not isinstance(name, str) or not isinstance(command, str):
            raise SystemExit("invalid local hospital test command")
        log = output / f"{index:02d}-{name}.log"
        started = time.monotonic()
        if command in executed_commands:
            previous_log, result, reuse = executed_commands[command]
            shutil.copyfile(previous_log, log)
            reused_in_batch = True
        else:
            contract_subset = bool(plan and plan.get("contract_modules") and command.endswith(" --contracts"))
            pg_subset = bool(plan and plan.get("pg_suites") and command == "python3 scripts/run_local_pg_batch.py")
            narrow = contract_subset or pg_subset
            reuse = evidence.reuse(command, log) if not narrow and environment['SAWA_LOCAL_TEST_MODE'] == 'focused' and scope is None else None
            if reuse is not None:
                result = subprocess.CompletedProcess(command, 0)
            else:
                child = environment.copy()
                if pg_subset:
                    child["SAWA_PG_SELECTED_SUITES"] = json.dumps(plan["pg_suites"])
                if contract_subset:
                    child["SAWA_CONTRACT_MODULES"] = json.dumps(plan["contract_modules"])
                if 'run_local_backend_tests.py' in command and 'SAWA_LOCAL_TEST_SIGNING_KEY' in os.environ:
                    child['SAWA_LOCAL_TEST_SIGNING_KEY'] = os.environ['SAWA_LOCAL_TEST_SIGNING_KEY']
                result = execute_command(name, command, log, child)
                if result.returncode == 0 and not narrow:
                    new_baselines.append((command, log))
            executed_commands[command] = (log, result, reuse)
            reused_in_batch = False
        if reuse is not None:
            reused_commands.append({'name': name, **reuse})
        with (output / "command-timings.jsonl").open("a") as stream:
            stream.write(json.dumps({"name": name, "seconds": round(time.monotonic() - started, 3),
                                     "shared_batch_result": reused_in_batch,
                                     "dependency_reused": reuse is not None,
                                     "exit_code": result.returncode}) + "\n")
        records.append({"name": name, "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
                        "log_sha256": digest(log), "exit_code": result.returncode})
        if (git("rev-parse", "HEAD") != source_sha_start
                or digest(MANIFEST) != definition_start or not clean_tree()):
            source_stable = False
            break
    source_sha_end = git("rev-parse", "HEAD")
    receipt = {"receipt_version": 1, "owner_attestation": "manual", "source_sha_start": source_sha_start,
               "source_sha_end": source_sha_end,
               "clean_before": True, "clean_after": clean_tree(), "definition_sha256": digest(MANIFEST),
               "commands": records}
    if (source_stable and source_sha_start == source_sha_end and definition_start == receipt['definition_sha256']
            and receipt['clean_after'] and len(records) == len(commands)):
        try:
            for command, log in new_baselines:
                evidence.save(command, source_sha_start, log, exit_code=0)
            evidence.persist()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            (output / 'command-cache-unavailable.json').write_text(json.dumps({'type': type(error).__name__}) + '\n')
    if (not source_stable or source_sha_start != source_sha_end or definition_start != digest(MANIFEST)
            or not receipt["clean_after"] or len(records) != len(commands)
            or any(record["exit_code"] != 0 for record in records)):
        (output / "failed-run.json").write_text(json.dumps(receipt, indent=2) + "\n")
        return 1
    if not plan:
        validate_receipt(receipt, source_sha_start, receipt["definition_sha256"])
    if any(item["name"] == "backend-tests" for item in commands):
        report_path = output / "backend-tests" / "selection.json"
        report = json.loads(report_path.read_text())
        if report["source_sha"] != source_sha_start or report["exitstatus"] != 0:
            raise ValueError("backend selection does not match successful source")
        planned, executed, completed = (report.get(key) for key in ('selected', 'executed', 'completed'))
        if (any(not isinstance(nodes, list) or any(not isinstance(node, str) for node in nodes)
                or len(nodes) != len(set(nodes)) for nodes in (planned, executed, completed))
                or set(planned) != set(executed) | set(report.get('skipped', [])) or set(planned) != set(completed)
                or report.get('failed') or report.get('not_started') or report.get('incomplete')):
            raise ValueError('backend selection contains unfinished test cases')
        if environment["SAWA_LOCAL_TEST_MODE"] == "full" and 'python3 scripts/run_local_pg_batch.py' in executed_commands:
            authority = json.loads((output / 'authority-ids.json').read_text())
            groups = {key: set(report[key]) for key in ('executed', 'reused', 'skipped', 'unrun')}
            if (sum(map(len, groups.values())) != len(set(planned) | set(report['reused']))
                    or set.union(*groups.values()) != set(planned) | set(report['reused'])):
                raise ValueError('Invalid backend outcome partition')
            covered = set(authority['passed'])
            if not covered <= groups['skipped'] | groups['executed']:
                raise ValueError('PG cases outside general collection')
            groups['skipped'] -= covered
            groups['executed'] |= covered
            (output / 'backend-tests' / 'combined.json').write_text(json.dumps({
                'counts': {key: len(ids) for key, ids in groups.items()},
                'ids': {key: sorted(ids) for key, ids in groups.items()},
                'legacy_executed': len(report['legacy_executed']),
            }, indent=2))
        receipt["receipt_version"] = 2
        receipt["backend_selection"] = {"source_sha": source_sha_start,
            "mode": environment["SAWA_LOCAL_TEST_MODE"], "executed": len(executed),
            "reused": len(report["reused"]), "report_sha256": digest(report_path)}
        if plan:
            receipt.update(receipt_version=14, baseline=signed_prior, staging_plan=plan)
        validate_receipt(receipt, source_sha_start, receipt["definition_sha256"])
    if reused_commands:
        receipt['receipt_version'] = 14 if plan else 3
        receipt['command_reuse'] = reused_commands
        validate_receipt(receipt, source_sha_start, receipt['definition_sha256'])
    if scope is not None:
        receipt = {'receipt_version': 13, 'baseline': baseline, 'scope': scope, 'focused_run': receipt}
        validate_receipt(receipt, source_sha_start, definition_start, require_full=True)
    signed = json.dumps(sign(receipt), indent=2) + "\n"
    (output / "receipt.json").write_text(signed)
    if full and not production_branch and receipt["receipt_version"] == 2:
        try:
            full_cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = full_cache.with_suffix("." + environment["SAWA_LOCAL_RUN_ID"] + ".tmp")
            temporary.write_text(signed)
            temporary.replace(full_cache)
        except OSError:
            print("Local full receipt cache unavailable", file=sys.stderr)
    return 0 if receipt["clean_after"] and len(records) == len(commands) and all(x["exit_code"] == 0 for x in records) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--validate", type=Path)
    parser.add_argument("--expected-source-sha")
    parser.add_argument("--expected-definition-sha256")
    parser.add_argument("--full", action="store_true", help="Execute every backend case instead of dependency-tracked selection")
    parser.add_argument("--production-baseline", type=Path, help="Use a signed direct full receipt for a reviewed production delta")
    parser.add_argument("--require-full", action="store_true")
    args = parser.parse_args()
    if args.validate:
        if not args.expected_source_sha or not args.expected_definition_sha256:
            parser.error("--validate requires expected source and definition hashes")
        validate_receipt(verify_signed(json.loads(args.validate.read_text())), args.expected_source_sha, args.expected_definition_sha256,
                         require_full=args.require_full)
        return 0
    if args.output is None:
        parser.error("--output is required when creating a receipt")
    return run(args.output, full=args.full, production_baseline=args.production_baseline)


if __name__ == "__main__":
    raise SystemExit(main())
