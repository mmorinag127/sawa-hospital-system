"""Entry point for the exclusive staging snapshot job."""
from src.services.staging_copy_refresh_service import run_queued_job


if __name__ == "__main__":
    raise SystemExit(run_queued_job())
