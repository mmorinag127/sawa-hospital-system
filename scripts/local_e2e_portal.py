"""Loopback-only portal for the isolated frontend build, using real session auth."""
import socket
import sys

import uvicorn
from fastapi import FastAPI
from sqlalchemy import text

from src.api import auth_config, portal
from src.db import session_scope
from src.services.portal_session_service import issue


def main():
    listener = socket.socket(fileno=int(sys.argv[1]))
    if listener.getsockname()[0] != "127.0.0.1":
        raise ValueError("Expected loopback listener")
    with session_scope() as session:
        session.execute(text(
            "INSERT INTO users(id,account,role,status,created_at) VALUES "
            "('operator','operator@example.invalid','operator','active',CURRENT_TIMESTAMP)"
        ))
        session.execute(text(
            "INSERT INTO user_system_access(user_id,system_key,enabled) VALUES ('operator','hospital',TRUE)"
        ))
        token, _, _ = issue(session, "operator", "local-e2e")
    app = FastAPI()
    app.include_router(portal.router)
    app.include_router(auth_config.router)
    print(token, flush=True)  # Private pipe to the Playwright launcher.
    uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[listener])


if __name__ == "__main__":
    main()
