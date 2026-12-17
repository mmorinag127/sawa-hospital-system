"""One immutable namespace per process, never selected by request input."""
import os

DIRECT_CLOUD = (os.environ.get("SAWA_ASSISTANT_MODE") == "direct"
                and os.environ.get("SAWA_AGENT_ENVIRONMENT") == "stg"
                and os.environ.get("SAWA_ASSISTANT_LEDGER") == "cloud-sql-direct")
SCHEMA = "sawa_agent_direct" if DIRECT_CLOUD else "sawa_agent_trial"
