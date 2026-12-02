"""gridclear-15 甲写法：操作者落审计与结算正式行同事务。

失败夹具「无操作者审计却结算落账」：缺操作者的正式结算仍增 formal 行，
或草案升正把空操作者带进结算正式行。此册只看结算脏账，不掺假通渲染。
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


def _prepare_sealed(c: TestClient, h: dict) -> int:
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    ).json()
    assert run["snapshot_id"] > 0
    assert c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code == 200
    return pid


def _formal_rows(period_id: int | None = None) -> list[dict]:
    with db.connect() as conn:
        if period_id is None:
            rows = conn.execute(
                "SELECT * FROM settlement_entries WHERE entry_kind='formal'"
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM settlement_entries
                   WHERE entry_kind='formal' AND period_id=?""",
                (period_id,),
            ).fetchall()
    return [dict(r) for r in rows]


def _draft_rows(period_id: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM settlement_entries
               WHERE entry_kind='draft' AND period_id=?""",
            (period_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _audit_rows(action: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action=? ORDER BY id", (action,)
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------- 甲：同事务原子性
def test_gc_f15_audit_write_failure_rolls_back_formal_rows(monkeypatch):
    """审计写入失败时整笔事务回滚：正式结算表不得残留新行。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)

    def _boom(*args, **kwargs):
        raise RuntimeError("审计落笔失败（注入）")

    import settlements_svc

    monkeypatch.setattr(settlements_svc, "write_audit", _boom)
    with pytest.raises(Exception):
        c.post(
            "/api/settlements/post_formal",
            headers=h,
            json={"period_id": pid, "operator": "dispatcher"},
        )
    assert _formal_rows(pid) == [], "审计失败须整笔回滚，正式结算禁落"


def test_gc_f15_formal_post_with_empty_operator_adds_no_formal_row():
    """失败测甲：空操作者不得落正式结算；旧实现仍增 formal 行即红。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)
    assert _formal_rows(pid) == []

    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": ""},
    )
    assert resp.status_code == 400
    assert _formal_rows(pid) == [], "缺操作者时正式结算表不得出现新行"
    assert _audit_rows("正式结算入账") == [], "缺操作者事务失败，不得留空操作者审计"


def test_gc_f15_formal_post_with_blank_operator_adds_no_formal_row():
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)

    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": "   "},
    )
    assert resp.status_code == 400
    assert _formal_rows(pid) == []


def test_gc_f15_operator_must_match_login_identity():
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)
    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": "trader"},
    )
    assert resp.status_code == 403
    assert _formal_rows(pid) == []


# ------------------------------------------------------------- 甲：同事务成功态
def test_gc_f15_operator_and_formal_rows_committed_together():
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)

    resp = c.post(
        "/api/settlements/post_formal",
        headers=h,
        json={"period_id": pid, "operator": "dispatcher"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["inserted"] >= 1

    formal = _formal_rows(pid)
    assert len(formal) == body["inserted"]
    # 结算正式行的操作者栏与审计操作者栏同事务可断言
    assert {r["created_by"] for r in formal} == {"dispatcher"}
    assert all(r["snapshot_id"] for r in formal)

    audit = _audit_rows("正式结算入账")
    assert len(audit) == 1
    assert audit[0]["actor"] == "dispatcher"
    assert audit[0]["target"] == f"period:{pid}"
    assert [r["created_by"] for r in formal] == [audit[0]["actor"]] * len(formal)


def test_gc_f15_promote_with_empty_operator_keeps_drafts_untouched():
    """升正缺操作者：草案保持 draft，正式结算表零增。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)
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
    drafts_before = _draft_rows(pid)
    assert len(drafts_before) == 1

    resp = c.post(
        "/api/settlements/promote",
        headers=h,
        json={"period_id": pid, "operator": " "},
    )
    assert resp.status_code == 400
    assert _formal_rows(pid) == []
    assert len(_draft_rows(pid)) == len(drafts_before)
    assert _audit_rows("草案升正") == []


def test_gc_f15_promote_with_operator_records_same_actor():
    c = TestClient(app)
    h = _auth(c)
    pid = _prepare_sealed(c, h)
    c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 10,
            "price_yuan_mwh": 300,
        },
    )
    resp = c.post(
        "/api/settlements/promote",
        headers=h,
        json={"period_id": pid, "operator": "dispatcher"},
    )
    assert resp.status_code == 200
    formal = _formal_rows(pid)
    assert formal and {r["created_by"] for r in formal} == {"dispatcher"}
    audit = _audit_rows("草案升正")
    assert len(audit) == 1 and audit[0]["actor"] == "dispatcher"


# --------------------------------------------------------------------- 多角色
def test_gc_f15_multi_role_formal_write_permissions():
    c = TestClient(app)
    dispatcher = _auth(c)
    pid = _prepare_sealed(c, dispatcher)

    for user, password in (("trader", "bid123"), ("viewer", "view123")):
        other = _auth(c, user, password)
        resp = c.post(
            "/api/settlements/post_formal",
            headers=other,
            json={"period_id": pid, "operator": user},
        )
        assert resp.status_code == 403, user
    assert _formal_rows(pid) == []

    ok = c.post(
        "/api/settlements/post_formal",
        headers=dispatcher,
        json={"period_id": pid, "operator": "dispatcher"},
    )
    assert ok.status_code == 200
