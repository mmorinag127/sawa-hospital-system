#!/usr/bin/env bash
# Build a hospital-only API and exercise its real startup on a disposable DB.
set -euo pipefail
cd "$(dirname "$0")/.."
revision=$(git rev-parse HEAD)
image="sawa-hospital-local:$revision"
git archive "$revision" agent_runtime/Dockerfile agent_runtime/create-environment.sh backend ocr_pipeline scripts/verify_tls_trust.py |
  DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --target hospital-api \
    --build-arg BASE_IMAGE="${BASE_IMAGE:?verified backend base required}" \
    --build-arg SOURCE_REVISION="$revision" -t "$image" -f agent_runtime/Dockerfile -
docker run --rm -i --platform linux/amd64 --network none \
  -v "$PWD/agent_runtime/baselines/hospital:/fixtures:ro" \
  -e ALEMBIC_DB_URI=sqlite:////tmp/hospital.sqlite3 \
  -e FACILITY_MASTER_PATH=/tmp/facility-master.json \
  --entrypoint python "$image" - <<'PY'
from pathlib import Path
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request

for path in ("/opt/agent", "/opt/sawa-agent", "/app/experiments"):
    if Path(path).exists():
        raise RuntimeError(f"unexpected runtime dependency {path}")
shutil.copyfile("/fixtures/database.sqlite3", "/tmp/hospital.sqlite3")
shutil.copyfile("/fixtures/facility-master.json", "/tmp/facility-master.json")
subprocess.run(["python", "-m", "alembic", "upgrade", "head"], check=True)
server = subprocess.Popen(["python", "-m", "uvicorn", "src.http_entrypoint:app",
                           "--host", "127.0.0.1", "--port", "8080", "--ws", "none"])
try:
    deadline = time.monotonic() + 120
    while server.poll() is None and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=10) as response:
                if json.load(response) != {"status": "ok"}:
                    raise RuntimeError("invalid health response")
            break
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            time.sleep(.25)
    else:
        raise RuntimeError("hospital startup failed")
    try:
        urllib.request.urlopen("http://127.0.0.1:8080/orders", timeout=10)
    except urllib.error.HTTPError as exc:
        if exc.code not in (401, 403):
            raise
    else:
        raise RuntimeError("unauthenticated order access")
    print("Hospital API: isolated startup, health and denied anonymous order access passed")
finally:
    server.terminate()
    server.wait(timeout=20)
PY
