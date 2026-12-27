from copy import deepcopy
import unittest
from unittest.mock import patch

from registry_image_digest import PREFIX
import verify_rebuilt_rollback_candidate as verifier
from verify_rebuilt_rollback_candidate import candidate_containers, candidate_service_spec


class RebuiltCandidateSpecTests(unittest.TestCase):
    def test_recovery_record_must_match_signed_originals_before_cloud_access(self):
        originals = {name: {"revision": name + "-old", "uid": "original", "images": ["original-image"]}
                     for name in verifier.SERVICES}
        payload = {
            "kind": "isolated-rebuilt-candidate-evidence-v1",
            "source_revision": "a" * 40,
            "migration_source_sha256": "migration",
            "snapshot_sha256": "dump",
            "observations": dict.fromkeys(verifier.OBSERVATIONS, "a" * 64),
            "originals": originals,
        }
        recorded = deepcopy(originals)
        recorded["worker-prod"]["uid"] = "different"
        with patch.object(verifier, "verify_signed", side_effect=[payload, {"dump_sha256": "dump"}]), patch.object(
            verifier, "migration_source_digest", return_value="migration",
        ), patch.object(verifier, "require_database_restore_rehearsal"), patch.object(verifier, "cloud") as cloud:
            with self.assertRaisesRegex(ValueError, "originals do not match"):
                verifier.verify_candidate({}, recorded_originals=recorded)
            cloud.assert_not_called()

    def test_candidate_service_keeps_all_original_traffic(self):
        target = "worker-prod"
        old = target + "-original"
        container = {"image": PREFIX + "backend:old", "env": [{"name": "MODE", "value": "prod"}]}
        metadata = {"name": old, "annotations": {"run.googleapis.com/cloudsql-instances": "test"}}
        revision = {"metadata": metadata, "spec": {"containers": [dict(container, name="placeholder")]}}
        live = [{"revisionName": old, "percent": 100}]
        service = {
            "metadata": {"name": target},
            "spec": {"template": {"metadata": deepcopy(metadata), "spec": {"containers": [container]}}},
            "status": {"latestReadyRevisionName": old, "traffic": live},
        }
        original = deepcopy(service)
        candidate = PREFIX + "backend@sha256:" + "a" * 64
        result = candidate_service_spec(service, revision, {"backend": candidate}, target + "-new")
        self.assertEqual(result["traffic"], live)
        self.assertEqual(result["template"]["spec"]["containers"], [dict(container, image=candidate)])
        self.assertEqual(service, original)
        service["status"]["traffic"].append({"tag": "something", "revisionName": old, "percent": 0})
        with self.assertRaisesRegex(ValueError, "original traffic"):
            candidate_service_spec(service, revision, {"backend": candidate}, target + "-new")

    def test_replacement_changes_only_images(self):
        revision = {"spec": {"containers": [
            {"name": "portal", "image": PREFIX + "frontend:old", "ports": [{"containerPort": 8080}],
             "env": [{"name": "CONFIG", "valueFrom": {"secretKeyRef": {"name": "settings", "key": "1"}}}]},
            {"name": "agent-runtime", "image": PREFIX + "agent-runtime:old", "startupProbe": {"periodSeconds": 5}},
        ]}}
        original = deepcopy(revision)
        images = {role: PREFIX + role + "@sha256:" + "a" * 64 for role in ("frontend", "agent-runtime")}
        result = [candidate_containers(service, {"spec": {"containers": [container]}}, images)[0]
                  for service, container in zip(("web-prod", "agent-prod"), revision["spec"]["containers"], strict=True)]
        self.assertEqual(revision, original)
        for new, old in zip(result, original["spec"]["containers"], strict=True):
            self.assertEqual(new["image"], images["agent-runtime" if old["name"] == "agent-runtime" else "frontend"])
            self.assertEqual({k: v for k, v in new.items() if k != "image"},
                             {k: v for k, v in old.items() if k != "image"})

    def test_unexpected_sidecar_is_rejected(self):
        revision = {"spec": {"containers": [
            {"name": "portal", "image": PREFIX + "frontend:old"},
            {"name": "unrecognized", "image": PREFIX + "agent-runtime:old"},
        ]}}
        with self.assertRaisesRegex(ValueError, "unexpected original container count"):
            candidate_containers("web-prod", revision, {"frontend": "unused"})
