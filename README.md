# 冰场养护热负荷排程

芦原体育中心制冰组的纯后端工作流。按固定时间窗口记录每次补冰热负荷，用日内周期和趋势估计未来工作窗口。向制冰班输出预测和留出误差，供班次间隔安排。

在预测获批之后，分表停记期间另有一套逐窗用电还原与结班接口，见“分表停记：逐窗还原与结班”。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18243/healthz
curl --fail http://127.0.0.1:18243/api/workflow
```

直接访问 API 使用端口 19243，通过网关使用 18243，PostgreSQL 映射至 17743。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `rink-bay2-48h.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-rink-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/resurface-loads` 定位 `rink-bay2-48h.csv`。自有批次通过 `POST /api/resurface-loads` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/resurface-loads/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 季节指数平滑 指标 `holdout_mape`。门槛为 ≤ 0.16，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18243/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-rink-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 0–5000 |
| `load_kwh` | 0–400 |

调优字段为 `horizon`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 分表停记：逐窗还原与结班

分表停记后，用停表前**已获批**的季节预测作为各窗先验，按跨窗抄表区间还原逐窗用电。

1. `POST /api/submeters` 绑定已获批运行与窗口范围：`name`、`run_id`、`window_start`、`window_end`。预测未覆盖的窗口会被拒绝。
2. `PUT /api/submeters/{id}/readings` 写入一段抄表：`reading_id`（同流内唯一，重复即更正）、`start_slot`、`end_slot`、`total_kwh`（闭区间）。区间可以跨窗、可以重叠。
3. `GET /api/submeters/{id}/restoration` 返回逐窗 `windows`、逐段 `segments`（每段都有 `restored_kwh`、`residual_kwh`、`balanced`）、目标 `objective_sq_error` 与 `status`。

还原在每窗的 `0–400 kWh` 量程内，取与预测平方偏差和最小、且每段抄表都精确对上的分法（`backend/src/domain/restore.py` 的带界等式约束最小二乘）。晚到或更正的抄表会重新求解，其余窗口随之更新。

`status=conflict` 表示抄数互相矛盾。此时 `conflicts[].window_start/window_end` 指出冲突区间，`readings` 给出不可同时成立的最小抄表组；结班与开单都会被 409 `reading_conflict` 暂停，响应体同样带上 `conflicts`。

## 结班与补差

1. `POST /api/submeters/{id}/sheets` 开一张班单，窗口必须落在流范围内且不与既有班单重叠。
2. `POST /api/submeters/{id}/sheets/{sheet_id}/close` 由值班员（`reviewer`）按当前还原结果结班。

结班后该班单的逐窗数值（原数）冻结。此后如果更正或晚到抄表改变了已冻结窗口，`restored - 原数 - 已转补差` 的差额会作为逐窗补差进入下一张未结班单：

* 补差在开单、改抄表时同步到当前未结班单（`carry` / `carry_pending`），结班时写入该单 `carry`；
* 已结班单的 `settlement_kwh` 是“该单窗口原数 + 该单转入补差”；
* 每窗只计未结部分，重复请求、重复更正、重试结班都不会重复入账；
* 抄表或还原冲突时不能开单或结班，先核对冲突区间。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛、分表还原（`restore.py`）与补差（`shifts.py`）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
