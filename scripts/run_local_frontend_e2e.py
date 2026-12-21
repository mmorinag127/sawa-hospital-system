"""Run E2E against an isolated source copy; Next must not edit the checkout."""
from contextlib import contextmanager
import select
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

from local_hospital_test_runner import ROOT, clean_tree, frontend_scope, git, reject_hosted_runner


def copy_dependencies(source, target):
    source = source.resolve(strict=True)
    command = (['cp', '-cR', str(source), str(target)] if sys.platform == 'darwin' else
               ['cp', '--reflink=auto', '-a', str(source), str(target)] if sys.platform.startswith('linux') else None)
    if command is not None:
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if result.returncode == 0:
                return
        except OSError:
            pass
        if target.exists():
            shutil.rmtree(target)
    shutil.copytree(source, target, symlinks=True)


def main():
    reject_hosted_runner()
    if not clean_tree():
        raise ValueError("E2E requires a fixed clean source checkout")
    source = git("rev-parse", "HEAD")
    modules = frontend_scope('e2e')
    base = os.environ.get("SAWA_LOCAL_EVIDENCE_DIR")
    evidence = Path(base if base else tempfile.mkdtemp(prefix="sawa-local-e2e-")) / "frontend-e2e"
    evidence.mkdir(exist_ok=False)
    failed = 0
    for target, flag in (("stg", "true"), ("default", "false")):
        status = run_variant(evidence if target == "stg" else evidence / target, source, modules, target, flag)
        failed = failed or status
    return failed


@contextmanager
def portal(env):
    with tempfile.TemporaryDirectory(prefix="hospital-portal-") as temp:
        uri = f"sqlite:///{temp}/portal.sqlite"
        backend = ROOT / "backend"
        child = {**env, "ALEMBIC_DB_URI": uri, "AUTH_DISABLED": "false", "AUTH_PROVIDER": "local",
                 "PYTHONPATH": str(backend), "PORTAL_SESSION_ABSOLUTE_SECONDS": "14400",
                 "PORTAL_SESSION_IDLE_SECONDS": "14400", "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       cwd=backend, env=child, check=True)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            env["API_PROXY_TARGET"] = f"http://127.0.0.1:{listener.getsockname()[1]}"
            fd = listener.fileno()
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts/local_e2e_portal.py"), str(fd)],
                cwd=backend, env=child, pass_fds=(fd,), stdout=subprocess.PIPE, text=True)
            try:
                if not select.select([process.stdout], [], [], 60)[0]:
                    raise TimeoutError("Portal setup timed out")
                token = process.stdout.readline().strip()
                if not token.startswith("ps_"):
                    raise RuntimeError("Portal session creation failed")
                yield token
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def require_internal_rewrites(workspace):
    manifest = json.loads((workspace / ".next/routes-manifest.json").read_text())
    rewrites = manifest["rewrites"]
    groups = rewrites.values() if isinstance(rewrites, dict) else [rewrites]
    for group in groups:
        for rule in group:
            destination = rule["destination"]
            if not destination.startswith("/") or destination.startswith("//") or chr(92) in destination:
                raise ValueError("E2E build contains an external rewrite")


def run_variant(evidence, source, modules, target, flag):
    workspace = evidence / "source/frontend"
    workspace.mkdir(parents=True, exist_ok=False)
    tracked = subprocess.check_output([
        "git", "ls-files", "-z", "--", "frontend",
    ], cwd=ROOT).decode().split("\0")
    hashes = {}
    for name in filter(None, tracked):
        # Match Next's dotenv lookup. Tracked production defaults include a live upstream.
        if Path(name).parent == Path("frontend") and Path(name).name.split(".")[:2] == ["", "env"]:
            continue
        original = ROOT / name
        copied = workspace / original.relative_to(ROOT / "frontend")
        if original.is_symlink() or not original.is_file():
            raise ValueError("E2E requires ordinary tracked source files: " + name)
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, copied)
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        if hashlib.sha256(copied.read_bytes()).hexdigest() != digest:
            raise ValueError("E2E source copy differs: " + name)
        hashes[name] = digest
    # Independent installed files keep Next's generated changes out of the source.
    copy_dependencies(ROOT / "frontend/node_modules", workspace / "node_modules")
    for installed in (workspace / "node_modules").rglob("*"):
        if installed.is_symlink() and workspace not in installed.resolve(strict=True).parents:
            raise ValueError("E2E dependency link escapes its isolated copy")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if key in {
        "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "NODE_OPTIONS", "PLAYWRIGHT_BROWSERS_PATH", "NO_COLOR", "FORCE_COLOR",
    }}
    env.update({"E2E_BASE_URL": f"http://127.0.0.1:{port}",
                "NEXT_PUBLIC_API_BASE_URL": "/api/hospital",
                "NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED": flag, "E2E_BUILD_TARGET": target,
                "NEXT_PUBLIC_GIT_SHA": source, "NEXT_TELEMETRY_DISABLED": "1",
                "PORTAL_PUBLIC_ORIGIN": f"https://127.0.0.1:{port}", "NODE_ENV": "production"})
    with portal(env) as token:
        # Resolve the upstream at Next startup, never bake a test server into rewrites.
        build_env = {k: v for k, v in env.items() if k != "API_PROXY_TARGET"}
        subprocess.run(["npm", "run", "build"], cwd=workspace, env=build_env, check=True)
        require_internal_rewrites(workspace)
        build_id = (workspace / ".next/BUILD_ID").read_text().strip()
        if not build_id:
            raise ValueError("Missing Next build ID")
        env["E2E_BUILD_ID"] = build_id
        config = workspace / "playwright.production.cjs"
        config.write_text(
            'const config = require("./playwright.config.js");\n'
            'config.webServer.command = "node node_modules/next/dist/bin/next start -H 127.0.0.1 -p '
            + str(port) + '";\nmodule.exports = config;\n')
        return run_browser(evidence, workspace, source, modules, hashes, env, token, build_id)


def run_browser(evidence, workspace, source, modules, hashes, env, token, build_id):
    if modules:
        modules = sorted(set(modules) | {"tests/e2e/admin_users.spec.ts"})
    (evidence / "source.json").write_text(json.dumps({
        "build_id": build_id, "target": env["E2E_BUILD_TARGET"],
        "NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED": env["NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED"],
        "source_sha": source, "files": hashes, "base_url": env["E2E_BASE_URL"],
        "workspace": str(workspace), 'modules': modules,
        'outside_scope': 'Other E2E specs not run or claimed as passed/reused' if modules else None,
    }, indent=2))
    stream = "tests/e2e/api_proxy_stream.spec.ts"
    regular = [name for name in modules or [] if name != stream]
    if not modules:
        regular = ["--grep-invert", "api_proxy_stream[.]spec[.]ts"]
    command = ["node", "node_modules/@playwright/test/cli.js", "test", "--config=playwright.production.cjs"]
    options = [*sys.argv[1:], "--workers=1"]
    result = subprocess.run(command + regular + options, cwd=workspace,
                            env={**env, "E2E_OPERATOR_SESSION": token})
    status = result.returncode
    if not modules or stream in modules:
        # The stream spec owns its upstream. Never give it a portal session.
        transfer = subprocess.run(command + [stream] + options, cwd=workspace,
                                  env={**env, "API_PROXY_TARGET": "http://127.0.0.1:39091"})
        status = status or transfer.returncode
    if not clean_tree() or git("rev-parse", "HEAD") != source:
        raise ValueError("E2E changed its fixed source checkout")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
