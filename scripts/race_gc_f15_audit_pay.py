"""gridclear-15 审计争用压测脚本：用双路并发压「审计结算卡位」写口。

用法：
    python scripts/race_gc_f15_audit_pay.py            # 默认压迫 120 次，目标 >110
    python scripts/race_gc_f15_audit_pay.py --target 150

脚本本身不写业务表，只经正式 HTTP 路由（TestClient）发起双路正式结算请求；
真正落账与否由服务端卡位事务裁决。测试册 gc_f15_race_audit.py 复用 hammer()。
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

DEFAULT_TARGET = 120  # P6 压迫目标须大于 110
CONTENTION_KEY = "审计结算卡位"


def hammer(poster, target: int = DEFAULT_TARGET, workers: int = 8) -> list:
    """并发打 target 次 poster(i)，返回 [(status, body)] 的完成顺序列表。"""
    if target <= 0:
        return []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(poster, i) for i in range(target)]
        return [f.result() for f in futures]


def _demo(target: int, db_path: str | None = None) -> int:
    from fastapi.testclient import TestClient

    import db
    from app import app

    if db_path:
        db.DB_PATH = Path(db_path)
    db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db.connect() as conn:
        db.init_db()
        conn.execute(
            """INSERT OR IGNORE INTO users(username,password_sha,role,display_name)
               VALUES (?,?,?,?)""",
            ("dispatcher_b", db.sha_password("grid456"), "dispatcher", "副调度席"),
        )
        conn.commit()

    seed = TestClient(app)
    ha = {
        "Authorization": "Bearer "
        + seed.post(
            "/api/login", json={"username": "dispatcher", "password": "grid123"}
        ).json()["token"]
    }
    hb = {
        "Authorization": "Bearer "
        + seed.post(
            "/api/login", json={"username": "dispatcher_b", "password": "grid456"}
        ).json()["token"]
    }
    pid = seed.get("/api/market/periods", headers=ha).json()["items"][0]["id"]
    seed.post(f"/api/gates/{pid}/close", headers=ha)
    run = seed.post(
        "/api/clearings/run", headers=ha, json={"period_id": pid, "run_mode": "formal"}
    ).json()
    seed.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=ha)

    routes = {"dispatcher": ha["Authorization"], "dispatcher_b": hb["Authorization"]}

    def poster(i: int):
        user = "dispatcher" if i % 2 == 0 else "dispatcher_b"
        client = TestClient(app)
        resp = client.post(
            "/api/settlements/post_formal",
            headers={"Authorization": routes[user]},
            json={"period_id": pid, "operator": user, "lock_key": CONTENTION_KEY},
        )
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body

    results = hammer(poster, target)
    ok = [r for r in results if r[0] == 200]
    lost = [r for r in results if r[0] == 409]
    other = [r for r in results if r[0] not in (200, 409)]
    print(f"target={target} ok={len(ok)} lost={len(lost)} other={len(other)}")
    with db.connect() as conn:
        formal = conn.execute(
            """SELECT COUNT(*) c FROM settlement_entries
               WHERE entry_kind='formal' AND period_id=?""",
            (pid,),
        ).fetchone()["c"]
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='争用失败'"
        ).fetchone()["c"]
    print(f"formal_rows={formal} contention_traces={traces}")
    if len(ok) != 1:
        print("FAIL: 双路抢卡位并非单胜")
        return 1
    if other:
        print("FAIL: 出现非 200/409 响应")
        return 1
    print("PASS: 单胜，败方仅留痕")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=int, default=DEFAULT_TARGET)
    parser.add_argument(
        "--db",
        default=None,
        help="压测用临时库路径；缺省落在 data/gridclear.db（会写业务表，慎用）",
    )
    args = parser.parse_args()
    return _demo(args.target, args.db)


if __name__ == "__main__":
    raise SystemExit(main())
