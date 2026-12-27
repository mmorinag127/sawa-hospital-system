"""Offline rendering only, using synthetic Cloud Run descriptors."""
from copy import deepcopy

import pytest

from configure_private_agent import independent_services


def test_private_agent_requires_explicit_matching_invoker_and_preserves_sources():
    worker = "https://worker-stg-avlnzjjrca-dt.a.run.app"
    target = worker.replace("worker-", "agent-")
    front = {"name": "web", "env": [{"name": "API_PROXY_TARGET", "value": worker}]}
    sidecar = {"name": "agent-runtime", "image": "agent@sha256:" + "1" * 64}
    web = {"metadata": {"name": "order-web-stg", "namespace": "fixture"},
           "spec": {"template": {"metadata": {"annotations": {}},
                                 "spec": {"serviceAccountName": "test", "containers": [front]}}}}
    agent = deepcopy(web)
    agent["metadata"]["name"] = "agent-stg"
    agent["status"] = {"url": target}
    db = "sawahospitalsystem:asia-northeast2:orders-stg"
    agent["spec"]["template"]["metadata"]["annotations"]["run.googleapis.com/cloudsql-instances"] = db
    sidecar["env"] = [{"name": "DB_HOST", "value": "/cloudsql/" + db},
                      {"name": "SAWA_ASSISTANT_MODE", "value": "direct"},
                      {"name": "SAWA_ASSISTANT_HOSPITAL_URL", "value": worker}]
    agent["spec"]["template"]["spec"]["containers"] = [{"name": "agent-runtime"}]
    policy = {"bindings": [{"role": "roles/run.invoker", "members": ["serviceAccount:test"]}]}
    for members in ([], ["allUsers"], ["serviceAccount:other"], ["serviceAccount:test", "allAuthenticatedUsers"]):
        with pytest.raises(ValueError, match="private invocation"):
            independent_services(web, agent, {"bindings": [{"role": "roles/run.invoker", "members": members}]}, sidecar)
    new_web, new_agent = independent_services(web, agent, policy, sidecar)
    web_container, = new_web["spec"]["template"]["spec"]["containers"]
    env = {item["name"]: item["value"] for item in web_container["env"]}
    assert env == {"API_PROXY_TARGET": worker}
    assert new_agent["spec"]["template"]["spec"]["containers"] == [{**sidecar, "ports": [{"containerPort": 8128}]}]
    assert len(web["spec"]["template"]["spec"]["containers"]) == 1
    assert "status" in agent and "status" not in new_agent
    agent["status"]["url"] = target.replace("-stg", "-prod")
    with pytest.raises(ValueError, match="unverified agent"):
        independent_services(web, agent, policy, sidecar)


@pytest.mark.parametrize("failure", ["agent", "web"])
def test_staging_reverts_new_agent_on_partial_replace(monkeypatch, failure):
    import configure_private_agent as release
    from pathlib import Path

    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    for name in ("IMAGE", "SAWA_AGENT_RUNTIME_IMAGE", "PORTAL_PUBLIC_ORIGIN", "ORDER_SOURCE_SHA"):
        monkeypatch.setenv(name, "candidate")
    monkeypatch.setattr(release, "require_context", lambda env: "stg")
    monkeypatch.setattr(release, "policy", lambda env: {})
    web = {"metadata": {"resourceVersion": "1"}, "spec": {"template": {"metadata": {}, "spec": {"containers": [{"image": "candidate"}]}}}}
    agent = {"metadata": {"resourceVersion": "1"},
             "spec": {"template": {"metadata": {}, "spec": {"containers": [{"image": "candidate"}]}}}}
    monkeypatch.setattr(release, "configure", lambda *args, **kwargs: (web, agent))
    replaced, restored = [], []

    def describe(name):
        role = name.removesuffix("-stg").removeprefix("order-")
        changed = role in replaced and not any(args[4] == name for args in restored)
        revision = name + ("-new" if changed else "-old")
        return dict(agent if role == "agent" else web, status={"latestReadyRevisionName": revision, "latestCreatedRevisionName": revision,
                                   "traffic": [{"revisionName": revision, "percent": 100}]})

    def replace(document):
        replaced.append("agent" if document is agent else "web")
        if replaced[-1] == failure:
            raise RuntimeError("lost response")

    monkeypatch.setattr(release, "service", describe)
    monkeypatch.setattr(release, "replace", replace)
    monkeypatch.setattr(release.subprocess, "run", lambda args, check: restored.append(args))
    with pytest.raises(RuntimeError, match="lost response"):
        release.main()
    assert replaced == (["agent"] if failure == "agent" else ["agent", "web"])
    assert [args[4:6] for args in restored] == [
        [name, "--to-revisions=" + name + "-old=100"] for name in
        ("order-web-stg" if role == "web" else "agent-stg" for role in reversed(replaced))
    ]
