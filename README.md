# 电力现货出清台（22-gridclear）

- **所属领域**：其它垂类行业  
- **子方向**：电力现货市场出清与结算  
- **端口**：`12540:8000`（`docker compose up -d --build`）

## 骨架一句话

交易日申报截止后须先封存边际出清快照，才能回写正式结算电量；未封存出清快照则正式结算电量零增；阻塞管理锁定后才能入账偏差考核。

## H3 备择写路径

| 链路 | 路径甲 | 路径乙 |
| --- | --- | --- |
| 出清快照→结算 | 未封存整笔拒写正式结算 | 影子结算草案待封存后原子升正 |
| 阻塞锁→偏差考核 | 缺阻塞锁整笔拒写考核 | 影子考核草案 |
| 闸门→出清演算 | 未关闸禁跑正式出清 | 试算出清不落正式封存链 |

## 账号

| 用户名 | 密码 | 角色 |
| --- | --- | --- |
| dispatcher | grid123 | 出清调度 |
| trader | bid123 | 申报员 |
| viewer | view123 | 只读 |

## gridclear-15：无操作者审计禁落正式结算

- **写法择定**：甲（操作者落审计与结算正式行同事务；缺操作者事务失败、正式结算表无新行）。乙（影子待审匣）未采纳，禁混写。
- **卡位**：正式结算 / 草案升正前抢 `审计结算卡位:period:<id>`（`row_locks` 唯一键）。胜方卡位常驻；败方只记「争用失败」痕，正式结算禁写。
- **审计对账**：`GET /api/audit/settlement_links` 把空操作者显形为「缺操作者」，`/api/audit/logs` 保留空串原值并附 `actor_missing`；`clearing_summary` 空操作者单列 `unattributed`，不计入已审动作。
- **册**：`tests/gc_f15_audit_actor.py`（结算脏账）· `tests/gc_f15_mirage_audit.py`（审计假通）· `tests/gc_f15_race_audit.py`（争用，压迫 >110）。
- **压测**：`python scripts/race_gc_f15_audit_pay.py --target 120 --db /tmp/race.db`（必用临时库，勿写 `data/`）。


## 一键起栈

```bash
cd projects/22-gridclear
docker compose up -d --build
# 浏览器 http://127.0.0.1:12525
```

## 本地开发

```bash
cd projects/22-gridclear
pip install -r requirements.txt
python -m uvicorn app:app --app-dir backend --reload --port 8000
pytest
python scripts/count_loc.py
```

## 业务模块（后端）

`clearing_engine` · `gates_svc` · `clearing_svc` · `snapshots_svc` · `settlements_svc` · `congestion_svc` · `imbalance_svc` · `market_svc` · `audit_svc` · `locks_svc` · `stubs_scada` · `stubs_cim`

## 前端视图

出清看板 · 申报曲线 · 结算流水 · 阻塞锁 · 偏差考核 · 交易日历 · 机组 · 主体 · 空桩桥 · 操作审计