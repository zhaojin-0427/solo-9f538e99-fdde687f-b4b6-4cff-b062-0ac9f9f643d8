#!/usr/bin/env python3
"""种子清单生命周期 · 真实进程 + HTTP 端到端验证（仅标准库）。

与 scripts/self_test.py 的区别：本脚本会**实际启停 uvicorn 子进程**，
覆盖“同一 SQLite 卷重启”这一关键路径，并逐项验证本轮修复契约：

R. 升级前旧卷（脚本用 sqlite3 直接构造无 app_meta 的旧样例卷）：
   新代码启动 → 识别为 legacy_recognized 且不改动数据；
   PUT P-01 只留 S-B → 绑 S-B 领单 409 LAST_SUPPORT_LOST；
   停服 → 用同一卷重启 → P-01 仍只有 S-B（S-A 不复活），同一领单仍 409；
   POST /api/demo/seed → already_installed + 清单版本 + drift 点名 P-01；
   /docs 可打开。
E. 清场留空持久化：首次建库 SEED_DEMO=true 自动装 → reset seed_mode=empty
   → 重启后仍为空 → 手动装样例一次装齐 4/5/7 → 再调提示已装且人工改填保留。
C. 冲突整批退回：SEED_DEMO=false 全新库，现场自建 S-A / P-01 后手动装样例
   → 409 DEMO_MANIFEST_CONFLICT 列出全部冲突；现场数据原样、样例一条未写入。
M. SEED_DEMO=false 全新库手动装：无冲突一次装齐，重复调用幂等已装。

用法：
    .venv/bin/python scripts/verify_seed_lifecycle.py
可选参数：--keep-runtime 保留运行目录（默认保留，路径写入报告）。
退出码 0 = 全部检查通过。结构化报告：test-results/seed_lifecycle_report.json。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULT_DIR = ROOT / "test-results"
RUNTIME_ROOT = RESULT_DIR / "seed-runtime"
REPORT_PATH = RESULT_DIR / "seed_lifecycle_report.json"

checks: list[dict] = []
log_lines: list[str] = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail and not ok else ""),
          flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def request(method: str, base: str, path: str, body: dict | None = None, timeout: int = 30):
    url = f"{base}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 {url}: {exc.reason}") from exc


def err_code(payload: dict | None) -> str | None:
    return payload.get("error", {}).get("code") if isinstance(payload, dict) and isinstance(
        payload.get("error"), dict
    ) else None


class Server:
    def __init__(self, db_path: Path, seed_demo: str, port: int, runtime_dir: Path, tag: str):
        self.db_path = db_path
        self.seed_demo = seed_demo
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.log_path = runtime_dir / f"server-{tag}.log"
        self.proc: subprocess.Popen | None = None
        self._log_fh = None

    def start(self) -> None:
        env = dict(os.environ)
        env.update(
            {
                "TEARDOWN_DB": str(self.db_path),
                "SEED_DEMO": self.seed_demo,
                "PORT": str(self.port),
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": str(ROOT),
            }
        )
        self._log_fh = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(ROOT), env=env, stdout=self._log_fh, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 45
        last_err = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"uvicorn 提前退出 code={self.proc.returncode}，见 {self.log_path}")
            try:
                status, _ = request("GET", self.base, "/healthz", timeout=3)
                if status == 200:
                    log(f"服务就绪：{self.base} db={self.db_path.name} SEED_DEMO={self.seed_demo}")
                    return
            except RuntimeError as exc:
                last_err = str(exc)
            time.sleep(0.5)
        self.stop()
        raise RuntimeError(f"服务 45s 未就绪：{last_err}；日志 {self.log_path}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            log(f"服务已停止（port={self.port}）")
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None
        self.proc = None
        # 给 SQLite/WAL 文件句柄释放一点时间
        time.sleep(0.4)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()


def build_legacy_volume(path: Path) -> None:
    """用标准库构造升级前旧版卷：旧表结构 + 完整旧样例，且没有 app_meta 表。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    con = sqlite3.connect(str(path))
    try:
        con.executescript(
            """
            CREATE TABLE stands (
              id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
              name TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT (datetime('now')));
            CREATE TABLE pieces (
              id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
              name TEXT NOT NULL DEFAULT '', floor INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'in_place',
              registered_at TEXT NOT NULL DEFAULT (datetime('now')),
              updated_at TEXT NOT NULL DEFAULT (datetime('now')));
            CREATE TABLE piece_stands (
              piece_id INTEGER NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
              stand_id INTEGER NOT NULL REFERENCES stands(id) ON DELETE CASCADE,
              PRIMARY KEY (piece_id, stand_id)) WITHOUT ROWID;
            CREATE TABLE orders (
              id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE,
              piece_id INTEGER NOT NULL REFERENCES pieces(id),
              stand_id INTEGER REFERENCES stands(id), worker TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'active', claim_note TEXT NOT NULL DEFAULT '',
              confirmed_in_place INTEGER NOT NULL DEFAULT 0, cancel_reason TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT (datetime('now')),
              claimed_at TEXT NOT NULL DEFAULT (datetime('now')), closed_at TEXT);
            CREATE TABLE audit_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
              entity_type TEXT NOT NULL DEFAULT '', entity_code TEXT NOT NULL DEFAULT '',
              order_no TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL DEFAULT (datetime('now')));
            CREATE TABLE counters (key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0);
            INSERT INTO counters(key, value) VALUES ('revision', 1), ('order_seq', 0);
            """
        )
        stands = [
            ("S-A", "主承托架 A", "展厅中央，承重主架"),
            ("S-B", "辅承托架 B", "与 S-A 互为独立冗余"),
            ("S-C", "独立支架 C", "东侧展区"),
            ("S-D", "壁挂/托架 D", "北侧展区"),
        ]
        pieces = [
            ("P-01", "青铜鼎", 0, ["S-A", "S-B"]),
            ("P-02", "青瓷莲瓶", 0, ["S-A"]),
            ("P-03", "石雕坐佛", 0, ["S-C", "S-D"]),
            ("P-04", "铸铜落地雕塑", 1, []),
            ("P-05", "漆木盘", 0, ["S-B", "S-C"]),
        ]
        ids: dict[str, int] = {}
        for code, name, note in stands:
            cur = con.execute("INSERT INTO stands(code,name,note) VALUES(?,?,?)", (code, name, note))
            ids[code] = cur.lastrowid
        for code, name, floor, scodes in pieces:
            cur = con.execute(
                "INSERT INTO pieces(code,name,floor,status) VALUES(?,?,?,'in_place')",
                (code, name, floor),
            )
            pid = cur.lastrowid
            for sc in scodes:
                con.execute(
                    "INSERT INTO piece_stands(piece_id,stand_id) VALUES(?,?)", (pid, ids[sc])
                )
        con.execute(
            "INSERT INTO audit_events(action,entity_type,entity_code,detail) "
            "VALUES('SCENE_SEEDED','scene','DEMO-EXHIBITION-01','{}')"
        )
        con.commit()
    finally:
        con.close()


def get_json(base: str, path: str):
    return request("GET", base, path)


def scenario_legacy_restart(runtime: Path) -> None:
    log("=" * 74)
    log("R 组：升级前旧卷 + 改填 P-01 只留 S-B + 同卷重启")
    log("=" * 74)
    db = runtime / "legacy-volume.db"
    build_legacy_volume(db)
    log(f"已构造升级前旧卷（无 app_meta）：{db}")

    port = free_port()
    with Server(db, "true", port, runtime, "R1") as srv:
        st, status_body = get_json(srv.base, "/api/demo/status")
        check("R.1 新代码启动旧卷后 /api/demo/status 200", st == 200, f"status={st}")
        state = (status_body or {}).get("state", {})
        check("R.2 旧卷被识别为 installed / legacy_recognized / demo-v2",
              state.get("status") == "installed"
              and state.get("source") == "legacy_recognized"
              and status_body.get("manifest_version") == "demo-v2",
              f"state={state}")
        st, p01 = get_json(srv.base, "/api/pieces/P-01")
        check("R.3 旧卷 P-01 初始承托为 [S-A, S-B]（数据未被改动）",
              st == 200 and p01.get("stand_codes") == ["S-A", "S-B"], f"p01={p01.get('stand_codes')}")

        st, r = request("PUT", srv.base, "/api/pieces/P-01",
                        {"code": "P-01", "name": "青铜鼎", "floor": False, "stand_codes": ["S-B"]})
        check("R.4 人工改填 P-01 只留 S-B → 200", st == 200, f"status={st} body={r}")

        st, claim = request("POST", srv.base, "/api/orders",
                            {"piece_code": "P-01", "stand_code": "S-B", "worker": "R 组甲"})
        check("R.5 改填后绑 S-B 领单被拒 409 LAST_SUPPORT_LOST",
              st == 409 and err_code(claim) == "LAST_SUPPORT_LOST",
              f"status={st} code={err_code(claim)}")

        try:
            with urllib.request.urlopen(f"{srv.base}/docs", timeout=10) as resp:
                html = resp.read().decode("utf-8", "replace")
            check("R.6 首次启动后 /docs 返回 Swagger HTML",
                  resp.status == 200 and "swagger" in html.lower(), f"status={resp.status}")
        except Exception as exc:  # noqa: BLE001
            check("R.6 首次启动后 /docs 返回 Swagger HTML", False, str(exc))

    # —— 关键：同一卷重启（新进程）——
    port2 = free_port()
    with Server(db, "true", port2, runtime, "R2-restart") as srv2:
        st, p01 = get_json(srv2.base, "/api/pieces/P-01")
        check("R.7 重启后 P-01 仍只有 S-B（样例未把 S-A 加回）",
              st == 200 and p01.get("stand_codes") == ["S-B"], f"stand_codes={p01.get('stand_codes')}")

        st, claim = request("POST", srv2.base, "/api/orders",
                            {"piece_code": "P-01", "stand_code": "S-B", "worker": "R 组甲"})
        check("R.8 重启后同一领单请求仍被拒 409 LAST_SUPPORT_LOST",
              st == 409 and err_code(claim) == "LAST_SUPPORT_LOST",
              f"status={st} code={err_code(claim)} body={json.dumps(claim, ensure_ascii=False)[:300]}")

        st, seed = request("POST", srv2.base, "/api/demo/seed")
        check("R.9 重启后手动装样例提示 already_installed 且回显 demo-v2",
              st == 200 and isinstance(seed, dict) and seed.get("outcome") == "already_installed"
              and seed.get("manifest_version") == "demo-v2",
              f"status={st} body={json.dumps(seed, ensure_ascii=False)[:300]}")

        st, p01 = get_json(srv2.base, "/api/pieces/P-01")
        check("R.10 已装提示后人工改填结果仍保留",
              st == 200 and p01.get("stand_codes") == ["S-B"], f"stand_codes={p01.get('stand_codes')}")

        st, status_body = get_json(srv2.base, "/api/demo/status")
        drift_pieces = {d.get("piece_code") for d in status_body.get("drift", [])}
        check("R.11 /api/demo/status 的 drift 点名 P-01 人工改填",
              st == 200 and "P-01" in drift_pieces, f"drift={status_body.get('drift')}")

        # /docs 内容核对（直接取 HTML）
        try:
            with urllib.request.urlopen(f"{srv2.base}/docs", timeout=10) as resp:
                html = resp.read().decode("utf-8", "replace")
            check("R.12 /docs 返回 Swagger HTML", resp.status == 200 and "swagger" in html.lower(),
                  f"status={resp.status}")
        except Exception as exc:  # noqa: BLE001
            check("R.12 /docs 返回 Swagger HTML", False, str(exc))


def scenario_empty_reset(runtime: Path) -> None:
    log("=" * 74)
    log("E 组：首次建库自动装 → 清场留空 → 重启仍空 → 手动一次装齐 → 幂等已装")
    log("=" * 74)
    db = runtime / "empty-reset.db"
    port = free_port()
    with Server(db, "true", port, runtime, "E1-auto") as srv:
        st, st_body = get_json(srv.base, "/api/demo/status")
        check("E.1 SEED_DEMO=true 首次建库自动安装",
              st == 200 and st_body.get("state", {}).get("status") == "installed"
              and st_body.get("state", {}).get("source") == "auto_first_create",
              f"state={st_body.get('state')}")
        st, cl = get_json(srv.base, "/api/checklist")
        check("E.2 自动样例清单 5 件 / 4 支架 / S-A 危险",
              cl.get("summary", {}).get("pieces_total") == 5
              and cl.get("summary", {}).get("stands") == 4
              and cl.get("summary", {}).get("danger_stands") == 1,
              f"summary={cl.get('summary')}")

        st, reset = request("POST", srv.base, "/api/admin/reset",
                            {"confirm": True, "seed_mode": "empty"})
        check("E.3 清场并选择留空 → 200 mode=empty seeded=false",
              st == 200 and reset.get("mode") == "empty" and reset.get("seeded") is False,
              f"status={st} body={reset}")
        st, pieces = get_json(srv.base, "/api/pieces")
        check("E.4 清场后台账为空", st == 200 and pieces.get("pieces") == [], f"pieces={pieces}")
        st, st_body = get_json(srv.base, "/api/demo/status")
        check("E.5 状态持久化为 empty", st_body.get("state", {}).get("status") == "empty",
              f"state={st_body.get('state')}")

    port2 = free_port()
    with Server(db, "true", port2, runtime, "E2-restart-empty") as srv:
        st, pieces = get_json(srv.base, "/api/pieces")
        check("E.6 留空选择后重启（SEED_DEMO=true）台账仍为空",
              st == 200 and pieces.get("pieces") == [], f"pieces={pieces}")
        st, st_body = get_json(srv.base, "/api/demo/status")
        check("E.7 重启后状态仍为 empty（未被自动种子填回）",
              st_body.get("state", {}).get("status") == "empty", f"state={st_body.get('state')}")

        st, seed = request("POST", srv.base, "/api/demo/seed")
        check("E.8 手动装样例无冲突一次装齐 4/5/7",
              st == 200 and seed.get("outcome") == "installed"
              and seed.get("installed") == {"stands_inserted": 4, "pieces_inserted": 5,
                                            "relations_inserted": 7},
              f"status={st} body={json.dumps(seed, ensure_ascii=False)[:300]}")

        st, again = request("POST", srv.base, "/api/demo/seed")
        check("E.9 再次调用提示 already_installed 且版本一致",
              st == 200 and again.get("outcome") == "already_installed"
              and again.get("manifest_version") == "demo-v2", f"body={again}")

        st, _ = request("PUT", srv.base, "/api/pieces/P-01",
                        {"code": "P-01", "name": "青铜鼎", "stand_codes": ["S-B"]})
        check("E.10 人工改填 P-01 只留 S-B 成功", st == 200, f"status={st}")
        st, again2 = request("POST", srv.base, "/api/demo/seed")
        st, p01 = get_json(srv.base, "/api/pieces/P-01")
        check("E.11 已装状态下再调不覆盖人工改填",
              again2.get("outcome") == "already_installed" and p01.get("stand_codes") == ["S-B"],
              f"seed={again2.get('outcome')} p01={p01.get('stand_codes')}")


def scenario_conflict(runtime: Path) -> None:
    log("=" * 74)
    log("C 组：现场自建编号撞清单 → 列出冲突、整批退回")
    log("=" * 74)
    db = runtime / "conflict.db"
    port = free_port()
    with Server(db, "false", port, runtime, "C1") as srv:
        st, st_body = get_json(srv.base, "/api/demo/status")
        check("C.1 SEED_DEMO=false 全新库启动后为空",
              st == 200 and st_body.get("state", {}).get("status") == "empty",
              f"state={st_body.get('state')}")

        st, _ = request("POST", srv.base, "/api/stands",
                        {"code": "S-A", "name": "现场自建主架", "note": "现场编号"})
        check("C.2 现场登记支架 S-A（撞清单号）", st == 201, f"status={st}")
        st, _ = request("POST", srv.base, "/api/pieces",
                        {"code": "P-01", "name": "现场自建鼎", "stand_codes": ["S-A"]})
        check("C.3 现场登记件 P-01（撞清单号并挂到自建 S-A）", st == 201, f"status={st}")

        st, seed = request("POST", srv.base, "/api/demo/seed")
        check("C.4 手动装样例被拒 409 DEMO_MANIFEST_CONFLICT",
              st == 409 and err_code(seed) == "DEMO_MANIFEST_CONFLICT",
              f"status={st} code={err_code(seed)}")
        details = (seed or {}).get("error", {}).get("details", {})
        conflicts = details.get("conflicts", [])
        codes = {c.get("code") for c in conflicts}
        check("C.5 冲突清单同时列出 S-A（支架）与 P-01（件）",
              details.get("batch_rejected") is True and {"S-A", "P-01"} <= codes,
              f"details={json.dumps(details, ensure_ascii=False)[:500]}")
        sa = next((c for c in conflicts if c.get("code") == "S-A"), {})
        p01c = next((c for c in conflicts if c.get("code") == "P-01"), {})
        check("C.6 冲突条目带台账既有名称/登记信息",
              sa.get("existing_name") == "现场自建主架"
              and p01c.get("existing_name") == "现场自建鼎",
              f"sa={sa} p01={p01c}")

        st, pieces = get_json(srv.base, "/api/pieces")
        st2, stands = get_json(srv.base, "/api/stands")
        check("C.7 整批退回：件仍只有现场 P-01、支架仍只有现场 S-A",
              [p["code"] for p in pieces.get("pieces", [])] == ["P-01"]
              and [s["code"] for s in stands.get("stands", [])] == ["S-A"],
              f"pieces={[p['code'] for p in pieces.get('pieces', [])]} "
              f"stands={[s['code'] for s in stands.get('stands', [])]}")
        st, p01 = get_json(srv.base, "/api/pieces/P-01")
        check("C.8 现场 P-01 的登记与承托关系未被改动",
              p01.get("name") == "现场自建鼎" and p01.get("stand_codes") == ["S-A"],
              f"p01={p01.get('name')} {p01.get('stand_codes')}")

        st, seed2 = request("POST", srv.base, "/api/demo/seed")
        check("C.9 冲突未解决时重复调用结果一致（仍 409、不部分装入）",
              st == 409 and err_code(seed2) == "DEMO_MANIFEST_CONFLICT", f"status={st}")


def scenario_clean_manual(runtime: Path) -> None:
    log("=" * 74)
    log("M 组：SEED_DEMO=false 全新库手动装样例：无冲突一次装齐 + 幂等")
    log("=" * 74)
    db = runtime / "clean-manual.db"
    port = free_port()
    with Server(db, "false", port, runtime, "M1") as srv:
        st, seed = request("POST", srv.base, "/api/demo/seed")
        check("M.1 手动装样例 200 installed，计数 4/5/7",
              st == 200 and seed.get("outcome") == "installed"
              and seed.get("installed") == {"stands_inserted": 4, "pieces_inserted": 5,
                                            "relations_inserted": 7},
              f"status={st} body={json.dumps(seed, ensure_ascii=False)[:300]}")
        st, cl = get_json(srv.base, "/api/checklist")
        check("M.2 清单语义正确：5 可领件、S-A 危险（P-02 唯一支架）",
              cl.get("summary", {}).get("claimable_pieces") == 5
              and next(x for x in cl["stand_impacts"] if x["stand_code"] == "S-A")["danger"] is True,
              f"summary={cl.get('summary')}")
        st, again = request("POST", srv.base, "/api/demo/seed")
        check("M.3 重复手动安装 → already_installed",
              st == 200 and again.get("outcome") == "already_installed", f"body={again}")


def main() -> int:
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    runtime = RUNTIME_ROOT / f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}"
    runtime.mkdir(parents=True, exist_ok=True)
    log(f"种子生命周期验证开始 tag={tag}；运行目录 {runtime}")
    started = time.time()

    try:
        scenario_legacy_restart(runtime)
        scenario_empty_reset(runtime)
        scenario_conflict(runtime)
        scenario_clean_manual(runtime)
    except Exception as exc:  # noqa: BLE001
        check("脚本级异常", False, f"{exc.__class__.__name}: {exc}")
        import traceback
        log(traceback.format_exc())

    passed = sum(1 for c in checks if c["ok"])
    total = len(checks)
    report = {
        "tag": tag,
        "runtime_dir": str(runtime),
        "elapsed_seconds": round(time.time() - started, 2),
        "passed": passed,
        "total": total,
        "all_passed": passed == total,
        "checks": checks,
        "log": log_lines,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log("=" * 74)
    log(f"种子生命周期验证结果：{passed}/{total} 通过，耗时 {report['elapsed_seconds']}s")
    log(f"报告：{REPORT_PATH}")
    log(f"服务器日志与卷文件保留在：{runtime}")
    log("=" * 74)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
