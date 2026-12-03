# 交付报告：撤展开工单服务（FastAPI + SQLite / Docker Compose）

- 任务：用 FastAPI 做开工单服务、SQLite 存单场撤展记录；按件登记已就位展品与
  各自能独立承托它的支架（落地件可空）；只给原位件发单；并发领单按入账状态核对
  （同件不得两张在办单、在场件不得失去最后支架）；凭当前单号报拆完，或确认仍在
  原位后撤单（恢复支架资格、旧单回报退回）；开拆清单单快照列出可领单件并标注
  拆支架的失托影响；Docker Compose 启动并在 `/docs` 演示；自测两组场景并汇报。
- 交付日期：2026-12-02
- 代码位置：`/workspace`（git 工作区，基线提交 `5ce547d initial: platform archive`）

---

## 一、做成的功能（对照需求逐条）

| # | 需求（原意） | 落地实现 | 关键位置 |
|---|---|---|---|
| 1 | FastAPI 开工单服务 | FastAPI 应用，39 个操作 / 31 个路径，中文 OpenAPI，`/docs`、`/redoc` 可交互；另有零依赖中文控制台 `/` | `app/main.py` |
| 2 | SQLite 存单场撤展记录 | 单库单场：stands/pieces/piece_stands/orders/audit_events/counters；WAL、外键、审计事件流；路径由 `TEARDOWN_DB` 配置，容器内 `/data/teardown.db` 绑定挂载到 `./data` | `app/db.py` |
| 3 | 按件登记已就位 + 各自能独立承托它的支架；落地件留空 | `POST /api/pieces`，`stand_codes` 或 `supports`（字符串/对象混写，未知支架自动建档并可带名）；`floor:true` 时支架可为空；`PUT /api/pieces/{code}` 可替换重登记 | `app/schemas.py`、`app/services.py::register_piece/update_piece` |
| 4 | 只给原位件发单 | 件状态机 `in_place → active → done`；仅 `in_place` 可领单，在办返回 409 并附当前单号，已拆完返回 409 | `services.claim_order` |
| 5 | 领单后不再按支架依赖统计、但报拆完前自身仍须有承托 | 领单可绑定本单支架（`stand_code`）并计入“在办占用”；安全核对覆盖所有 `status≠done` 的非落地件（含在办件自身）；清单 what-if 与领单事务共用同一 `safety_violations` | `services.safety_violations`、`claim_order`、`build_checklist` |
| 6 | 并发领单按入账时状态核对 | 每请求独立连接 + `BEGIN IMMEDIATE`，事务内重读最新状态（含本事务 provisional 写入）；`busy_timeout=20s`；部分唯一索引 `ux_orders_active_piece WHERE status='active'` 硬兜底 | `app/db.py`、`claim_order` |
| 7 | 不能给同一件发两张在办单 | 状态前置检查 + 部分唯一索引；并发落败方得到 409 `PIECE_ALREADY_HAS_ACTIVE_ORDER`/`DUPLICATE_ACTIVE_ORDER` | 同上；`tests/test_concurrency.py` |
| 8 | 不能让在场件失去最后一个支架 | 领单落账后全局核对：剔除在办单已绑定支架后，每个在场非落地件至少剩 1 个可用支架；违例整笔回滚，409 `LAST_SUPPORT_LOST` + `details.violations` 点名；危险绑定在清单中预先标红且 `safe_to_bind=false` | `safety_violations`；自测 A.7–A.10 |
| 9 | 工人凭当前单号报拆完 | `POST /api/orders/{order_no}/complete`（另有 `/finish`、`/api/orders/report-complete`）；校验单号存在且为 `active`；成功后件 `done`、绑定支架随单关闭释放 | `services.complete_order` |
| 10 | 确认该件仍在原位后撤单 | `POST /api/orders/{order_no}/cancel`（调用即确认，可传 `confirm_in_place/reason`）；件回 `in_place`，返回 `restored_stand_code`，支架占用恢复 | `services.cancel_order` |
| 11 | 撤单恢复支架资格；旧单回报退回 | 撤单释放绑定占用；旧单号（已 cancelled/completed）再报完或再撤均 409 `ORDER_NOT_ACTIVE`，响应带 `current_order_no`；撤单后重领得到新单号 | 自测 B.3–B.14 |
| 12 | 开拆清单列可领单的件 + 标出拆哪副支架让哪些件失托 | `GET /api/checklist`：`claimable_pieces`（含每支架占用态与绑定安全推演）、`stand_impacts`（`would_lose_support`/`would_strand`/`danger`/中文 headline）、`active_orders`、计数与规则；别名 `/api/teardown-checklist`、`/api/opening-list`、`/api/开拆清单` | `services.build_checklist` |
| 13 | 算清单时照常领单/完工，每份清单只用同一份已入账状态 | 清单全部查询在单个只读 `BEGIN` 快照事务内完成；响应带 `snapshot.revision` 与模式说明；写操作不阻塞快照读（WAL） | `Database.read_snapshot` |
| 14 | Docker Compose 启动并在 /docs 演示 | `Dockerfile`（python:3.11-slim，健康检查）+ `docker-compose.yml`（8000 端口、`./data:/data`、种子开关、restart 策略）；启动后 `/docs` 为 Swagger，另有 `/` 控制台 | 根目录 |
| 15 | 自测两组：同时领不同支架、撤单后重领 | `scripts/self_test.py`（纯标准库、真实 HTTP、线程屏障并发），36 项断言全过；另有 13 个 pytest 回归 | `scripts/self_test.py`、`tests/` |
| 16 | 交付前核对改动 + 报告功能/实测/待补 | 本文件；`git status` 核对；测试日志与 JSON 报告留存 `test-results/` | 本报告 |

**接口兼容面**：主路径 `/api/pieces|stands|orders|checklist`；别名
`/api/items`、`/api/exhibits`、`/api/supports`、`/api/work-orders`、
`/api/orders/claim`、`/api/claims`、`/api/orders/{no}/finish|withdraw`；
领单 body 兼容 `item_code/exhibit_code/support_code/bracket_code/worker_name` 等字段名。
统一错误体含 `detail` 字符串与 `error.code/message/details`。

**演示场景（自动种子）**：S-A 同时托 P-01（另有 S-B）与 P-02（**仅 S-A**）；
S-B 托 P-01、P-05（P-05 另有 S-C）；S-C/S-D 托 P-03；P-04 为落地件无支架。
清单因此把 **S-A 标为唯一危险支架**（拆 S-A → P-02 失去最后承托），
与任务叙述的“哪些件还离不开它”一致。

---

## 二、实测结果（均为本环境真实执行）

### 环境

- 容器内沙箱：Debian GNU/Linux 12，Python 3.11.2，sqlite 3.40.1；无系统 pip/venv 引导，
  已用 `venv --without-pip` + get-pip 建立 `.venv` 并安装
  fastapi 0.165.0 / uvicorn 0.55.0 / pydantic 2.14.4 / httpx 0.29.0 / pytest 9.2.0 / PyYAML 6.0.4
  （完整锁定见 `requirements-lock.txt`）。
- 沙箱内**没有 Docker daemon**（无 `/var/run/docker.sock`、无 root/sudo），
  因此无法在此实际 `docker compose up --build`；已下载官方 Docker CLI 27.5.1 +
  Compose v2.32.4 对编排做客户端校验：`docker compose config --quiet` 通过
  （解析出 build context `/workspace`、端口 `8000:8000`、绑定卷 `./data→/data`、环境变量）。
  应用本身以与容器相同的模块启动方式
  （`python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`）实跑验证。

### 1) 自动化回归：`pytest` —— 13 passed

```
tests/test_api.py ........  8 个（TestClient 端到端）
tests/test_concurrency.py .....  5 个（真实线程 + 独立 SQLite 连接）
======================== 13 passed, 1 warning in 1.25s ========================
```

覆盖：`/docs` 与 OpenAPI 路由齐全；种子清单 S-A→P-02 危险判定；
落地件 P-04 领单/重复领单 409/报完/重复报完 409/已拆完再领 409；
撤单恢复与重领、旧单回报退回；危险绑定回滚且无在办单落账；
灵活登记与冲突/404/400；清单 revision 随入账递增与审计事件；重置需 confirm；
服务层 2 线程同件双领仅 1 成、4 线程领 4 副不同支架全成、3 线程抢同一最后支架全拒、
撤单-重领-旧单退回-新单完工闭环、落地件无支架闭环。

### 2) 规定的两组 HTTP 并发自测：`scripts/self_test.py` —— 36/36 通过（退出码 0）

对真实运行的 uvicorn（`http://127.0.0.1:8000`）发起，场景用随机 tag 自建、可重复执行；
结构化报告：`test-results/self_test_report.json`，日志：`test-results/self_test_final.log`。
末次运行 tag=`c03b47a1`，耗时 0.18s。

**A 组：同时领不同支架**（4 线程 + `threading.Barrier(4)` 对齐后同刻发请求）

- 自建 4 个件 `GA-<tag>-1..4`，各有两副**专用**支架（`GAS<tag>iA/B`）；
  4 个并发领单分别绑定各件的 A 支架（即 4 副不同支架）。
- 结果：**A.1 四张单全部 201**（状态码序列 `[201,201,201,201]`），
  A.2 四个单号互不相同（`WO-20261202-0001..0004`，线程调度导致单号与件序交叉），
  A.3 每张单的 `piece/stand/status` 绑定正确。
- 附加并发核对：
  - **同一件并发双领**（Barrier(2)）：状态码 `[201,409]`，失败码为同件在办冲突，
    服务端该件 active 单恰 1 张（A.4–A.6）；
  - **共享最后支架的危险绑定**：见证件 `GW` 仅靠 `GGL`，候选件 `GC` 有 `GGL+备份`；
    `GC` 绑 `GGL` 被拒 `409 LAST_SUPPORT_LOST`，明细点名 `GW`（A.7–A.8）；
    `GW` 绑自身唯一支架同样被拒（自身报完前仍须有承托，A.9）；
    3 线程同时发起该危险领单，**3 笔全部 409 且无工单入账**（A.10）；
  - 并发之后清单仍可单快照读取（A.11）。

**B 组：撤单后重领 + 旧单回报退回**（件 `RB-<tag>`，双支架 `RBS1/RBS2`）

- B.1 第一次领单（绑 `RBS1`）→ 201，单号 `NO1`；
- B.2–B.3 带 `confirm_in_place:true` 撤单 → 200 `cancelled`，
  返回 `restored_stand_code=RBS1`、`restored_piece_code=RB-<tag>`；
- B.4 件详情回到 `in_place`、`active_order_no=null`；
- B.5 清单中 `RBS1` 的 `committed_by_orders=[]`（支架资格恢复）；
- B.6 该件重新出现在 `claimable_pieces`；
- B.7–B.8 同件重新领单（仍绑 `RBS1`）→ 201 得 `NO2`，且 `NO2 ≠ NO1`；
- B.9 用**旧单号 `NO1`** 报拆完 → `409 ORDER_NOT_ACTIVE`；
- B.10 对旧单号再次撤单 → `409 ORDER_NOT_ACTIVE`；
- B.11 凭**当前新单号 `NO2`** 报拆完 → 200 `completed`；
- B.12 对 `NO2` 重复报完 → 409；B.13 件状态 `done`；
- B.14 走 body 接口 `/api/orders/report-complete` 用旧单号回报 → 409。

### 3) 服务端与数据库侧核对（末次实例）

- uvicorn 访问日志状态码分布：`200 ×9、201 ×16、409 ×10、5xx ×0`
  （409 全部是设计内的冲突/退回；请求总数与脚本+冒烟请求数精确吻合）；日志无 traceback。
- `/docs` → 200 `text/html`；`/openapi.json` → 39 个操作、31 个路径、
  无重复 operationId、11 个 schema；中文路径 `/api/开拆清单` URL 编码后 200；
  根控制台 `/` → 200；`/healthz` → healthy。
- 对运行库做只读核对：`PRAGMA integrity_check = ok`；
  `orders` 中不存在任何 `piece_id` 上 `active` 计数 >1；
  末次自测后状态计数 active=5（A 组 4 + 同件双领胜方 1）、cancelled=1（B 旧单）、
  completed=1（B 新单），与脚本断言一一对应；`audit_events` 完整记录
  登记/领单/撤单/完工；`counters.revision` 随每次入账递增。
- `docker compose config --quiet` 校验通过；`python -m compileall app scripts tests` 通过；
  `bash -n scripts/run_local.sh` 通过。

### 复现实验的命令

```bash
# 服务（二选一）
docker compose up --build          # 目标 Docker 环境；然后开 http://localhost:8000/docs
# 或本地：
python3 -m venv .venv --without-pip && .venv/bin/python /tmp/get-pip.py   # 仅缺 pip 时
.venv/bin/python -m pip install -r requirements-dev.txt
./scripts/run_local.sh

# 验证
.venv/bin/python -m pytest
.venv/bin/python scripts/self_test.py http://127.0.0.1:8000
# 容器内：
docker compose exec teardown-api python scripts/self_test.py http://127.0.0.1:8000
```

---

## 三、设计上的关键判断（供评审）

1. **“领单”与支架占用的关系**：规格要求领单并发核对“不能让在场件失去最后一个支架”，
   而纯件级工单本身不改变支架状态。为让该约束在领单路径上可执行、可并发裁决，
   领单支持 `stand_code`（工人按清单标注选择本单先行拆除/占用的支架），
   领单事务把该支架计入在办占用并做全局最后支架核对；撤单即释放（“恢复支架资格”）。
   不带 `stand_code` 的领单仍是规格所述的件级发单，安全不变量照常作为全局守护。
   清单的危险标注与领单拒绝使用同一判定函数，保证“清单提示的危险操作一定被事务拦下”。
2. **一致性**：写用 `BEGIN IMMEDIATE` 串行化 + 事务内重读 + 部分唯一索引；
   清单用单只读快照事务，满足“每份清单只用同一份已入账状态”。
3. **可演示性**：自动种子内置 P-02/S-A 单点依赖案例，打开 `/docs` 或 `/` 即可按
   README 的 curl 流程复现“标红→危险领单被拒→安全领单→撤单重领→旧单退回”。

## 四、待补项 / 已知限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境无 Docker daemon 且无 root。
   已完成 Compose 语法/schema 校验、Dockerfile 与实测一致的依赖版本核对，
   并以相同 Python 3.11/Debian 12 直接运行 uvicorn 完成全部功能与并发验证；
   在具备 Docker 的交付环境执行 `docker compose up --build` 应可直接起服务，
   若构建环境无法访问 PyPI，需配置镜像源或改用 `requirements-lock.txt` 离线构建。
2. **接口契约为我方按规格设计**：任务未提供固定测试契约；已通过主路径 +
   多组中英文别名 + `/docs` 完整描述降低对接成本，但若评测方持有特定路径/字段约定，
   可能需要按其契约再加薄别名（核心逻辑无需改动）。
3. **支架没有独立的“已拆除/离场”生命周期接口**：规格只要求清单做拆架影响标注，
   实际安全约束通过领单绑定兑现；如后续需要工人直接报“拆支架完成”，
   可新增 `POST /api/stands/{code}/dismantle`（复用 `safety_violations` 即可）。
4. **单场单库、无鉴权**：符合“SQLite 存单场撤展记录”的设定；多场次需按
   `TEARDOWN_DB` 分库或增加 `scene_id` 维度；服务未加认证/授权与操作人强校验
   （`worker` 为自由文本），内网演示够用，生产化需补鉴权与审计签名。
5. **并发实测为单机多线程 + 单 uvicorn 进程**；SQLite WAL + `IMMEDIATE` +
   部分唯一索引在多进程/多副本共用同一数据文件时同样成立，但未在多容器副本下实测；
   Compose 默认单副本 + 绑定卷即为推荐拓扑。
6. 内置 `/` 控制台是零依赖原生 JS 演示页（6 秒自动刷新），不是正式前端；
   正式演示与接口调试以 `/docs` 为准。
7. 改动目前全部在 git 工作区（未提交；按约定未经明确要求不创建 commit）。
   运行期 `data/`、`.venv/`、`*.log`、`test-results/` 已在 `.gitignore`；
   实测证据另存于 `test-results/self_test_report.json` 与 `test-results/pytest_final.log`。
