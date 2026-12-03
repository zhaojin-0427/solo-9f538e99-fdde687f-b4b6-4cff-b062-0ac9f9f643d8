# 撤展开工单服务（FastAPI + SQLite · 单场撤展）

一副支架可能托着几件展品。本服务为**单场撤展**提供支架-展品承托台账与开工单能力：
按件登记已就位展品及其**各自能独立承托它**的支架（任一副即可承重，互为冗余），
落地件承托列表可留空；只给原位件发单；并发领单按入账时状态核对，
保证同一件不会有两张在办单、在场件不会失去最后一个支架；
工人凭当前单号报拆完，或确认件仍在原位后撤单（恢复支架资格、旧单回报退回）；
`/api/checklist` 开拆清单在单份已入账快照上列出可领单的件，并标注拆每副支架会让哪些件失托。

- 技术栈：FastAPI 0.165 + Pydantic v2 + 标准库 `sqlite3`（WAL）+ Uvicorn
- 演示文档：启动后打开 **http://localhost:8000/docs**（另有内置中文控制台 http://localhost:8000/ ）
- 编排：`docker compose up --build` 即可启动，SQLite 文件挂载在宿主机 `./data/teardown.db`

---

## 1. 快速开始

### 方式 A：Docker Compose（交付方式）

```bash
docker compose up --build
# 服务：http://localhost:8000
# Swagger：http://localhost:8000/docs
# 中文演示控制台：http://localhost:8000/
# 健康检查：http://localhost:8000/healthz
```

容器首次启动时，**仅在数据卷首次建库**（`./data/teardown.db` 不存在或台账为空）且
`SEED_DEMO=true` 时自动写入版本化演示清单 `demo-v2`（下表场景）。此后重启多少次，
启动都不会补写/回写样例关系——现场用 `PUT /api/pieces/{code}` 做的改填原样保留；
升级前由旧版创建的 SQLite 卷（无生命周期标记）首次被新版打开时识别为
`legacy_recognized`（“旧版已装过整套样例”），只补记版本标记、不改动任何数据。

| 件 | 名称 | 承托支架（各自独立） | 说明 |
|---|---|---|---|
| P-01 | 青铜鼎 | S-A、S-B | 双支架冗余 |
| P-02 | 青瓷莲瓶 | **仅 S-A** | 清单中 S-A 被标红：拆 S-A 会让 P-02 失去最后支架 |
| P-03 | 石雕坐佛 | S-C、S-D | 双支架冗余 |
| P-04 | 铸铜落地雕塑 | （空，落地件） | 可直接领单 |
| P-05 | 漆木盘 | S-B、S-C | 双支架冗余 |

数据库文件位于 `./data/teardown.db`（含 `-wal/-shm`）。清场时可选**回填样例**
（默认）或**留空**；留空选择持久化，之后即使 `SEED_DEMO=true` 重启仍为空：

```bash
# 清场并回填演示样例（旧写法 {"confirm": true} 等价于 seed_mode=demo）
curl -X POST http://localhost:8000/api/admin/reset -H 'Content-Type: application/json' \
  -d '{"confirm": true, "seed_mode": "demo"}'

# 清场并留空；重启后仍是空台账（也兼容旧字段 {"confirm": true, "reseed": false}）
curl -X POST http://localhost:8000/api/admin/reset -H 'Content-Type: application/json' \
  -d '{"confirm": true, "seed_mode": "empty"}'

# 查看样例清单版本、安装状态与人工改填漂移（只读）
curl -s http://localhost:8000/api/demo/status | jq

# 手动装样例：无冲突一次装齐；撞号 → 409 列出全部冲突、整批退回；已装 → 提示已装
curl -X POST http://localhost:8000/api/demo/seed | jq
```

> **本轮修复的关键缺陷（重启复活样例关系）**：旧版种子在**每次启动**都幂等补写
> P-01↔S-A 等关系。把 P-01 改填为“只留 S-B”后，绑 S-B 领单本会因 P-01 自身
> 失去最后承托被拒（`409 LAST_SUPPORT_LOST`）；但用同一卷重启后旧种子把 S-A
> 加回账上，同一请求就能领到单。新版用 `app_meta` 持久化安装生命周期，启动只认
> “首次建库”，该路径由 `tests/test_seed_lifecycle.py`（10 项）与
> `scripts/verify_seed_lifecycle.py`（真实启停 uvicorn + 同卷重启，35 项检查）锁死。

在容器内跑两组自测（脚本仅用 Python 标准库）：

```bash
docker compose exec teardown-api python scripts/self_test.py http://127.0.0.1:8000
```

种子生命周期的真实进程级验证（自动构造升级前旧卷、两轮同卷重启、冲突整批退回、
留空跨重启持久化）在宿主机虚拟环境运行：

```bash
.venv/bin/python scripts/verify_seed_lifecycle.py   # 报告 test-results/seed_lifecycle_report.json
```

### 方式 B：本地虚拟环境

```bash
python3 -m venv .venv                 # 若系统 ensurepip 缺失，见下方“环境备注”
.venv/bin/python -m pip install -r requirements-dev.txt
./scripts/run_local.sh                # 等价于 uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本仓库构建环境是 Debian 12 + Python 3.11.2，系统无 `pip/venv` 引导时，
> 可用 `python3 -m venv --without-pip .venv` 后用 [get-pip.py](https://bootstrap.pypa.io/get-pip.py)
> 在 venv 内引导 pip，再安装依赖。Docker 构建不受影响（官方 `python:3.11-slim` 自带 pip）。

### 自测与回归

```bash
.venv/bin/python -m pytest                 # 23 个回归（13 原有 + 10 种子生命周期）
.venv/bin/python scripts/self_test.py       # 两组规定场景 + 安全核对，需先启动服务
.venv/bin/python scripts/verify_seed_lifecycle.py  # 真实进程重启 + 手动装样例全契约
```

`self_test.py` 会用唯一 tag 自建场景，可反复对任意环境运行；
结构化结果写入 `test-results/self_test_report.json`。
`verify_seed_lifecycle.py` 自行启停 uvicorn 子进程并在临时卷上完成两轮重启，
报告写入 `test-results/seed_lifecycle_report.json`，服务器日志与卷保留在
`test-results/seed-runtime/`。

---

## 2. 业务模型与关键规则

```
stands（支架） 1 ──< piece_stands >── 1 pieces（展品件）
                    关系语义：该支架可“独立”承托该件（集合内任一副单独成立）
pieces 1 ──< orders（工单）
orders.status: active（在办）→ completed（凭当前单号报拆完）
                             ↘ cancelled（确认仍在原位后撤单）
```

- 件状态：`in_place`（原位，可领单）→ `active`（已有在办单）→ `done`（已报拆完离场）；
  撤单后 `active → in_place`。
- **领单核对（事务内按最新入账状态）**：
  1. 件必须存在且为 `in_place`；`active` 返回 409 `PIECE_ALREADY_HAS_ACTIVE_ORDER`
     （响应里带当前单号），`done` 返回 409 `PIECE_DISMANTLED`。
  2. 同一件至多一张 `active` 工单：应用状态检查 + SQLite 部分唯一索引
     `ux_orders_active_piece ON orders(piece_id) WHERE status='active'` 双保险，
     并发双领的落败方得到 409 `DUPLICATE_ACTIVE_ORDER`/`PIECE_ALREADY_HAS_ACTIVE_ORDER`。
  3. 领单可带 `stand_code` 绑定本单先行拆除/占用的支架（必须是该件已登记的承托支架）。
     工单先落账，随后在同一 `BEGIN IMMEDIATE` 事务内对**所有在场件**
     （`status != done`，含在办件自身——“报拆完前它自己仍须有承托”）做安全核对：
     剔除所有在办单已绑定的支架后，每个非落地件仍至少有一副可用支架，
     否则整笔领单回滚并返回 409 `LAST_SUPPORT_LOST`，`details.violations` 点名失托件。
- **报拆完**：`POST /api/orders/{order_no}/complete`。单号必须是当前 `active` 单；
  旧单号、已完工/已撤单的单号一律 409 `ORDER_NOT_ACTIVE`（“旧单回报退回”），
  并在响应中给出该件当前在办单号（如有）。成功后件置 `done`，绑定支架随工单关闭自动释放。
- **撤单**：`POST /api/orders/{order_no}/cancel`（调用即表示“确认该件仍在原位”，
  可带 `confirm_in_place`/`reason`）。成功后件回 `in_place`、支架占用资格恢复，
  可立即重新领单并获得**新单号**；此后旧单号的完工/撤单回报均被拒。
- **开拆清单** `GET /api/checklist`：在单个 SQLite 只读快照事务中完成全部计算，
  响应带 `snapshot.revision` 与模式说明；计算期间发生的领单/完工不会混入同一份清单。
  内容包括：
  - `claimable_pieces`：全部原位可领单件，含每副支架的占用状态、
    以及每个绑定选项的 `safe_to_bind` 推演（绑定它会不会让任何件失托）；
  - `stand_impacts`：逐支架列出直接承托的在场件、`would_lose_support`、
    `would_strand`（拆掉它后失去最后支架的件）与 `danger` 标记和中文 `headline`；
  - `active_orders`、`summary` 计数与规则说明。
- 所有写动作追加到 `audit_events`，`GET /api/audit` 可查单场撤展记录。

> 语义说明：规格中“领单后该件即不再算支架（依赖统计）……但报拆完前它自己仍须有承托”
> 与“拆哪副支架会让哪些件失去承托”的标注，在本实现中落地为
> **领单时对所选支架的占用记账 + 全局最后支架安全核对**：
> 清单的 what-if 推演与领单事务使用同一个安全函数 `safety_violations`，
> 因此“清单上标红的危险绑定”在领单时必然被拒，而撤单会撤销该占用。
> 领单不带 `stand_code` 时只开立件级工单、不占用支架，安全核对仍作为全局不变量守护执行。

---

## 3. API 一览（/docs 有可交互表单与中文说明）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查（含 SQLite 查询） |
| GET | `/` | 中文演示控制台（领单/报完/撤单/清单自动刷新） |
| GET | `/docs` `/redoc` `/openapi.json` | Swagger / ReDoc / OpenAPI |
| POST | `/api/stands` | 登记支架 `{code,name,note}` |
| GET | `/api/stands`、`/api/stands/{code}` | 支架列表/详情（含承托件数） |
| POST | `/api/pieces` | 按件登记：`{code,name,floor,stand_codes:[...]}`，也支持 `supports:["S-A",{code:"S-B",name:"…"}]`；未知支架编号自动建档 |
| PUT | `/api/pieces/{code}` | 替换式重登记承托集合（在办单期间拒绝） |
| GET | `/api/pieces`、`/api/pieces/{code}` | 件列表（`?status=`）/详情 |
| GET | `/api/checklist` | **开拆清单（单快照）**；别名 `/api/teardown-checklist`、`/api/opening-list`、`/api/开拆清单` |
| POST | `/api/orders` | **领单** `{piece_code|piece_id, stand_code?|stand_id?, worker?, note?}` → 201 工单 |
| GET | `/api/orders` | 工单列表 `?status=&piece_code=` |
| GET | `/api/orders/{order_no}` | 单号详情 |
| POST | `/api/orders/{order_no}/complete` | 凭当前单号报拆完（body 可空或 `{worker,note}`）；别名 `/finish` |
| POST | `/api/orders/{order_no}/cancel` | 确认原位后撤单 `{confirm_in_place?,reason?,worker?}`；别名 `/withdraw` |
| POST | `/api/orders/report-complete`、`/api/orders/report-cancel` | body 带 `order_no` 的回报 |
| GET | `/api/audit?limit=` | 审计事件流 |
| GET | `/api/state` | 全量台账快照 |
| GET | `/api/demo/status` | 样例清单版本 `demo-v2`、安装状态/来源、与清单的人工改填漂移（只读） |
| POST | `/api/demo/seed` | **手动装样例**：已装→200 `already_installed`（保留改填与版本）；撞号→409 `DEMO_MANIFEST_CONFLICT` 列全部冲突并整批退回；无冲突→200 `installed` 一次装齐 4 架/5 件/7 关系 |
| POST | `/api/admin/reset?confirm=true` | 清空单场记录；body `{"confirm":true,"seed_mode":"demo|empty"}`（亦可 `reseed`/`mode`/`seed` 或 query `seed_mode`）；默认 `demo` 回填，`empty` 留空且重启仍空 |

兼容别名路径：`/api/items`、`/api/exhibits`（件）、`/api/supports`（支架）、
`/api/work-orders`（工单）、`/api/orders/claim`、`/api/claims`。
领单 body 还接受 `item_code/exhibit_code`、`support_code/bracket_code`、
`worker_name/assignee` 等字段别名。

错误响应统一为：

```json
{ "ok": false, "detail": "中文信息",
  "error": { "code": "LAST_SUPPORT_LOST", "message": "…", "details": { "violations": [] } } }
```

常见状态码：`201` 已入账；`400` 参数/引用关系错误；`404` 不存在；
`409` 状态冲突（重复在办单、非当前单回报、最后支架风险、件已拆完等）；`422` 校验失败。

### 一条完整 curl 演示

```bash
BASE=http://localhost:8000

# 1) 看清单：S-A 危险（P-02 只剩它）
curl -s $BASE/api/checklist | jq '.stand_impacts[] | select(.danger)'

# 2) 为 P-01 领单并绑定安全的 S-B（P-01 另有 S-A，P-05 另有 S-C）
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' \
  -d '{"piece_code":"P-01","stand_code":"S-B","worker":"甲"}' | jq

# 3) 若改绑 S-A 会被拒（P-02 将失去最后支架）
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' \
  -d '{"piece_code":"P-01","stand_code":"S-A"}' | jq

# 4) 撤单（确认仍在原位）→ 支架资格恢复、可重领
NO=$(curl -s $BASE/api/orders?status=active | jq -r '.orders[0].order_no')
curl -s -X POST $BASE/api/orders/$NO/cancel -H 'Content-Type: application/json' \
  -d '{"confirm_in_place":true,"reason":"现场复核仍在原位"}' | jq

# 5) 重领得到新单号；旧单回报被退回
curl -s -X POST $BASE/api/orders -H 'Content-Type: application/json' -d '{"piece_code":"P-01"}' | jq '.order_no'
curl -i -X POST $BASE/api/orders/$NO/complete -H 'Content-Type: application/json' -d '{}'  # 409
```

---

## 4. 并发与一致性实现要点

- 每个请求使用独立 `sqlite3` 连接（同步端点由 FastAPI 线程池调度），
  `timeout/busy_timeout=20s`，`PRAGMA foreign_keys=ON`，库文件 `WAL`。
- 写事务显式 `BEGIN IMMEDIATE`：并发领单在入账点串行化；
  业务核对在事务内重读最新状态（含本事务刚写入的工单），失败即回滚。
- 部分唯一索引兜底“同件一张在办单”；单号由 `counters.order_seq` 在事务内
  原子递增生成 `WO-YYYYMMDD-####`。
- 清单走独立只读连接的单个 `BEGIN` 快照事务，一份响应只对应一个已入账快照，
  并用 `counters.revision` 标注版本。
- 进程内无共享可变状态；多 worker / 多容器副本共用同一 SQLite 文件时，
  写串行化与唯一约束仍然成立（单场场景建议单副本挂载同一数据卷）。

## 5. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `TEARDOWN_DB` | `./data/teardown.db` | SQLite 文件路径（容器内 `/data/teardown.db`） |
| `SEED_DEMO` | `true` | 仅在**首次建库/空台账**启动时自动装一次演示清单；已有卷（含升级前旧卷）重启不再写入，人工改填不受影响。`false` 时全新库也保持空台账，可随时手动装样例 |
| `PORT` | `8000` | 本地 `scripts/run_local.sh` 监听端口（容器内固定 8000） |

## 6. 目录结构

```
app/
  main.py        # FastAPI 装配、全部路由与 / 中文控制台
  config.py      # 环境配置
  db.py          # SQLite schema（含 app_meta）、WAL、写事务/只读快照上下文
  schemas.py     # Pydantic 模型与字段别名
  services.py    # 台账核对、状态机、清单计算（核心领域逻辑）
  seed.py        # 版本化演示清单 demo-v2：首次建库自动装/旧卷识别/冲突整批核对/清场回填或留空
scripts/
  self_test.py   # 两组规定场景的真实 HTTP 并发自测（标准库，36 项）
  verify_seed_lifecycle.py  # 种子生命周期真实进程重启验证（标准库，35 项）
  run_local.sh   # 本地启动脚本
tests/           # pytest：API 全流程 + 服务层线程并发 + 种子生命周期（共 23 项）
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt / requirements-lock.txt
DELIVERY.md      # 交付报告：功能对照、实测结果、待补项
```
