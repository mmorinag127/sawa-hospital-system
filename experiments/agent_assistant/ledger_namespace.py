"""One immutable namespace per process, never selected by request input."""
import os

ENVIRONMENT = os.environ.get("SAWA_AGENT_ENVIRONMENT")
DIRECT_CLOUD = (os.environ.get("SAWA_ASSISTANT_MODE") == "direct"
                and ENVIRONMENT in {"stg", "prod"}
                and os.environ.get("SAWA_ASSISTANT_LEDGER") == "cloud-sql-direct")
SCHEMA = "sawa_agent_direct" if DIRECT_CLOUD else "sawa_agent_trial"

DIRECT_AUTH_URL = f"https://portal-auth-{ENVIRONMENT}-avlnzjjrca-dt.a.run.app/portal/auth/me" if DIRECT_CLOUD else None
