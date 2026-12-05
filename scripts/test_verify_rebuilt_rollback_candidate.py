from copy import deepcopy
import unittest

from registry_image_digest import PREFIX
from verify_rebuilt_rollback_candidate import candidate_containers, candidate_service_spec


class RebuiltCandidateSpecTests(unittest.TestCase):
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
        result = candidate_containers("web-prod", revision, images)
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
        with self.assertRaisesRegex(ValueError, "agent container identity"):
            candidate_containers("web-prod", revision, {"frontend": "unused"})
