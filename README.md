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
| 双会话→出清跑次 | 未持「出清跑次互斥」锁整笔拒写正式跑次 | 未持锁仅进影子排队意图匣 |

## 出清跑次互斥（gridclear-09）

同一出清调度账号可签多张会话票。正式出清须先在键位「出清跑次互斥」抢锁：
持锁核验与正式跑次、持锁痕（`clearing_run_lock_traces`）在同一 `BEGIN IMMEDIATE`
事务内落库，持锁人与跑次戳分行可核对。落败会话仅写 `status='contended'`
争用痕，正式跑次位禁写；出清看板按本会话真实跑次显示成功/争用，不以全局最新快照冒充成功。

```bash
python scripts/race_gc_f09_clear_mutex.py                       # TestClient 并发复现
python scripts/race_gc_f09_clear_mutex.py --base-url http://127.0.0.1:8000
```

## 账号

| 用户名 | 密码 | 角色 |
| --- | --- | --- |
| dispatcher | grid123 | 出清调度 |
| trader | bid123 | 申报员 |
| viewer | view123 | 只读 |

## 一键起栈

```bash
cd projects/22-gridclear
docker compose up -d --build
# 浏览器 http://127.0.0.1:12519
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