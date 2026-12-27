from unittest.mock import Mock
import pytest
from experiments.agent_assistant import durable


def target(monkeypatch,environment):
    monkeypatch.setenv('DB_HOST',f'/cloudsql/sawahospitalsystem:asia-northeast2:orders-{environment}')
    monkeypatch.setenv('DB_NAME','orders')
    monkeypatch.setenv('DB_USER','orders_app')
    monkeypatch.setenv('DB_PASSWORD','synthetic-test-password')
    monkeypatch.setenv('PORTAL_AUTH_ME_URL',f'https://worker-{environment}-avlnzjjrca-dt.a.run.app/portal/auth/me')


@pytest.mark.parametrize('environment',['stg','prod'])
def test_exact_environment_pair_uses_only_its_existing_database(monkeypatch,tmp_path,environment):
    target(monkeypatch,environment)
    pool=Mock(return_value=Mock())
    store=Mock()
    monkeypatch.setattr(durable,'_PooledConnections',pool)
    monkeypatch.setattr(durable,'PostgresStore',store)
    assert durable.cloud_store(tmp_path) is store.return_value
    assert pool.call_args.kwargs['host'].endswith('orders-'+environment)
    assert pool.call_args.kwargs['dbname']=='orders'
    store.assert_called_once_with(tmp_path,pool.return_value)


@pytest.mark.parametrize('name,value',[
    ('DB_HOST','/cloudsql/other:asia-northeast2:orders-prod'),
    ('DB_HOST','localhost'),('DB_NAME','other'),('DB_USER','postgres'),
    ('PORTAL_AUTH_ME_URL','https://worker-stg-avlnzjjrca-dt.a.run.app/portal/auth/me'),
    ('PORTAL_AUTH_ME_URL','https://untrusted.invalid/portal/auth/me'),('DB_PASSWORD',''),
])
def test_wrong_or_cross_environment_target_rejected_before_connection(monkeypatch,tmp_path,name,value):
    target(monkeypatch,'prod')
    monkeypatch.setenv(name,value)
    pool=Mock()
    monkeypatch.setattr(durable,'_PooledConnections',pool)
    with pytest.raises(RuntimeError):durable.cloud_store(tmp_path)
    pool.assert_not_called()


@pytest.mark.parametrize("environment", ["stg", "prod"])
def test_direct_auth_does_not_use_worker(monkeypatch, tmp_path, environment):
    from experiments.agent_assistant import ledger_namespace, runtime
    target(monkeypatch, environment)
    other = "prod" if environment == "stg" else "stg"
    monkeypatch.setenv("SAWA_AGENT_ENVIRONMENT", environment)
    monkeypatch.setenv("SAWA_ASSISTANT_LEDGER", "cloud-sql-direct")
    monkeypatch.setenv("SAWA_ASSISTANT_MODE", "direct")
    from runpy import run_path
    config = run_path(ledger_namespace.__file__)
    assert config["DIRECT_CLOUD"] and config["SCHEMA"] == "sawa_agent_direct"
    for key in ("ENVIRONMENT", "DIRECT_CLOUD", "DIRECT_AUTH_URL"):
        monkeypatch.setattr(ledger_namespace, key, config[key])
    monkeypatch.setenv("SAWA_ASSISTANT_MODE", "direct")
    monkeypatch.setenv("SAWA_TRIAL_WEB_TOKEN", "x" * 40)
    monkeypatch.setenv("SAWA_TRIAL_OPERATOR_ACCOUNT", "fixture@example.invalid")
    for domain, service in (("HOSPITAL", "worker"), ("SHIFT", "shift-api"), ("SCHOOL_LUNCH", "price-api")):
        monkeypatch.setenv("SAWA_ASSISTANT_" + domain + "_URL", f"https://{service}-{environment}-avlnzjjrca-dt.a.run.app")
    pool = Mock()
    monkeypatch.setattr(durable, "_PooledConnections", pool)
    monkeypatch.setattr(durable, "PostgresStore", Mock())
    for host in (f"worker-{environment}", f"portal-auth-{other}"):
        monkeypatch.setenv("PORTAL_AUTH_ME_URL", f"https://{host}-avlnzjjrca-dt.a.run.app/portal/auth/me")
        with pytest.raises(RuntimeError):
            runtime.configuration(tmp_path)
        with pytest.raises(RuntimeError):
            durable.cloud_store(tmp_path, direct=True)
    pool.assert_not_called()
    url = f"https://portal-auth-{environment}-avlnzjjrca-dt.a.run.app/portal/auth/me"
    monkeypatch.setenv("PORTAL_AUTH_ME_URL", url)
    assert runtime.configuration(tmp_path)["portal_auth_url"] == url
    monkeypatch.setenv("DB_HOST", f"/cloudsql/sawahospitalsystem:asia-northeast2:orders-{other}")
    with pytest.raises(RuntimeError):
        durable.cloud_store(tmp_path, direct=True)
    pool.assert_not_called()
    monkeypatch.setenv("DB_HOST", f"/cloudsql/sawahospitalsystem:asia-northeast2:orders-{environment}")
    durable.cloud_store(tmp_path, direct=True)
    pool.assert_called_once()
