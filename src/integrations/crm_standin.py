"""Local stand-in for an external CRM, so the reference connector can be shown and tested without a vendor account.
A tiny REST API over SQLite with bearer-token auth (CRM_STANDIN_TOKEN). Not part of the product's data: the
product's database stays the source of truth; this plays the customer's CRM.

  uv run python -m integrations.crm_standin --port 8070
"""

import argparse
import json
import os
import sqlite3
import threading
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException

DB = Path(os.environ.get("CRM_STANDIN_DB", "data/crm_standin/crm.sqlite"))
ENTITIES = ("accounts", "contacts", "activities")


def create_app() -> FastAPI:
    DB.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    db = sqlite3.connect(DB, check_same_thread=False)
    db.execute("create table if not exists rec (entity text, id text, body text, primary key (entity, id))")
    token = os.environ.get("CRM_STANDIN_TOKEN", "")
    app = FastAPI(title="CRM stand-in")

    def auth(authorization: str = Header(default="")):
        if not token or authorization != f"Bearer {token}":
            raise HTTPException(401, "bad token")

    def check(entity):
        if entity not in ENTITIES:
            raise HTTPException(404, "unknown entity")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.put("/api/{entity}/{rid}", dependencies=[Depends(auth)])
    def upsert(entity: str, rid: str, body: dict):
        check(entity)
        with lock:
            db.execute("insert or replace into rec values (?,?,?)", (entity, rid, json.dumps(body)))
            db.commit()
        return {"id": rid, "entity": entity}

    @app.get("/api/{entity}", dependencies=[Depends(auth)])
    def list_(entity: str):
        check(entity)
        with lock:
            rows = db.execute("select id, body from rec where entity = ? order by id", (entity,)).fetchall()
        return {"items": [{"id": i, **json.loads(b)} for i, b in rows]}

    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8070)
    a = ap.parse_args()
    uvicorn.run(create_app(), host=a.host, port=a.port)


if __name__ == "__main__":
    main()
