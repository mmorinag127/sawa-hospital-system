from copy import deepcopy
import unittest

from registry_image_digest import PREFIX
from verify_rebuilt_rollback_candidate import candidate_containers


class RebuiltCandidateSpecTests(unittest.TestCase):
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
