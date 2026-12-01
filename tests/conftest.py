"""pytest 夹具：gc-f03 事故「时段P-1400闸开仍跑正式出清」。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gc_f03_common import load_incident


@pytest.fixture()
def incident_env(tmp_path, monkeypatch):
    """空库 + 种子数据；返回 client / 双席 headers / incident / db_path / exec_sql。"""
    from types import SimpleNamespace

    db_path = tmp_path / "t.db"
    monkeypatch.setattr("db.DB_PATH", db_path)
    import db

    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO users(username,password_sha,role,display_name) VALUES (?,?,?,?)",
            ("dispatcher2", db.sha_password("grid123"), "dispatcher", "出清调度二席"),
        )
        conn.commit()

    from app import app

    c = TestClient(app)

    def headers_for(username: str) -> dict:
        tok = c.post("/api/login", json={"username": username, "password": "grid123"}).json()["token"]
        return {"Authorization": "Bearer " + tok}

    def exec_sql(sql: str) -> None:
        with db.connect() as conn:
            conn.executescript(sql)
            conn.commit()

    return SimpleNamespace(
        client=c,
        headers=headers_for("dispatcher"),
        headers2=headers_for("dispatcher2"),
        incident=load_incident(),
        db_path=db_path,
        exec_sql=exec_sql,
    )
