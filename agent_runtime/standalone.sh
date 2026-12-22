#!/usr/bin/env bash
# Local isolated assistant without business containers.
set -euo pipefail
cd "$(dirname "$0")/.."
revision=$(git rev-parse HEAD)
image="sawa-assistant:$revision"
case "${1:?build, check or run}" in
  build)
    git archive "$revision" agent_runtime/create-environment.sh agent_runtime/Dockerfile.direct \
      experiments/agent_assistant frontend/public/assistant-workflow.css scripts/verify_tls_trust.py |
      DOCKER_BUILDKIT=1 docker build --platform linux/amd64 \
        --build-arg BASE_IMAGE="${BASE_IMAGE:?verified backend base required}" \
        -t "$image" -f agent_runtime/Dockerfile.direct - ;;
  check)
    docker run --pull=never --platform linux/amd64 --network none --rm \
      --entrypoint /opt/agent/gateway/bin/python "$image" -c \
      'from experiments.agent_assistant import runtime, direct_api; from pathlib import Path; assert not Path("/opt/sawa-agent/native").exists()' ;;
  run)
    docker run --pull=never --platform linux/amd64 --rm -p 127.0.0.1:8128:8128 \
      --env-file "${TRIAL_ENV_FILE:?private trial environment required}" \
      --mount "type=bind,src=${TRIAL_STATE_DIR:?persistent state directory required},dst=/state" \
      -e SAWA_ASSISTANT_STATE_DIR=/state -e SAWA_ASSISTANT_MODE=direct "$image" ;;
  *) exit 2 ;;
esac
