"""gridclear-15 乙册：审计页不得把空操作者映成「已审」假通。

与甲册的结算脏账分册看：本册只盯审计册的操作者栏与结算正式行的对账，
空操作者必须显式呈现「缺操作者」，不得被任何占位符洗成已审。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import db
from app import app


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    db.init_db()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _seal_formal(c: TestClient, h: dict) -> int:
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    ).json()
    assert c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code == 200
    return pid


def _legacy_insert(
    period_id: int,
    operator: str,
    audit_actor: str | None = None,
    action: str = "正式结算入账",
) -> int:
    """直插库表模拟历史脏账（绕过 write_audit，模拟旧版本遗留）。"""
    if audit_actor is None:
        audit_actor = operator
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (period_id, "U-TH-01", 30.0, 280.0, 8400.0, "formal", None, db.now_iso(), operator),
        )
        conn.execute(
            """INSERT INTO audit_logs(actor,action,target,detail_json,created_at)
               VALUES (?,?,?,?,?)""",
            (audit_actor, action, f"period:{period_id}", "{}", db.now_iso()),
        )
        conn.commit()
        return cur.lastrowid


# ---------------------------------------------------------- 空操作者必须显形
def test_gc_f15_audit_logs_keep_blank_actor_raw_not_audited_placeholder():
    """失败测乙：审计页把空操作者映成已审假通即红。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    _legacy_insert(pid, operator="", audit_actor="")

    logs = c.get("/api/audit/logs", headers=h).json()["items"]
    blank = [r for r in logs if r["action"] == "正式结算入账" and r["actor"] == ""]
    assert blank, "空操作者审计行必须原样可见，不得被洗白"
    for row in blank:
        # 原样空串，不得被替换成「已审」「系统」「—」等占位符
        assert row["actor"] == ""
        assert row["actor_missing"] is True
        assert row["attribution"] == "缺操作者"


def test_gc_f15_audit_logs_mark_valid_actor_attributed():
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": "dispatcher"},
    )
    assert resp.status_code == 200
    logs = c.get("/api/audit/logs", headers=h).json()["items"]
    row = next(r for r in logs if r["action"] == "正式结算入账")
    assert row["actor"] == "dispatcher"
    assert row["actor_missing"] is False
    assert row["attribution"] == "已记"


def test_gc_f15_clearing_summary_does_not_count_blank_actor_as_audited():
    """摘要页不得把空操作者计入动作计数；须单列未归属。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    _legacy_insert(pid, operator="", audit_actor="")

    summary = c.get("/api/audit/clearing_summary", headers=h).json()
    counted = [
        it for it in summary["items"]
        if it["action"] == "正式结算入账" and it["cnt"] > 0
    ]
    assert counted == [], "空操作者审计不得被摘要计为已审动作"
    assert summary["unattributed"] >= 1
    assert summary["unattributed_actions"][0]["action"] == "正式结算入账"


# ------------------------------------------------------- 审计册 / 正式结算行对账
def test_gc_f15_settlement_links_flag_blank_operator_as_missing():
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    sid = _legacy_insert(pid, operator="", audit_actor="")

    links = c.get(
        "/api/audit/settlement_links", headers=h, params={"period_id": pid}
    ).json()
    item = next(i for i in links["items"] if i["settlement_id"] == sid)
    assert item["operator"] == ""
    assert item["audited"] is False
    assert item["verdict"] == "缺操作者"
    assert links["audited_count"] == 0
    assert links["unattributed_count"] >= 1


def test_gc_f15_settlement_links_flag_operator_mismatch():
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    sid = _legacy_insert(pid, operator="trader", audit_actor="dispatcher")

    links = c.get(
        "/api/audit/settlement_links", headers=h, params={"period_id": pid}
    ).json()
    item = next(i for i in links["items"] if i["settlement_id"] == sid)
    assert item["operator"] == "trader"
    assert item["audited"] is False
    assert item["verdict"] == "操作者不符"


def test_gc_f15_settlement_links_confirm_same_transaction_actor():
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": "dispatcher"},
    )
    assert resp.status_code == 200
    links = c.get(
        "/api/audit/settlement_links", headers=h, params={"period_id": pid}
    ).json()
    moved = [i for i in links["items"] if i["entry_kind"] == "formal"]
    assert moved and all(i["audited"] is True for i in moved)
    assert all(i["verdict"] == "已审" for i in moved)
    assert all(i["operator"] == "dispatcher" for i in moved)
    assert links["audited_count"] == len(moved)


def test_gc_f15_settlement_links_accept_promote_trace_as_audited():
    """升正落正式行的审计动作是「草案升正」，对账须认同，不得误报无审计。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _seal_formal(c, h)
    assert (
        c.post(
            "/api/settlements/draft",
            headers=h,
            json={
                "period_id": pid,
                "unit_code": "U-TH-01",
                "energy_mwh": 10,
                "price_yuan_mwh": 300,
            },
        ).status_code
        == 200
    )
    assert (
        c.post(
            "/api/settlements/promote",
            headers=h,
            json={"period_id": pid, "operator": "dispatcher"},
        ).status_code
        == 200
    )
    links = c.get(
        "/api/audit/settlement_links", headers=h, params={"period_id": pid}
    ).json()
    formal = [i for i in links["items"] if i["entry_kind"] == "formal"]
    assert formal
    assert all(i["audited"] is True and i["verdict"] == "已审" for i in formal)
    assert all(i["operator"] == "dispatcher" for i in formal)


def test_gc_f15_viewer_can_read_truthful_audit_linkage():
    """多角色登录：只读席能看到真实对账结果，且无写权限。"""
    c = TestClient(app)
    dispatcher = _auth(c)
    pid = _seal_formal(c, dispatcher)
    _legacy_insert(pid, operator="", audit_actor="")
    viewer = _auth(c, "viewer", "view123")

    links = c.get(
        "/api/audit/settlement_links", headers=viewer, params={"period_id": pid}
    ).json()
    assert links["unattributed_count"] >= 1
    assert any(i["verdict"] == "缺操作者" for i in links["items"])
