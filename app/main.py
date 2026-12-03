"""FastAPI 应用装配：路由、别名、健康检查与演示控制台。

启动：
    本地：  .venv/bin/uvicorn app.main:app --reload --port 8000
    容器：  docker compose up --build
演示文档：http://127.0.0.1:8000/docs
"""
from __future__ import annotations

from typing import Any

from fastapi import Body, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse

from . import __version__, config, seed, services
from .db import Database
from .errors import APIError, register_exception_handlers
from .schemas import (
    CancelIn,
    ClaimIn,
    OrderCancelIn,
    OrderReportIn,
    PieceIn,
    ResetIn,
    StandIn,
    WorkerNoteIn,
)

DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>撤展开工单服务 · 演示控制台</title>
<style>
  :root { --bg:#f5f6f8; --card:#fff; --ink:#1f2933; --muted:#6b7280; --line:#e5e7eb;
          --brand:#1d4ed8; --ok:#047857; --warn:#b45309; --danger:#b91c1c; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif;
         background:var(--bg); color:var(--ink); }
  header { background:linear-gradient(120deg,#0f2f6b,#1d4ed8); color:#fff; padding:18px 28px; }
  header h1 { margin:0 0 6px; font-size:22px; }
  header .sub { opacity:.85; font-size:13px; }
  header a { color:#dbeafe; margin-right:16px; font-size:13px; }
  main { max-width:1280px; margin:0 auto; padding:20px 24px 60px; }
  .cards { display:flex; flex-wrap:wrap; gap:12px; margin-bottom:18px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px;
          padding:12px 16px; min-width:130px; box-shadow:0 1px 2px rgba(0,0,0,.04); }
  .card .n { font-size:26px; font-weight:700; }
  .card .l { color:var(--muted); font-size:12px; margin-top:2px; }
  section { background:var(--card); border:1px solid var(--line); border-radius:12px;
            padding:16px 18px; margin-bottom:22px; box-shadow:0 1px 2px rgba(0,0,0,.04); }
  h2 { font-size:17px; margin:0 0 12px; display:flex; align-items:center; gap:10px; }
  h2 .tag { font-size:11px; font-weight:400; color:var(--muted); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { color:var(--muted); font-weight:600; background:#fafafa; }
  .pill { display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px;
          border:1px solid var(--line); margin:1px 2px; background:#f9fafb; }
  .pill.danger { background:#fef2f2; border-color:#fecaca; color:var(--danger); }
  .pill.ok { background:#ecfdf5; border-color:#a7f3d0; color:var(--ok); }
  .pill.warn { background:#fffbeb; border-color:#fde68a; color:var(--warn); }
  .pill.active { background:#eff6ff; border-color:#bfdbfe; color:var(--brand); }
  button { border:1px solid var(--brand); background:var(--brand); color:#fff; border-radius:7px;
           padding:5px 12px; font-size:12px; cursor:pointer; margin:2px 4px 2px 0; }
  button.ghost { background:#fff; color:var(--brand); }
  button.danger-btn { background:#fff; color:var(--danger); border-color:#fca5a5; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  #log { font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12px; background:#0b1220;
         color:#c7d2fe; border-radius:8px; padding:10px 12px; max-height:220px; overflow:auto;
         white-space:pre-wrap; }
  .row-actions { display:flex; flex-wrap:wrap; }
  .muted { color:var(--muted); font-size:12px; }
  .refresh { float:right; }
</style>
</head>
<body>
<header>
  <h1>撤展开工单服务 · 单场撤展台账</h1>
  <div class="sub">支架-展品独立承托关系 · 并发领单核对 · 当前单号报完/撤单 · 单快照开拆清单</div>
  <div style="margin-top:8px">
    <a href="/docs" target="_blank">📘 Swagger /docs</a>
    <a href="/redoc" target="_blank">📗 ReDoc</a>
    <a href="/openapi.json" target="_blank">openapi.json</a>
    <a href="/api/checklist" target="_blank">/api/checklist</a>
  </div>
</header>
<main>
  <div class="cards" id="cards"></div>

  <section>
    <h2>⓪ 样例清单版本与手动装样例
      <span class="tag">SEED_DEMO 仅在首次建库自动装；重启不回写人工改填；撞号整批退回</span>
      <button class="ghost refresh" onclick="seedInstall()">手动装样例</button>
    </h2>
    <div id="seedstate" class="muted">样例状态加载中…</div>
  </section>

  <section>
    <h2>① 开拆清单：可领单的件 <span class="tag">每份清单取自同一已入账快照</span>
      <button class="ghost refresh" onclick="loadAll()">刷新</button></h2>
    <div id="claimable"></div>
  </section>

  <section>
    <h2>② 拆哪副支架会让哪些件失去承托 <span class="tag">danger = 会使在场件失去最后一个支架</span></h2>
    <div id="impacts"></div>
  </section>

  <section>
    <h2>③ 在办工单 <span class="tag">凭当前单号报拆完；确认仍在原位可撤单</span></h2>
    <div id="orders"></div>
  </section>

  <section>
    <h2>操作日志</h2>
    <div id="log">ready. 可在本页直接领单 / 报完 / 撤单，或前往 /docs 调试全部接口。\n</div>
  </section>
</main>

<script>
const $ = (id) => document.getElementById(id);
function log(msg, ok=true) {
  const el = $('log');
  const t = new Date().toLocaleTimeString();
  el.textContent += `[${t}] ${ok ? '✓' : '✗'} ${msg}\\n`;
  el.scrollTop = el.scrollHeight;
}
async function api(method, path, body) {
  const opt = { method, headers: {'Content-Type':'application/json'} };
  if (body !== undefined) opt.body = JSON.stringify(body);
  const r = await fetch(path, opt);
  let data = null;
  try { data = await r.json(); } catch(e) {}
  if (!r.ok) {
    const msg = (data && (data.detail || (data.error && data.error.message))) || ('HTTP ' + r.status);
    const code = data && data.error && data.error.code;
    const err = new Error(msg + (code ? ` [${code}]` : ''));
    err.data = data; err.status = r.status;
    throw err;
  }
  return data;
}
function esc(s){ return String(s??'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function pills(codes, dangerSet) {
  if (!codes || !codes.length) return '<span class="pill">（无支架 · 落地件）</span>';
  return codes.map(c => `<span class="pill ${dangerSet && dangerSet.has(c)?'danger':''}">${esc(c)}</span>`).join('');
}
async function loadSeed() {
  const el = $('seedstate');
  if (!el) return;
  try {
    const s = await api('GET', '/api/demo/status');
    const st = s.state || {};
    const drift = s.drift || [];
    const driftHtml = drift.length
      ? '<br><span class="pill warn">人工改填/漂移 ' + drift.length + ' 项：' +
        drift.map(d => esc(d.piece_code || d.stand_code) + (d.actual_stand_codes ? ' → [' + d.actual_stand_codes.join(',') + ']' : '')).join('；') + '</span>'
      : '<span class="pill ok">与清单一致（无人工改填漂移）</span>';
    el.innerHTML =
      `<span class="pill ok">清单版本 ${esc(s.manifest_version)}</span> ` +
      `<span class="pill">状态 ${esc(st.status || '—')}</span> ` +
      `<span class="pill">来源 ${esc(st.source || '—')}</span> ` +
      `<span class="muted">指纹 ${esc(String(s.manifest_fingerprint || '').slice(0, 12))} · ` +
      `支架 ${s.counts.stands} · 件 ${s.counts.pieces} · 承托关系 ${s.counts.piece_stand_links}</span>` +
      driftHtml;
  } catch (e) { el.textContent = '样例状态加载失败：' + e.message; }
}
async function seedInstall() {
  if (!confirm('手动安装样例清单？\\n若件号/支架号与现场自建编号冲突，将列出全部冲突并整批退回。')) return;
  try {
    const r = await api('POST', '/api/demo/seed');
    log(r.message || ('样例安装结果：' + r.outcome));
    await loadSeed();
    await loadAll();
  } catch (e) {
    log('装样例被拒：' + e.message, false);
    const details = e.data && e.data.error && e.data.error.details;
    if (details && details.conflicts) {
      const cs = details.conflicts.map(c =>
        `${c.kind === 'stand' ? '支架' : '件'} ${c.code}（台账已有：${c.existing_name || '未命名'}）`).join('；');
      log('冲突明细（整批退回，未写入）：' + cs, false);
    }
    await loadSeed();
  }
}
async function loadAll() {
  try {
    const cl = await api('GET', '/api/checklist');
    const s = cl.summary;
    $('cards').innerHTML = [
      ['可领单件', s.claimable_pieces], ['在办单', s.active_orders],
      ['危险支架', s.danger_stands], ['支架总数', s.stands],
      ['展品总数', s.pieces_total], ['已拆完', s.pieces_dismantled],
      ['清单版本', cl.snapshot.revision],
    ].map(([l,n]) => `<div class="card"><div class="n">${n}</div><div class="l">${l}</div></div>`).join('');

    $('claimable').innerHTML = `<table><thead><tr>
      <th>件编号</th><th>名称</th><th>类型</th><th>登记支架（各自独立承托）</th><th>领单</th></tr></thead><tbody>` +
      cl.claimable_pieces.map(p => `<tr>
        <td><b>${esc(p.piece_code)}</b></td>
        <td>${esc(p.piece_name)}</td>
        <td>${p.floor ? '<span class="pill warn">落地件</span>' : '<span class="pill">上架件</span>'}</td>
        <td>${p.supports.map(x => `<span class="pill ${x.committed_by_orders.length?'active':''}">${esc(x.code)}${x.committed_by_orders.length?' ⏳'+esc(x.committed_by_orders.join(',')):''}</span>`).join('') || '<span class="muted">留空</span>'}
            ${p.single_last_stand ? '<br><span class="pill danger">当前仅剩一副可用支架</span>' : ''}</td>
        <td class="row-actions">
          <button onclick="claim('${esc(p.piece_code)}', null)">直接领单</button>
          ${p.bind_options.filter(o=>o.safe_to_bind).map(o=>`<button class="ghost" title="绑定 ${esc(o.stand_code)}：领单后该支架计入本单占用" onclick="claim('${esc(p.piece_code)}','${esc(o.stand_code)}')">领单并绑 ${esc(o.stand_code)}</button>`).join('')}
          ${p.bind_options.filter(o=>!o.safe_to_bind).map(o=>`<button class="danger-btn" disabled title="${esc(o.would_strand.map(w=>w.message).join('；'))}">绑 ${esc(o.stand_code)} 会致失托</button>`).join('')}
        </td></tr>`).join('') +
      `</tbody></table><p class="muted" style="margin:8px 0 0">快照：${esc(cl.snapshot.mode)}；生成于 ${esc(cl.generated_at)}</p>`;

    const danger = new Set(cl.stand_impacts.filter(x=>x.danger).map(x=>x.stand_code));
    $('impacts').innerHTML = `<table><thead><tr>
      <th>支架</th><th>正在被在办单占用</th><th>直接承托的在场件</th><th>拆除后会失去最后承托的件</th><th>结论</th></tr></thead><tbody>` +
      cl.stand_impacts.map(x => `<tr>
        <td><b>${esc(x.stand_code)}</b><div class="muted">${esc(x.stand_name)}</div></td>
        <td>${x.committed_by_orders.length ? x.committed_by_orders.map(o=>`<span class="pill active">${esc(o)}</span>`).join('') : '<span class="muted">—</span>'}</td>
        <td>${pills(x.would_lose_support)}</td>
        <td>${x.would_strand.length ? x.would_strand.map(v=>`<span class="pill danger">${esc(v.piece_code)}</span>`).join('') : '<span class="pill ok">无</span>'}</td>
        <td>${x.danger ? `<span class="pill danger">⚠ ${esc(x.headline)}</span>` : `<span class="pill ok">安全</span>`}</td>
      </tr>`).join('') + `</tbody></table>`;

    const orders = await api('GET', '/api/orders?status=active');
    $('orders').innerHTML = orders.length ? `<table><thead><tr>
      <th>单号</th><th>件</th><th>绑定支架</th><th>工人</th><th>状态</th><th>操作</th></tr></thead><tbody>` +
      orders.map(o => `<tr>
        <td><b>${esc(o.order_no)}</b></td>
        <td>${esc(o.piece?.code)} ${esc(o.piece?.name||'')}</td>
        <td>${o.stand ? `<span class="pill active">${esc(o.stand.code)}</span>` : '<span class="muted">未绑定</span>'}</td>
        <td>${esc(o.worker||'—')}</td>
        <td><span class="pill active">${esc(o.status_label)}</span></td>
        <td class="row-actions">
          <button onclick="completeOrder('${esc(o.order_no)}')">报拆完</button>
          <button class="danger-btn" onclick="cancelOrder('${esc(o.order_no)}')">确认原位·撤单</button>
        </td></tr>`).join('') + `</tbody></table>`
      : '<p class="muted">当前没有在办工单。</p>';
    log('清单已刷新（revision=' + s.revision + '）');
    loadSeed();
  } catch(e) { log('加载失败：' + e.message, false); }
}
async function claim(pieceCode, standCode) {
  const worker = prompt('领单工人/班组（可留空）：', '演示工人') || '';
  const body = { piece_code: pieceCode, worker };
  if (standCode) body.stand_code = standCode;
  try {
    const o = await api('POST', '/api/orders', body);
    log(`领单成功：${o.order_no} → 件 ${pieceCode}${standCode ? '，绑定支架 ' + standCode : ''}`);
    await loadAll();
  } catch(e) { log('领单被拒：' + e.message, false); await loadAll(); }
}
async function completeOrder(no) {
  const worker = prompt('报拆完工人（可留空）：', '演示工人') || '';
  try { await api('POST', `/api/orders/${encodeURIComponent(no)}/complete`, { worker });
    log(`报拆完成功：${no}`); await loadAll();
  } catch(e) { log(`报拆完退回：${e.message}`, false); }
}
async function cancelOrder(no) {
  if (!confirm(`确认件 ${no} 对应展品仍在原位？确认后撤单并恢复支架资格。`)) return;
  try { await api('POST', `/api/orders/${encodeURIComponent(no)}/cancel`, { confirm_in_place: true });
    log(`撤单成功：${no}，支架资格已恢复`); await loadAll();
  } catch(e) { log(`撤单退回：${e.message}`, false); }
}
loadAll();
setInterval(() => { if (!document.hidden) loadAll(); }, 6000);
</script>
</body>
</html>
"""


def create_app(db_path: str | None = None, seed_demo_flag: bool | None = None) -> FastAPI:
    db = Database(db_path if db_path is not None else str(config.DB_PATH))
    do_seed = config.SEED_DEMO if seed_demo_flag is None else seed_demo_flag
    # 样例生命周期引导：SEED_DEMO=true 也只在首次建库自动装；已有卷（含升级前
    # SQLite 卷）只识别状态、绝不补写关系，避免重启把人工改填“改回去”。
    bootstrap = seed.bootstrap_on_startup(db, do_seed)

    app = FastAPI(
        title=config.APP_TITLE,
        description=config.APP_DESCRIPTION,
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )
    app.state.db = db
    app.state.seed_bootstrap = bootstrap
    register_exception_handlers(app)

    def get_db(request: Request) -> Database:
        return request.app.state.db

    # ---------------- 元信息 / 健康 / 演示页 ----------------

    @app.get("/healthz", tags=["元信息"], summary="健康检查（含 SQLite 连通性）")
    def healthz() -> dict[str, Any]:
        with db.read_snapshot() as conn:
            conn.execute("SELECT 1").fetchone()
        return {
            "ok": True,
            "status": "healthy",
            "service": config.APP_TITLE,
            "version": __version__,
            "db_path": str(db.path),
            "time": services._now_iso(),
        }

    @app.get("/", include_in_schema=False)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(DASHBOARD_HTML)

    @app.get("/api/meta", tags=["元信息"], summary="服务与接口说明")
    def meta() -> dict[str, Any]:
        return {
            "service": config.APP_TITLE,
            "version": __version__,
            "workflow": ["登记支架与件", "GET /api/checklist 看开拆清单",
                         "POST /api/orders 领单", "POST /api/orders/{no}/complete 报拆完",
                         "POST /api/orders/{no}/cancel 撤单"],
            "docs": "/docs",
        }

    # ---------------- 支架登记 ----------------

    @app.get("/api/stands", tags=["登记"], summary="列出全部支架")
    def get_stands(db: Database = Depends(get_db)) -> dict[str, Any]:
        return {"stands": services.list_stands(db)}

    @app.post("/api/stands", status_code=201, tags=["登记"], summary="登记一副支架")
    def post_stand(payload: StandIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.register_stand(db, payload)

    @app.get("/api/stands/{stand_code}", tags=["登记"], summary="查询单副支架")
    def get_stand(stand_code: str, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.get_stand(db, stand_code)

    # ---------------- 展品件登记 ----------------

    @app.get("/api/pieces", tags=["登记"], summary="列出展品件（可按状态过滤）")
    def get_pieces(
        status: str | None = Query(default=None, description="in_place / active / done"),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return {"pieces": services.list_pieces(db, status)}

    @app.post("/api/pieces", status_code=201, tags=["登记"],
              summary="按件登记已就位展品及其独立承托支架（落地件 stand_codes 留空）")
    def post_piece(payload: PieceIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.register_piece(db, payload)

    @app.put("/api/pieces/{code}", tags=["登记"], summary="重新登记/修改一件的承托支架集合")
    def put_piece(code: str, payload: PieceIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        if payload.code != code:
            raise APIError(400, "CODE_MISMATCH", "路径编号与请求体 code 不一致")
        return services.update_piece(db, code, payload)

    @app.get("/api/pieces/{code}", tags=["登记"], summary="查询单件及其承托关系")
    def get_piece(code: str, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.get_piece(db, code)

    # 常见命名别名：展品件 = items / exhibits；支架 = supports。
    for alias_path, fn, oid, summary in (
        ("/api/items", post_piece, "post_item_alias", "按件登记（/api/pieces 别名）"),
        ("/api/exhibits", post_piece, "post_exhibit_alias", "按件登记（/api/pieces 别名）"),
        ("/api/supports", post_stand, "post_support_alias", "登记支架（/api/stands 别名）"),
    ):
        app.add_api_route(
            alias_path, fn, methods=["POST"], status_code=201,
            tags=["登记"], summary=summary, operation_id=oid,
        )
    app.add_api_route("/api/items", get_pieces, methods=["GET"], tags=["登记"],
                      summary="列出展品件（别名）", operation_id="get_items_alias")
    app.add_api_route("/api/exhibits", get_pieces, methods=["GET"], tags=["登记"],
                      summary="列出展品件（别名）", operation_id="get_exhibits_alias")
    app.add_api_route("/api/items/{code}", get_piece, methods=["GET"], tags=["登记"],
                      summary="查询单件（别名）", operation_id="get_item_alias")
    app.add_api_route("/api/exhibits/{code}", get_piece, methods=["GET"], tags=["登记"],
                      summary="查询单件（别名）", operation_id="get_exhibit_alias")
    app.add_api_route("/api/supports", get_stands, methods=["GET"], tags=["登记"],
                      summary="列出支架（别名）", operation_id="get_supports_alias")
    app.add_api_route("/api/supports/{stand_code}", get_stand, methods=["GET"], tags=["登记"],
                      summary="查询支架（别名）", operation_id="get_support_alias")

    # ---------------- 开拆清单 ----------------

    def checklist_endpoint(db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.build_checklist(db)

    app.add_api_route(
        "/api/checklist", checklist_endpoint, methods=["GET"],
        tags=["开拆清单"], summary="开拆清单：可领单的件 + 拆支架失托标注（单快照）",
    )
    for alias in ("/api/teardown-checklist", "/api/opening-list", "/api/开拆清单"):
        app.add_api_route(
            alias, checklist_endpoint, methods=["GET"],
            tags=["开拆清单"], summary="开拆清单（别名路径）",
        )

    # ---------------- 工单：领单 ----------------

    def claim_endpoint(payload: ClaimIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.claim_order(db, payload)

    app.add_api_route(
        "/api/orders", claim_endpoint, methods=["POST"], status_code=201,
        tags=["工单"], summary="领单/发单：为原位件开立在办工单（并发按入账状态核对）",
    )
    for alias in ("/api/orders/claim", "/api/claims"):
        app.add_api_route(
            alias, claim_endpoint, methods=["POST"], status_code=201,
            tags=["工单"], summary="领单（别名路径）",
        )

    @app.get("/api/orders", tags=["工单"], summary="列出工单（可按状态/件过滤）")
    def get_orders(
        status: str | None = Query(default=None),
        piece_code: str | None = Query(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return {"orders": services.list_orders(db, status, piece_code)}

    # 工单的英文资源别名。
    app.add_api_route("/api/work-orders", claim_endpoint, methods=["POST"], status_code=201,
                      tags=["工单"], summary="领单（/api/orders 别名）",
                      operation_id="post_work_order_alias")
    app.add_api_route("/api/work-orders", get_orders, methods=["GET"], tags=["工单"],
                      summary="列出工单（别名）", operation_id="get_work_orders_alias")

    @app.get("/api/orders/{order_no}", tags=["工单"], summary="按单号查询工单")
    def get_order(order_no: str, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.get_order(db, order_no)

    # ---------------- 工单：报拆完 / 撤单 ----------------

    @app.post("/api/orders/{order_no}/complete", tags=["工单"],
              summary="工人凭当前单号报拆完（旧单/已关闭单回报退回）")
    def complete_endpoint(
        order_no: str,
        payload: WorkerNoteIn | None = Body(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return services.complete_order(
            db, order_no,
            worker=(payload.worker if payload else ""),
            note=(payload.note if payload else ""),
        )

    @app.post("/api/orders/{order_no}/finish", tags=["工单"], summary="报拆完（英文别名）")
    def finish_alias(
        order_no: str,
        payload: WorkerNoteIn | None = Body(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return services.complete_order(
            db, order_no,
            worker=(payload.worker if payload else ""),
            note=(payload.note if payload else ""),
        )

    @app.post("/api/orders/{order_no}/cancel", tags=["工单"],
              summary="确认该件仍在原位后撤单：恢复支架资格，可重新领单")
    def cancel_endpoint(
        order_no: str,
        payload: CancelIn | None = Body(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return services.cancel_order(db, order_no, payload)

    @app.post("/api/orders/{order_no}/withdraw", tags=["工单"], summary="撤单（英文别名）")
    def withdraw_alias(
        order_no: str,
        payload: CancelIn | None = Body(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return services.cancel_order(db, order_no, payload)

    @app.post("/api/orders/report-complete", tags=["工单"],
              summary="按 body 中的单号报拆完")
    def report_complete(body: OrderReportIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.complete_order(db, body.order_no, body.worker, body.note)

    @app.post("/api/orders/report-cancel", tags=["工单"],
              summary="按 body 中的单号撤单")
    def report_cancel(body: OrderCancelIn, db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.cancel_order(
            db,
            body.order_no,
            CancelIn(
                worker=body.worker,
                reason=body.reason,
                confirm_in_place=body.confirm_in_place,
            ),
        )

    # ---------------- 记录 / 全量状态 / 运维 ----------------

    @app.get("/api/audit", tags=["撤展记录"], summary="单场撤展审计事件流")
    def get_audit(limit: int = Query(default=100, ge=1, le=500),
                  db: Database = Depends(get_db)) -> dict[str, Any]:
        return {"events": services.list_audit(db, limit)}

    @app.get("/api/state", tags=["撤展记录"], summary="全量台账快照（支架/件/工单/审计）")
    def get_state(db: Database = Depends(get_db)) -> dict[str, Any]:
        return services.full_state(db)

    # ---------------- 样例清单：状态 / 手动装样例 / 清场 ----------------

    @app.get("/api/demo/status", tags=["运维"],
             summary="样例清单版本与安装状态（含人工改填漂移只读核对）")
    def demo_status(db: Database = Depends(get_db)) -> dict[str, Any]:
        return seed.demo_status(db, seed_demo_env=config.SEED_DEMO)

    @app.post("/api/demo/seed", tags=["运维"],
              summary="手动装样例：按清单核对件号/支架号，冲突整批退回，无冲突一次装齐")
    def demo_seed(db: Database = Depends(get_db)) -> dict[str, Any]:
        """手动安装版本化演示清单。

        - 台账已完整装过该清单：返回 200 `outcome=already_installed` 与清单版本，
          **不做任何写入**，保留人工改填的承托结果；
        - 清单中的件号/支架号与现场已登记编号撞号：返回 409
          `DEMO_MANIFEST_CONFLICT`，`error.details.conflicts` 列出全部冲突，
          整批退回（一条样例都不写入）；
        - 无冲突：单个事务内一次装齐 4 副支架 / 5 个件 / 7 条承托关系，
          返回 `outcome=installed` 与 `manifest_version`。
        """
        return seed.install_demo_manifest(db)

    @app.post("/api/admin/reset", tags=["运维"],
              summary="清空单场记录；可选回填样例（demo，默认）或留空（empty，重启仍空）")
    def admin_reset(
        payload: ResetIn | None = Body(default=None),
        confirm: bool = Query(default=False, description="必须为 true 才执行清场"),
        seed_mode: str | None = Query(
            default=None,
            description="清场后样例处理：demo=回填样例；empty=留空。也可在 JSON 体传 seed_mode/mode",
        ),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        payload = payload or ResetIn()
        if not (payload.confirm or confirm):
            raise APIError(
                400,
                "CONFIRM_REQUIRED",
                "重置会清空该场全部登记与工单；请在 JSON 体传 {\"confirm\": true} 或加 ?confirm=true",
            )
        mode = seed.resolve_reset_mode(payload, seed_mode)
        return seed.reset_ledger(db, mode)

    return app


# 供 `uvicorn app.main:app` 使用的默认应用（路径/种子由环境变量决定）。
app = create_app()
