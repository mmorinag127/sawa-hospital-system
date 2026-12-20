"""One immutable namespace per process, never selected by request input."""
import os

DIRECT_CLOUD = (os.environ.get("SAWA_ASSISTANT_MODE") == "direct"
                and os.environ.get("SAWA_AGENT_ENVIRONMENT") in {"stg", "prod"}
                and os.environ.get("SAWA_ASSISTANT_LEDGER") == "cloud-sql-direct")
SCHEMA = "sawa_agent_direct" if DIRECT_CLOUD else "sawa_agent_trial"
INITIAL_MONTHLY_CENTS = 300 if DIRECT_CLOUD and os.environ["SAWA_AGENT_ENVIRONMENT"] == "prod" else 0
