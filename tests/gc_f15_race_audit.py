"""gridclear-15 争用册：抢「审计结算卡位」，败方只记痕，正式结算禁写。

失败测盯「双路抢卡位双成」：两条并发或顺序的正式结算路由都落 formal 行即红。
并发压力经 scripts/race_gc_f15_audit_pay.py 压结算写口，压迫目标 >110。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db
from app import app

ROOT = Path(__file__).resolve().parents[1]
CONTENTION_KEY = "审计结算卡位"


def _load_pressure_script():
    path = ROOT / "scripts" / "race_gc_f15_audit_pay.py"
    spec = importlib.util.spec_from_file_location("race_gc_f15_audit_pay", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO users(username,password_sha,role,display_name)
               VALUES (?,?,?,?)""",
            ("dispatcher_b", db.sha_password("grid456"), "dispatcher", "副调度席"),
        )
        conn.commit()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _prepare_sealed(c: TestClient, h: dict) -> tuple[int, int]:
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    ).json()
    assert c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code == 200
    return pid, run["snapshot_id"]


def _formal_rows(period_id: int) -> list[dict]:
    return _rows_kind(period_id, "formal")


def _rows_kind(period_id: int, kind: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM settlement_entries
               WHERE entry_kind=? AND period_id=?""",
            (kind, period_id),
        ).fetchall()
    return [dict(r) for r in rows]


def _audit_rows(action: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action=? ORDER BY id", (action,)
        ).fetchall()
    return [dict(r) for r in rows]


def _post_formal(client: TestClient, headers: dict, pid: int, operator: str):
    return client.post(
        "/api/settlements/post_formal",
        headers=headers,
        json={"period_id": pid, "operator": operator, "lock_key": CONTENTION_KEY},
    )


def _key(pid: int) -> str:
    return f"{CONTENTION_KEY}:period:{pid}"


# --------------------------------------------------------------- 顺序双路防守
def test_gc_f15_race_second_route_loses_with_trace_only():
    c = TestClient(app)
    ha = _auth(c, "dispatcher", "grid123")
    hb = _auth(c, "dispatcher_b", "grid456")
    pid, _ = _prepare_sealed(c, ha)

    first = _post_formal(c, ha, pid, "dispatcher")
    assert first.status_code == 200
    inserted = first.json()["inserted"]
    assert len(_formal_rows(pid)) == inserted

    second = _post_formal(c, hb, pid, "dispatcher_b")
    assert second.status_code == 409
    assert len(_formal_rows(pid)) == inserted, "败方不得再落正式结算"
    traces = _audit_rows("争用失败")
    assert traces and traces[-1]["actor"] == "dispatcher_b"


def test_gc_f15_race_lock_held_by_other_loser_only_traces():
    c = TestClient(app)
    ha = _auth(c, "dispatcher", "grid123")
    pid, _ = _prepare_sealed(c, ha)
    with db.connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (_key(pid), "dispatcher_b", db.now_iso(), 300),
        )
        conn.commit()

    resp = _post_formal(c, ha, pid, "dispatcher")
    assert resp.status_code == 409
    assert _formal_rows(pid) == []
    traces = _audit_rows("争用失败")
    assert len(traces) == 1
    assert traces[0]["actor"] == "dispatcher"
    assert traces[0]["target"] == _key(pid)
    assert _audit_rows("正式结算入账") == []


def test_gc_f15_race_promote_after_formal_is_lost_route():
    c = TestClient(app)
    ha = _auth(c, "dispatcher", "grid123")
    hb = _auth(c, "dispatcher_b", "grid456")
    pid, _ = _prepare_sealed(c, ha)
    assert _post_formal(c, ha, pid, "dispatcher").status_code == 200
    c.post(
        "/api/settlements/draft",
        headers=ha,
        json={"period_id": pid, "unit_code": "U-TH-02", "energy_mwh": 4, "price_yuan_mwh": 300},
    )
    draft_before = [
        r for r in _rows_kind(pid, "draft") if r["unit_code"] == "U-TH-02"
    ]
    assert draft_before, "草案须先存在"
    resp = c.post(
        "/api/settlements/promote",
        headers=hb,
        json={"period_id": pid, "operator": "dispatcher_b", "lock_key": CONTENTION_KEY},
    )
    assert resp.status_code == 409
    draft_after = [
        r for r in _rows_kind(pid, "draft") if r["unit_code"] == "U-TH-02"
    ]
    assert len(draft_after) == len(draft_before), "败方升正不得搬迁草案"
    assert _audit_rows("草案升正") == [], "败方不得落升正审计"
    assert _audit_rows("争用失败")[-1]["actor"] == "dispatcher_b"


# ------------------------------------------------------------------- 并发压迫
def test_gc_f15_race_pressure_double_route_single_winner():
    """双路并发抢「审计结算卡位」，只许一胜；败方全为留痕。"""
    script = _load_pressure_script()
    pid_seed = TestClient(app)
    ha = _auth(pid_seed, "dispatcher", "grid123")
    hb = _auth(pid_seed, "dispatcher_b", "grid456")
    pid, _ = _prepare_sealed(pid_seed, ha)

    tokens = {"dispatcher": ha["Authorization"], "dispatcher_b": hb["Authorization"]}

    def poster(i: int):
        user = "dispatcher" if i % 2 == 0 else "dispatcher_b"
        client = TestClient(app)
        resp = client.post(
            "/api/settlements/post_formal",
            headers={"Authorization": tokens[user]},
            json={"period_id": pid, "operator": user, "lock_key": CONTENTION_KEY},
        )
        return resp.status_code, resp.json()

    results = script.hammer(poster, target=script.DEFAULT_TARGET)
    assert len(results) > 110, "压迫目标须大于 110"
    ok = [r for r in results if r[0] == 200]
    lost = [r for r in results if r[0] == 409]
    assert len(ok) == 1, "双路抢卡位不得双成"
    assert len(lost) == len(results) - 1

    inserted = ok[0][1]["inserted"]
    formal = _formal_rows(pid)
    assert len(formal) == inserted, "正式结算只落胜方一笔"
    assert len(_audit_rows("正式结算入账")) == 1
    traces = _audit_rows("争用失败")
    assert len(traces) == len(lost), "败方每路只记一痕"
    assert all(t["actor"] in {"dispatcher", "dispatcher_b"} for t in traces)
