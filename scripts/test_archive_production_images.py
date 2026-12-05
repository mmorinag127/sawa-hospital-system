import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive_production_images as target


class ProductionArchiveTests(unittest.TestCase):
    def test_corrupt_layer_with_same_size_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = b"config"
            blob = hashlib.sha256(data).hexdigest()
            (root / blob).write_bytes(data)
            manifest = json.dumps({
                "config": {"digest": "sha256:" + blob, "size": len(data)},
                "layers": [],
            }).encode()
            (root / "manifest.json").write_bytes(manifest)
            expected = hashlib.sha256(manifest).hexdigest()
            target.verify_image(root, expected)
            (root / blob).write_bytes(b"broken")
            with self.assertRaises(ValueError):
                target.verify_image(root, expected)

    def test_wrong_sha_never_dispatches(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            target.shutil, "which", return_value="/test/skopeo",
        ), patch.object(target.subprocess, "check_output", side_effect=["mmorinag127", "b" * 40]) as gh:
            with self.assertRaisesRegex(ValueError, "remote release branch"):
                target.dispatch_and_archive("release/prod-test", {
                    "production_confirmation": "DEPLOY_PRODUCTION",
                    "expected_source_sha": "a" * 40,
                    "local_test_receipt": "test",
                }, Path(directory) / "backup")
            self.assertEqual(gh.call_count, 2)
            self.assertTrue(all(call.args[0][:2] == ["gh", "api"] for call in gh.call_args_list))

    def test_successful_unrelated_release_never_archives(self):
        run = {
            "event": "workflow_dispatch",
            "path": ".github/workflows/deploy-prod.yml",
            "actor": {"login": "mmorinag127"},
            "triggering_actor": {"login": "mmorinag127"},
            "head_branch": "release/prod-test",
            "head_sha": "b" * 40,
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        with patch.object(target.subprocess, "check_output", return_value=json.dumps(run)), patch.object(
            target, "serving_images",
        ) as serving:
            with self.assertRaisesRegex(ValueError, "approved source SHA"):
                target.archive_release(123, Path("/unused"), expected_sha="a" * 40)
            serving.assert_not_called()
