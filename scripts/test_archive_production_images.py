import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive_production_images as target
import capture_production_archive_receipt as capture


class ProductionArchiveTests(unittest.TestCase):
    def test_capture_requires_the_exact_serving_set(self):
        expected = ["frontend", "backend", "ocr", "agent"]
        with patch.object(capture, "resolve_image_digest", side_effect=lambda item: item):
            result = capture.capture(expected, reversed(expected), run="12", attempt="1", sha="a" * 40)
            self.assertEqual(result["images"], sorted(expected))
            with self.assertRaisesRegex(ValueError, "differ"):
                capture.capture(expected, [*expected[:-1], "different"], run="12", attempt="1", sha="a" * 40)

    def test_archive_uses_only_the_named_release_attempt_artifact(self):
        def download(command, **kwargs):
            self.assertEqual(command[:4], ["gh", "run", "download", "12"])
            self.assertIn("production-image-archive-12-2", command)
            path = Path(command[-1]) / "production-image-archive.json"
            path.write_text(json.dumps(dict(schema=1, run="12", attempt=1, sha="a" * 40, images=[])))
        with patch.object(target.subprocess, "run", side_effect=download):
            with self.assertRaisesRegex(ValueError, "does not match"):
                target.deployed_image_receipt("12", 2, "a" * 40)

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
            target, "deployed_image_receipt",
        ) as receipt:
            with self.assertRaisesRegex(ValueError, "approved source SHA"):
                target.archive_release(123, Path("/unused"), expected_sha="a" * 40)
            receipt.assert_not_called()
