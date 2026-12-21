"""Offline rendering only, using synthetic Cloud Run descriptors."""
from copy import deepcopy

import pytest

from configure_agent_sidecar import independent_services


def test_private_agent_requires_explicit_matching_invoker_and_preserves_sources():
    worker = "https://worker-stg-avlnzjjrca-dt.a.run.app"
    target = worker.replace("worker-", "agent-")
    front = {"name": "web", "env": [{"name": "API_PROXY_TARGET", "value": worker}]}
    sidecar = {"name": "agent-runtime", "image": "agent@sha256:" + "1" * 64}
    web = {"metadata": {"name": "web-stg", "namespace": "fixture"},
           "spec": {"template": {"metadata": {"annotations": {}},
                                 "spec": {"serviceAccountName": "test", "containers": [front, sidecar]}}}}
    agent = deepcopy(web)
    agent["metadata"]["name"] = "agent-stg"
    agent["status"] = {"url": target}
    agent["spec"]["template"]["spec"]["containers"] = [{"name": "agent-runtime"}]
    policy = {"bindings": [{"role": "roles/run.invoker", "members": ["serviceAccount:test"]}]}
    for members in ([], ["allUsers"], ["serviceAccount:other"], ["serviceAccount:test", "allAuthenticatedUsers"]):
        with pytest.raises(ValueError, match="private invocation"):
            independent_services(web, agent, {"bindings": [{"role": "roles/run.invoker", "members": members}]})
    new_web, new_agent = independent_services(web, agent, policy)
    web_container, = new_web["spec"]["template"]["spec"]["containers"]
    env = {item["name"]: item["value"] for item in web_container["env"]}
    assert env["SAWA_ASSISTANT_TRIAL_URL"] == target and env["SAWA_ASSISTANT_IAM"] == "1"
    assert new_agent["spec"]["template"]["spec"]["containers"] == [{**sidecar, "ports": [{"containerPort": 8128}]}]
    assert len(web["spec"]["template"]["spec"]["containers"]) == 2
    assert "status" in agent and "status" not in new_agent
    agent["status"]["url"] = target.replace("-stg", "-prod")
    with pytest.raises(ValueError, match="unverified agent"):
        independent_services(web, agent, policy)
