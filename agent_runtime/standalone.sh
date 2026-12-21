#!/usr/bin/env bash
# Local-only isolated assistant. The existing Web proxy uses loopback:8128.
set -euo pipefail
cd "$(dirname "$0")/.."
mode=${1:?build, check or run}
revision=$(git rev-parse HEAD)
tag="sawa-trial-$revision"
domains=(hospital shift school-lunch)
if [[ "$mode" == build ]]; then
  for target in hospital-bundle shift-bundle school-lunch-bundle standalone; do
    git archive "$revision" | DOCKER_BUILDKIT=1 docker build --platform linux/amd64 \
      --build-arg BASE_IMAGE="${BASE_IMAGE:?verified backend base required}" \
      --build-arg SOURCE_REVISION="$revision" --target "$target" \
      -t "$tag:$target" -f agent_runtime/Dockerfile -
  done
  exit
fi
case "$mode" in
  check) args=(--network none -e SAWA_TRIAL_WEB_TOKEN=synthetic-image-smoke-token-not-a-credential-20261021
    -e SAWA_TRIAL_OPERATOR_ACCOUNT=build-smoke@example.invalid
    -e PORTAL_AUTH_ME_URL=https://worker-stg-avlnzjjrca-dt.a.run.app/portal/auth/me
    -e GEMINI_AGENT_MODEL=gemini-4-hydrogen -e PROCESS_GEMINI_MODEL=gemini-image-smoke)
    set -- /opt/agent/gateway/bin/python -m experiments.agent_assistant.check_packaged ;;
  run) args=(-p 127.0.0.1:8128:8128 --env-file "${TRIAL_ENV_FILE:?private trial environment required}" -e SAWA_ASSISTANT_MODE=packaged)
    set -- ;;
  *) exit 2 ;;
esac
donors=()
cleanup() {
  (( ${#donors[@]} )) || return 0
  for id in "${donors[@]}"; do docker rm -v "$id" >/dev/null; done
}
trap cleanup EXIT
for domain in "${domains[@]}"; do
  id=$(docker create --pull=never --platform linux/amd64 "$tag:$domain-bundle" /unused)
  donors+=("$id")
  args+=(--volumes-from "$id:ro")
done
docker run --pull=never --platform linux/amd64 --rm "${args[@]}" "$tag:standalone" "$@"
