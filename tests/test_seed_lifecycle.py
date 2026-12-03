"""样例清单生命周期回归（本轮修复的核心契约）。

覆盖任务要求：
- SEED_DEMO=true 只在首次建库自动装样例；
- 人工把 P-01 改填为只留 S-B 后，绑 S-B 领单被拒；同一卷重启后 S-A 不得复活，
  同一请求仍被拒（旧实现会在每次启动补写 P-01↔S-A，导致重启后领单成功）；
- 清场可选回填 demo 或留空 empty；选留空后重启仍为空；
- 手动装样例按清单核对件号/支架号：撞上现场自建编号 → 409 列出全部冲突、整批退回；
  无冲突 → 一次装齐；已完整装过 → 提示已装并保留人工改填与清单版本；
- 升级前（无 app_meta 标记的）SQLite 卷按旧版已装样例识别，不改动数据。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app


@pytest.fixture()
def db_path(tmp_path) -> str:
    return str(tmp_path / "seed_lifecycle.db")


def _meta(path: str) -> dict[str, str]:
    con = sqlite3.connect(path)
    try:
        return {r[0]: r[1] for r in con.execute("SELECT key, value FROM app_meta")}
    finally:
        con.close()


def _build_legacy_volume(path: str) -> str:
    """构造一个“升级前旧版代码创建”的 SQLite 卷：有完整旧样例数据，但无 app_meta。"""
    db = Database(path)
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
    with db.write_tx() as conn:
        # 旧版 schema 没有 app_meta：删掉建库时补建的表，模拟升级前卷。
        conn.execute("DROP TABLE IF EXISTS app_meta")
        stand_ids: dict[str, int] = {}
        for code, name, note in stands:
            cur = conn.execute(
                "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)", (code, name, note)
            )
            stand_ids[code] = int(cur.lastrowid)
        for code, name, floor, scodes in pieces:
            cur = conn.execute(
                "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
                (code, name, floor),
            )
            pid = int(cur.lastrowid)
            for sc in scodes:
                conn.execute(
                    "INSERT INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                    (pid, stand_ids[sc]),
                )
        conn.execute("UPDATE counters SET value = 1 WHERE key = 'revision'")
        conn.execute(
            "INSERT INTO audit_events(action, entity_type, entity_code, detail) "
            "VALUES ('SCENE_SEEDED', 'scene', 'DEMO-EXHIBITION-01', '{}')"
        )
    return path


# ---------------------------------------------------------------------------
# 首次建库自动装 / 重启不回写人工改填（任务叙述的主缺陷回归）
# ---------------------------------------------------------------------------

def test_first_create_with_seed_auto_installs_manifest(db_path):
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c:
        r = c.get("/api/demo/status")
        assert r.status_code == 200, r.text
        s = r.json()
        assert s["manifest_version"] == "demo-v2"
        assert s["state"]["status"] == "installed"
        assert s["state"]["source"] == "auto_first_create"
        cl = c.get("/api/checklist").json()
        assert cl["summary"]["stands"] == 4
        assert cl["summary"]["pieces_total"] == 5
        assert cl["summary"]["danger_stands"] == 1  # S-A → P-02
    meta = _meta(db_path)
    assert meta["demo.status"] == "installed"
    assert meta["demo.manifest_version"] == "demo-v2"
    assert meta["demo.source"] == "auto_first_create"


def test_p01_edit_survives_restart_and_sb_claim_still_rejected(db_path):
    # 第一次启动：首次建库自动装样例。
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c1:
        r = c1.put(
            "/api/pieces/P-01",
            json={"code": "P-01", "name": "青铜鼎", "floor": False, "stand_codes": ["S-B"]},
        )
        assert r.status_code == 200, r.text
        assert c1.get("/api/pieces/P-01").json()["stand_codes"] == ["S-B"]

        # 改填后 P-01 只剩 S-B；领单绑 S-B 会让 P-01 自身失去最后承托 → 拒。
        r = c1.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B", "worker": "甲"})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "LAST_SUPPORT_LOST"

    # 用原卷重启（SEED_DEMO=true）：旧实现会把 S-A 补回来；新实现必须保持改填。
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c2:
        p = c2.get("/api/pieces/P-01").json()
        assert p["stand_codes"] == ["S-B"], p["stand_codes"]  # S-A 不得复活

        r = c2.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B", "worker": "甲"})
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "LAST_SUPPORT_LOST"

        # 重启后手动再装样例 → 提示已装，人工改填继续保留、版本回显。
        r = c2.post("/api/demo/seed")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["outcome"] == "already_installed"
        assert body["already_installed"] is True
        assert body["manifest_version"] == "demo-v2"
        assert c2.get("/api/pieces/P-01").json()["stand_codes"] == ["S-B"]

        st = c2.get("/api/demo/status").json()
        assert st["state"]["status"] == "installed"
        drift_pieces = {d.get("piece_code") for d in st["drift"] if d.get("kind") == "relation_changed"}
        assert "P-01" in drift_pieces


def test_seed_disabled_on_fresh_db_stays_empty_until_manual(db_path):
    with TestClient(create_app(db_path=db_path, seed_demo_flag=False)) as c:
        st = c.get("/api/demo/status").json()
        assert st["state"]["status"] == "empty"
        assert c.get("/api/pieces").json()["pieces"] == []
        # 即使再次以“启用种子”的配置重启，已有卷也不会自动装（只在首次建库装）。
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c2:
        assert c2.get("/api/pieces").json()["pieces"] == []
        assert c2.get("/api/demo/status").json()["state"]["status"] == "empty"


# ---------------------------------------------------------------------------
# 清场：回填 / 留空，留空跨重启持久
# ---------------------------------------------------------------------------

def test_reset_empty_persists_across_restart_then_manual_install(db_path):
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c:
        r = c.post("/api/admin/reset", json={"confirm": True, "seed_mode": "empty"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["reset"] is True and body["mode"] == "empty" and body["seeded"] is False
        assert c.get("/api/checklist").json()["summary"]["pieces_total"] == 0
        assert c.get("/api/demo/status").json()["state"]["status"] == "empty"

    # 选了留空 → 重启后仍为空（SEED_DEMO=true 也不自动装）。
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c2:
        assert c2.get("/api/pieces").json()["pieces"] == []
        assert c2.get("/api/stands").json()["stands"] == []
        assert c2.get("/api/demo/status").json()["state"]["status"] == "empty"

        # 手动装样例：无冲突一次装齐。
        r = c2.post("/api/demo/seed")
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["outcome"] == "installed"
        assert b["installed"] == {
            "stands_inserted": 4,
            "pieces_inserted": 5,
            "relations_inserted": 7,
        }
        assert c2.get("/api/checklist").json()["summary"]["pieces_total"] == 5

        # 再调用 → 已装提示。
        r2 = c2.post("/api/demo/seed")
        assert r2.status_code == 200
        assert r2.json()["outcome"] == "already_installed"


def test_reset_mode_aliases_and_default_backfill(db_path):
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c:
        # 旧布尔字段 reseed=false 等价留空。
        r = c.post("/api/admin/reset", json={"confirm": True, "reseed": False})
        assert r.status_code == 200 and r.json()["mode"] == "empty"
        assert c.get("/api/pieces").json()["pieces"] == []

        # 不带模式：保持旧契约默认回填。
        r = c.post("/api/admin/reset", json={"confirm": True})
        assert r.status_code == 200 and r.json()["mode"] == "demo"
        assert c.get("/api/checklist").json()["summary"]["pieces_total"] == 5

        # 中文模式词 + body mode 别名。
        r = c.post("/api/admin/reset", json={"confirm": True, "mode": "留空"})
        assert r.status_code == 200 and r.json()["mode"] == "empty"

        # query 参数 seed_mode=demo。
        r = c.post("/api/admin/reset?confirm=true&seed_mode=demo")
        assert r.status_code == 200 and r.json()["mode"] == "demo" and r.json()["seeded"] is True

        # 非法模式 400，且不执行清场。
        r = c.post("/api/admin/reset", json={"confirm": True, "seed_mode": "bogus"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "INVALID_SEED_MODE"
        assert c.get("/api/checklist").json()["summary"]["pieces_total"] == 5


# ---------------------------------------------------------------------------
# 手动装样例：冲突整批退回 / 无冲突一次装齐 / 幂等已装
# ---------------------------------------------------------------------------

def test_manual_seed_conflict_with_site_codes_lists_all_and_rolls_back(tmp_path):
    path = str(tmp_path / "conflict.db")
    with TestClient(create_app(db_path=path, seed_demo_flag=False)) as c:
        assert c.post("/api/stands", json={"code": "S-A", "name": "现场自建主架"}).status_code == 201
        r = c.post(
            "/api/pieces",
            json={"code": "P-01", "name": "现场自建鼎", "stand_codes": ["S-A"]},
        )
        assert r.status_code == 201, r.text

        r = c.post("/api/demo/seed")
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["error"]["code"] == "DEMO_MANIFEST_CONFLICT"
        details = body["error"]["details"]
        assert details["batch_rejected"] is True
        assert details["manifest_version"] == "demo-v2"
        codes = {item["code"] for item in details["conflicts"]}
        assert {"S-A", "P-01"} <= codes
        by_key = {(item["kind"], item["code"]): item for item in details["conflicts"]}
        assert by_key[("stand", "S-A")]["existing_name"] == "现场自建主架"
        assert by_key[("piece", "P-01")]["existing_name"] == "现场自建鼎"

        # 整批退回：现场数据原样，清单其余编号一条都没写入。
        assert [p["code"] for p in c.get("/api/pieces").json()["pieces"]] == ["P-01"]
        assert [s["code"] for s in c.get("/api/stands").json()["stands"]] == ["S-A"]
        p01 = c.get("/api/pieces/P-01").json()
        assert p01["name"] == "现场自建鼎" and p01["stand_codes"] == ["S-A"]

        # 冲突未解决前重复调用仍是同一批冲突，不会部分装入。
        r2 = c.post("/api/demo/seed")
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "DEMO_MANIFEST_CONFLICT"
        assert [p["code"] for p in c.get("/api/pieces").json()["pieces"]] == ["P-01"]


def test_manual_seed_clean_install_all_at_once_then_idempotent(tmp_path):
    path = str(tmp_path / "clean_manual.db")
    with TestClient(create_app(db_path=path, seed_demo_flag=False)) as c:
        r = c.post("/api/demo/seed")
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["outcome"] == "installed" and b["already_installed"] is False
        assert b["installed"] == {
            "stands_inserted": 4,
            "pieces_inserted": 5,
            "relations_inserted": 7,
        }
        cl = c.get("/api/checklist").json()
        assert cl["summary"]["claimable_pieces"] == 5
        assert next(x for x in cl["stand_impacts"] if x["stand_code"] == "S-A")["danger"] is True

        # 重复调用：提示已装、回显版本、无写入。
        r2 = c.post("/api/demo/seed")
        assert r2.status_code == 200
        assert r2.json()["outcome"] == "already_installed"
        assert r2.json()["manifest_version"] == "demo-v2"

        # 人工改填后再次调用仍提示已装，改填结果保留。
        assert c.put(
            "/api/pieces/P-01",
            json={"code": "P-01", "name": "青铜鼎", "stand_codes": ["S-B"]},
        ).status_code == 200
        r3 = c.post("/api/demo/seed")
        assert r3.status_code == 200
        assert r3.json()["outcome"] == "already_installed"
        assert c.get("/api/pieces/P-01").json()["stand_codes"] == ["S-B"]


# ---------------------------------------------------------------------------
# 升级前 SQLite 卷
# ---------------------------------------------------------------------------

def test_pre_upgrade_volume_recognized_and_edits_survive_restart(tmp_path):
    path = str(tmp_path / "legacy.db")
    _build_legacy_volume(path)

    with TestClient(create_app(db_path=path, seed_demo_flag=True)) as c1:
        st = c1.get("/api/demo/status").json()
        assert st["state"]["status"] == "installed"
        assert st["state"]["source"] == "legacy_recognized"
        assert st["state"]["recorded_manifest_version"] == "demo-v2"
        # 旧卷业务数据原样。
        assert c1.get("/api/pieces/P-01").json()["stand_codes"] == ["S-A", "S-B"]
        assert c1.get("/api/checklist").json()["summary"]["danger_stands"] == 1

        # 任务叙述：改填 P-01 只留 S-B → 绑 S-B 领单被拒。
        assert c1.put(
            "/api/pieces/P-01",
            json={"code": "P-01", "stand_codes": ["S-B"]},
        ).status_code == 200
        r = c1.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_SUPPORT_LOST"

    # 升级后的新代码重启同一旧卷：标记已在，跳过一切写入。
    with TestClient(create_app(db_path=path, seed_demo_flag=True)) as c2:
        assert c2.get("/api/pieces/P-01").json()["stand_codes"] == ["S-B"]
        r = c2.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B"})
        assert r.status_code == 409
        assert c2.post("/api/demo/seed").json()["outcome"] == "already_installed"


def test_existing_unmanaged_ledger_conflict_then_clean_path(tmp_path):
    path = str(tmp_path / "unmanaged.db")
    db = Database(path)
    with db.write_tx() as conn:
        conn.execute("INSERT INTO stands(code, name) VALUES ('S-A', '现场旧架')")
        conn.execute("INSERT INTO pieces(code, name, floor) VALUES ('PX-9', '现场件', 0)")
    with TestClient(create_app(db_path=path, seed_demo_flag=True)) as c:
        st = c.get("/api/demo/status").json()
        assert st["state"]["status"] == "unmanaged"
        r = c.post("/api/demo/seed")
        assert r.status_code == 409
        codes = {x["code"] for x in r.json()["error"]["details"]["conflicts"]}
        assert "S-A" in codes and "P-01" not in codes  # P-01 未被现场占用


def test_docs_expose_seed_lifecycle_endpoints(db_path):
    with TestClient(create_app(db_path=db_path, seed_demo_flag=True)) as c:
        assert c.get("/docs").status_code == 200
        paths = c.get("/openapi.json").json()["paths"]
        assert "/api/demo/status" in paths
        assert "/api/demo/seed" in paths
        assert "/api/admin/reset" in paths
