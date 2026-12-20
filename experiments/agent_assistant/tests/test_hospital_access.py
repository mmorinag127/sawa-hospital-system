import httpx
from fastapi.testclient import TestClient
from experiments.agent_assistant.app import create_app
from experiments.agent_assistant.tests.test_trial import prepared


def test_hospital_access(tmp_path, monkeypatch):
    monkeypatch.setenv("SAWA_TRIAL_OPERATOR_ACCOUNT", "operator")
    _, sandbox, _, _ = prepared(tmp_path)
    app = create_app({"domains": sandbox.configs, "portal_auth_url": "https://portal.invalid/me"}, tmp_path/"app")
    async def identity(self, url, headers):
        user = headers["Authorization"].split()[-1]
        return httpx.Response(200, json={"account":user, "systems":["shift" if user=="shift" else "hospital"]})
    monkeypatch.setattr(httpx.AsyncClient, "get", identity)
    store = app.state.store
    store.set_budget(100)
    run, _ = store.create("alice", "alice-request", "fax", ["hospital"], 10, task_id="hospital_pending_faxes")
    store.update(run["id"], status="completed")
    with TestClient(app) as web:
        web.headers["x-trial-token"] = app.state.token
        web.headers["authorization"] = "Bearer shift"
        assert web.get("/hospital-user/tasks").status_code == 403
        web.headers["authorization"] = "Bearer alice"
        assert [t["id"] for t in web.get("/hospital-user/tasks").json()] == ["hospital_pending_faxes"]
        path = "/hospital-user/runs/" + run["id"]
        assert web.get(path).status_code == 200
        assert web.post(path+"/trial-menu-amount", json={}).status_code == 403
        assert web.put("/hospital-user/budget", json={"monthly_cents":300}).status_code == 403
        web.headers["authorization"] = "Bearer bob"
        assert web.get(path).status_code == 404
        assert web.post(path+"/stop").status_code == 404
        assert run["id"] not in web.get("/hospital-user/run-history").text
        assert store.get(run["id"])["status"] == "completed"
