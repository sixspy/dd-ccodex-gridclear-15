"""结算流水：正式须已封存快照；支持草案与升正。

gridclear-15：采纳「甲写法」——操作者落入审计与结算正式行同一事务；
缺操作者则整笔事务失败、正式结算表无新行。正式结算前须抢「审计结算卡位」，
败方只记「争用失败」痕，正式结算禁写。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher
from db import (
    connect,
    contention_holder,
    contention_lock_key,
    now_iso,
    release_contention,
    sealed_snapshot_for_period,
    try_claim_contention,
    write_audit,
)

router = APIRouter(tags=["settlements"])


class FormalPostIn(BaseModel):
    period_id: int
    operator: str | None = None
    lock_key: str = "审计结算卡位"


class DraftIn(BaseModel):
    period_id: int
    unit_code: str
    energy_mwh: float
    price_yuan_mwh: float
    operator: str | None = None


class PromoteIn(BaseModel):
    period_id: int
    operator: str | None = None
    lock_key: str = "审计结算卡位"


def _amount(energy: float, price: float) -> float:
    return round(energy * price, 2)


def _resolve_operator(user: str, operator: str | None) -> str:
    """操作者须非空且与登录身份一致。

    - 未提供（None）：以登录身份为操作者，审计与结算行同用此身份；
    - 显式空白：判「缺操作者」，事务不得发起；
    - 与登录身份不符：拒绝，防止冒名顶替。
    """
    if operator is None:
        return user
    supplied = operator.strip()
    if not supplied:
        raise HTTPException(400, "缺操作者：审计与正式结算不得落空操作者")
    if supplied != user:
        raise HTTPException(403, "操作者须与登录身份一致")
    return user


def _claim_or_lose(conn, user: str, period_id: int, lock_key: str) -> str:
    """抢「审计结算卡位」；败方在调用方连接上只记痕并抛 409，不写正式结算。"""
    def _lose(holder: str | None) -> None:
        write_audit(conn, user, "争用失败", key, {"holder": holder})
        conn.commit()
        raise HTTPException(409, "审计结算卡位被占用，正式结算禁写")

    key = contention_lock_key(period_id, lock_key)
    if contention_holder(conn, key) is not None:
        _lose(contention_holder(conn, key))
    if not try_claim_contention(conn, key, user):
        # 唯一键冲突（他路已抢到）：回滚本路未提交写入，重查持有人以留痕。
        conn.rollback()
        _lose(contention_holder(conn, key))
    return key


@router.get("/api/settlements/ledger")
def ledger(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT se.*, dp.period_code, md.trade_date
               FROM settlement_entries se
               JOIN delivery_periods dp ON dp.id=se.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY se.id DESC LIMIT 200"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/settlements/draft")
def draft_settlement(body: DraftIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    operator = _resolve_operator(user, body.operator)
    amt = _amount(body.energy_mwh, body.price_yuan_mwh)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        # 草案与审计同事务：草案行 created_by 与审计 actor 必须同一位操作者。
        cur = conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.unit_code,
                body.energy_mwh,
                body.price_yuan_mwh,
                amt,
                "draft",
                None,
                now_iso(),
                operator,
            ),
        )
        write_audit(conn, operator, "结算草案", f"period:{body.period_id}", {"id": cur.lastrowid})
        conn.commit()
    return {"id": cur.lastrowid, "entry_kind": "draft", "amount_yuan": amt}


@router.post("/api/settlements/promote")
def promote_drafts(body: PromoteIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    operator = _resolve_operator(user, body.operator)
    with connect() as conn:
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "无已封存出清快照，不可升正")
        drafts = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='draft'""",
            (body.period_id,),
        ).fetchall()
        if not drafts:
            raise HTTPException(404, "无可升正草案")

        key = _claim_or_lose(conn, user, body.period_id, body.lock_key)
        try:
            promoted = 0
            for d in drafts:
                # 升正前若该行操作者为空，禁升正：草案升正不得把空操作者带进正式行。
                if (conn.execute(
                    "SELECT created_by FROM settlement_entries WHERE id=?", (d["id"],)
                ).fetchone()["created_by"] or "").strip() == "":
                    raise HTTPException(409, "草案缺操作者，不可升正")
                conn.execute(
                    """UPDATE settlement_entries SET entry_kind='formal', snapshot_id=?, created_by=?
                       WHERE id=?""",
                    (sealed["id"], operator, d["id"]),
                )
                promoted += 1
            write_audit(
                conn,
                operator,
                "草案升正",
                f"period:{body.period_id}",
                {"count": promoted, "snapshot_id": sealed["id"]},
            )
            conn.commit()
        except Exception:
            conn.rollback()
            release_contention(conn, key, user)
            conn.commit()
            raise
        # 成功即卡位常驻，正式结算该时段不再二次升正；释放须经锁接口显式释放。
    return {"promoted": promoted, "snapshot_id": sealed["id"]}


@router.post("/api/settlements/post_formal")
def post_formal(body: FormalPostIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    operator = _resolve_operator(user, body.operator)
    with connect() as conn:
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "未封存边际出清快照，禁止正式结算回写")

        before = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        detail = json.loads(sealed["detail_json"])
        slices = detail.get("slices") or []
        if not slices:
            raise HTTPException(400, "封存快照无出清段")

        key = _claim_or_lose(conn, user, body.period_id, body.lock_key)
        try:
            inserted = 0
            for sl in slices:
                energy = float(sl["cleared_mwh"])
                price = float(sealed["marginal_price"])
                conn.execute(
                    """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
                       amount_yuan,entry_kind,snapshot_id,created_at,created_by)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        body.period_id,
                        sl["unit_code"],
                        energy,
                        price,
                        _amount(energy, price),
                        "formal",
                        sealed["id"],
                        now_iso(),
                        operator,
                    ),
                )
                inserted += 1

            # 操作者栏与结算行同事务：审计与正式行一并提交，缺操作者已在入口拒。
            write_audit(
                conn,
                operator,
                "正式结算入账",
                f"period:{body.period_id}",
                {"inserted": inserted, "snapshot_id": sealed["id"]},
            )
            after = conn.execute(
                """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
                   FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
                (body.period_id,),
            ).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            release_contention(conn, key, user)
            conn.commit()
            raise
        # 成功即卡位常驻，败方后续只留痕、不得再落正式结算。

    return {
        "inserted": inserted,
        "formal_rows_before": before["c"],
        "formal_rows_after": after["c"],
        "formal_mwh_before": before["e"],
        "formal_mwh_after": after["e"],
        "snapshot_id": sealed["id"],
    }
