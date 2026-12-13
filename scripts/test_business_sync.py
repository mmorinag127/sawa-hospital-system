"""Exercise the actual request step with a synthetic clock and API."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/staging-copy.yml"


class BusinessSyncTest(unittest.TestCase):
    def run_step(self, cron, phase="succeeded", active=True, operation="", configured=True):
        job = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["copy"]
        with tempfile.TemporaryDirectory() as folder:
            calls = Path(folder, "calls")
            mock = """
            curl() {
              if [[ "$*" == *oidc* ]]; then echo '{"value":"synthetic"}'
              elif [[ "$*" == *--data* ]]; then
                echo "$*" >>"$CALLS"
                jq -nc --arg id "$id" '{id:$id,phase:"queued"}'
              else
                expected=$(printf 'scheduled-%s' "$(TZ=Asia/Tokyo date +%F)" | sha256sum | cut -c1-32)
                jq -nc --arg id "$expected" --arg phase "$PHASE" --argjson active "$ACTIVE" --argjson configured "$CONFIGURED" \
                  '{configured:$configured,refresh_components:["order","shift"],job:{id:$id,phase:$phase,retention_complete:true},active_dataset:(if $active then "replay-auto-"+$id else "previous" end)}'
              fi
            }
            """
            result = subprocess.run(["bash", "-c", mock + job["steps"][0]["run"]], capture_output=True,
                env=dict(os.environ, CRON=cron, GITHUB_EVENT_NAME="schedule" if cron else "workflow_dispatch",
                         OPERATION=operation, GITHUB_RUN_ID="123", CALLS=str(calls), PHASE=phase,
                         ACTIVE=json.dumps(active), CONFIGURED=json.dumps(configured),
                         ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture", ACTIONS_ID_TOKEN_REQUEST_URL="https://oidc.invalid/?test"))
            return result.returncode, calls.read_text().count("--data") if calls.exists() else 0

    def test_start_and_later_publication(self):
        self.assertIn("--task-timeout=14400s", WORKFLOW.with_name("deploy-stg.yml").read_text())
        self.assertEqual(self.run_step("30 19 * * 0"), (2, 0))
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual([s["cron"] for s in workflow["on"]["schedule"]], ["0 17 * * 0", "30 21 * * 0"])
        self.assertIn("vars.STG_BUSINESS_SYNC == 'weekly'", workflow["jobs"]["copy"]["if"])
        self.assertEqual(self.run_step("0 17 * * 0"), (0, 1))
        self.assertEqual(self.run_step("30 21 * * 0"), (0, 0))
        self.assertEqual(self.run_step("0 17 * * *"), (2, 0))
        self.assertEqual(self.run_step("", operation="status"), (0, 0))
        self.assertEqual(self.run_step("", operation="start"), (0, 1))

    def test_unpublished_or_disabled_is_not_success(self):
        for phase in ("queued", "failed", "copying_database"):
            self.assertEqual(self.run_step("30 21 * * 0", phase), (1, 0))
        self.assertEqual(self.run_step("30 21 * * 0", active=False), (1, 0))
        self.assertNotEqual(self.run_step("0 17 * * 0", configured=False)[0], 0)
        self.assertEqual(self.run_step("other"), (2, 0))
