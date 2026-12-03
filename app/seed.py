"""演示样例清单（manifest）与安装生命周期。

本轮修复针对的缺陷
------------------
旧版 ``seed_demo`` 在**每次进程启动**时都执行，且对已存在的件/支架只做
``SELECT`` 复用、对承托关系一律 ``INSERT OR IGNORE`` 补写。于是现场用
``PUT /api/pieces/P-01`` 把 P-01 改填为“只留 S-B”后，只要用同一 SQLite 卷
重启、且 ``SEED_DEMO=true``，种子就会把人工删掉的 P-01↔S-A 关系重新加回，
导致“P-01 绑定 S-B 领单被拒 → 重启后同一请求又能领到单”。

新生命周期（全部状态持久化在 ``app_meta`` 表，跨重启有效）
-----------------------------------------------------------
1. **启动自动装样例只发生在“首次建库”**：数据库文件全新（或台账完全为空）
   且 ``SEED_DEMO=true`` 时，整批原子装入清单并标记 ``installed``。
   已有卷启动时绝不补写/回写任何登记或关系。
2. **升级前的 SQLite 卷同样适用**：旧版库没有 ``app_meta`` 标记；启动时若
   发现清单全部件号/支架号都已在账上，判定为“旧版已完整装过样例”，只补记
   生命周期标记（``source=legacy_recognized``），**不改动任何数据**，人工改填
   原样保留；其余有数据但不含整套清单的旧卷标记为 ``unmanaged``，不自动装。
3. **清场可选回填或留空**：``POST /api/admin/reset`` 传 ``seed_mode:"demo"``
   （或旧字段 ``reseed:true``，默认）清场后回填；传 ``"empty"``
   （或 ``reseed:false``）清场留空并写入 ``empty`` 标记——此后即使
   ``SEED_DEMO=true`` 重启，台账仍为空。
4. **手动装样例是整批核对 + 原子安装**：``POST /api/demo/seed`` 先按清单核对
   全部件号/支架号与当前入账登记；任一编号撞上现场自建编号即返回
   409 ``DEMO_MANIFEST_CONFLICT`` 并列出全部冲突，整批退回（一条都不写）；
   无冲突则在单个事务内一次装齐。
5. **已完整装过再调用**：返回 200 ``outcome=already_installed`` 与清单版本，
   不做任何写入，保留人工改填结果；``GET /api/demo/status`` 还会只读给出
   与清单的差异（drift），便于核对“人工改填仍在”。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from .db import Database
from .errors import APIError
from .services import _bump_revision, _record_event

# ---------------------------------------------------------------------------
# 清单定义（样例台账的唯一权威内容；版本号随清单内容/安装机制演进）
# ---------------------------------------------------------------------------

MANIFEST_ID = "DEMO-EXHIBITION-01"
#: 样例清单版本（会持久化到 app_meta，并在所有安装/状态响应中回显）。
MANIFEST_VERSION = "demo-v2"

# code, name, note
DEMO_STANDS: list[tuple[str, str, str]] = [
    ("S-A", "主承托架 A", "展厅中央，承重主架"),
    ("S-B", "辅承托架 B", "与 S-A 互为独立冗余"),
    ("S-C", "独立支架 C", "东侧展区"),
    ("S-D", "壁挂/托架 D", "北侧展区"),
]

# code, name, floor, [stand codes]
DEMO_PIECES: list[tuple[str, str, bool, list[str]]] = [
    ("P-01", "青铜鼎", False, ["S-A", "S-B"]),
    ("P-02", "青瓷莲瓶", False, ["S-A"]),
    ("P-03", "石雕坐佛", False, ["S-C", "S-D"]),
    ("P-04", "铸铜落地雕塑", True, []),
    ("P-05", "漆木盘", False, ["S-B", "S-C"]),
]

# app_meta 键
META_STATUS = "demo.status"
META_VERSION = "demo.manifest_version"
META_FINGERPRINT = "demo.fingerprint"
META_SOURCE = "demo.source"
META_INSTALLED_AT = "demo.installed_at"

# 安装状态
STATUS_INSTALLED = "installed"    # 清单已完整装入（含旧卷识别）
STATUS_EMPTY = "empty"           # 清场时明确选择留空 / 全新库且未启用种子
STATUS_UNMANAGED = "unmanaged"    # 已有现场数据且非整套样例，系统不管辖

# 安装来源
SOURCE_AUTO = "auto_first_create"      # 首次建库 + SEED_DEMO=true 自动装
SOURCE_MANUAL = "manual"               # POST /api/demo/seed 手动装
SOURCE_RESET = "reset_backfill"        # 清场后选择回填
SOURCE_LEGACY = "legacy_recognized"    # 升级前旧卷识别为已装
SOURCE_DISABLED = "seed_disabled"      # 全新库但 SEED_DEMO=false
SOURCE_RESET_EMPTY = "reset_empty"     # 清场选择留空


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def manifest_fingerprint() -> str:
    """清单定义内容的稳定指纹（只取决于权威清单数据，与库内状态无关）。"""
    canonical = json.dumps(
        {
            "stands": [{"code": c, "name": n, "note": note} for c, n, note in DEMO_STANDS],
            "pieces": [
                {"code": c, "name": n, "floor": f, "stand_codes": sc}
                for c, n, f, sc in DEMO_PIECES
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


MANIFEST_FINGERPRINT = manifest_fingerprint()
MANIFEST_STAND_CODES = [code for code, _, _ in DEMO_STANDS]
MANIFEST_PIECE_CODES = [code for code, _, _, _ in DEMO_PIECES]
MANIFEST_LINK_COUNT = sum(len(codes) for _, _, _, codes in DEMO_PIECES)


def manifest_definition() -> dict[str, Any]:
    return {
        "manifest_id": MANIFEST_ID,
        "version": MANIFEST_VERSION,
        "fingerprint": MANIFEST_FINGERPRINT,
        "stands": [
            {"code": code, "name": name, "note": note} for code, name, note in DEMO_STANDS
        ],
        "pieces": [
            {
                "code": code,
                "name": name,
                "floor": floor,
                "stand_codes": list(stand_codes),
            }
            for code, name, floor, stand_codes in DEMO_PIECES
        ],
    }


# ---------------------------------------------------------------------------
# app_meta 读写辅助（调用方须处于事务内）
# ---------------------------------------------------------------------------

def _meta_get(conn: Any, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row is not None else default


def _meta_set(conn: Any, key: str, value: Any) -> None:
    conn.execute(
        """
        INSERT INTO app_meta(key, value, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                       updated_at = datetime('now')
        """,
        (key, str(value)),
    )


def _meta_all(conn: Any) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_meta")}


# ---------------------------------------------------------------------------
# 核对与差异（只读）
# ---------------------------------------------------------------------------

def find_conflicts(conn: Any) -> list[dict[str, Any]]:
    """核对清单全部件号/支架号与当前入账登记；返回所有撞号冲突。

    命中“清单编号已存在于台账”即视为冲突——无论该既有编号是现场自建还是
    来源不明；是否“整套样例已装”由 app_meta 的 installed 状态在更上层拦截。
    """
    conflicts: list[dict[str, Any]] = []
    stand_role = {code: name for code, name, _ in DEMO_STANDS}
    piece_role = {code: (name, floor) for code, name, floor, _ in DEMO_PIECES}

    for code in MANIFEST_STAND_CODES:
        row = conn.execute(
            "SELECT code, name, note, created_at FROM stands WHERE code=?", (code,)
        ).fetchone()
        if row is not None:
            conflicts.append(
                {
                    "kind": "stand",
                    "code": code,
                    "existing_name": row["name"],
                    "existing_note": row["note"],
                    "registered_at": row["created_at"],
                    "manifest_role": f"演示支架：{stand_role[code]}",
                }
            )

    for code in MANIFEST_PIECE_CODES:
        row = conn.execute(
            "SELECT code, name, floor, status, registered_at FROM pieces WHERE code=?",
            (code,),
        ).fetchone()
        if row is not None:
            name, floor = piece_role[code]
            conflicts.append(
                {
                    "kind": "piece",
                    "code": code,
                    "existing_name": row["name"],
                    "existing_floor": bool(row["floor"]),
                    "existing_status": row["status"],
                    "registered_at": row["registered_at"],
                    "manifest_role": f"演示件：{name}" + ("（落地件）" if floor else ""),
                }
            )
    return conflicts


def compute_drift(conn: Any) -> list[dict[str, Any]]:
    """只读比对当前台账与权威清单的差异（人工改填会在这里显形，但绝不自动修）。"""
    drift: list[dict[str, Any]] = []
    for code, name, floor, expected in DEMO_PIECES:
        row = conn.execute("SELECT id FROM pieces WHERE code=?", (code,)).fetchone()
        if row is None:
            drift.append(
                {
                    "kind": "piece_missing",
                    "piece_code": code,
                    "expected_stand_codes": list(expected),
                    "actual_stand_codes": [],
                }
            )
            continue
        actual = [
            r["code"]
            for r in conn.execute(
                """
                SELECT s.code AS code
                  FROM piece_stands ps JOIN stands s ON s.id = ps.stand_id
                 WHERE ps.piece_id = ? ORDER BY s.code
                """,
                (row["id"],),
            ).fetchall()
        ]
        missing = [c for c in expected if c not in actual]
        extra = [c for c in actual if c not in expected]
        if missing or extra:
            drift.append(
                {
                    "kind": "relation_changed",
                    "piece_code": code,
                    "piece_name": name,
                    "expected_stand_codes": list(expected),
                    "actual_stand_codes": actual,
                    "missing_manifest_stands": missing,
                    "extra_stands": extra,
                }
            )
    for code in MANIFEST_STAND_CODES:
        if conn.execute("SELECT 1 FROM stands WHERE code=?", (code,)).fetchone() is None:
            drift.append({"kind": "stand_missing", "stand_code": code})
    return drift


def _ledger_counts(conn: Any) -> dict[str, int]:
    return {
        "stands": int(conn.execute("SELECT COUNT(*) AS c FROM stands").fetchone()["c"]),
        "pieces": int(conn.execute("SELECT COUNT(*) AS c FROM pieces").fetchone()["c"]),
        "piece_stand_links": int(
            conn.execute("SELECT COUNT(*) AS c FROM piece_stands").fetchone()["c"]
        ),
    }


def _manifest_codes_all_present(conn: Any) -> bool:
    for code in MANIFEST_STAND_CODES:
        if conn.execute("SELECT 1 FROM stands WHERE code=?", (code,)).fetchone() is None:
            return False
    for code in MANIFEST_PIECE_CODES:
        if conn.execute("SELECT 1 FROM pieces WHERE code=?", (code,)).fetchone() is None:
            return False
    return True


# ---------------------------------------------------------------------------
# 事务内安装核心（调用方保证：无 installed 标记、无编号冲突、表已清空或全新）
# ---------------------------------------------------------------------------

def _install_manifest_tx(conn: Any, *, source: str) -> dict[str, int]:
    """把权威清单一次性整批写入当前事务；不做任何“复用既有编号/补关系”。"""
    inserted_stands = 0
    inserted_pieces = 0
    links = 0
    stand_ids: dict[str, int] = {}

    for code, name, note in DEMO_STANDS:
        cur = conn.execute(
            "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
            (code, name, note),
        )
        stand_ids[code] = int(cur.lastrowid)
        inserted_stands += 1
        _record_event(
            conn,
            "STAND_REGISTERED",
            "stand",
            code,
            detail={"name": name, "note": note, "manifest_version": MANIFEST_VERSION, "seed": True},
        )

    for code, name, floor, stand_codes in DEMO_PIECES:
        cur = conn.execute(
            "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
            (code, name, 1 if floor else 0),
        )
        piece_id = int(cur.lastrowid)
        inserted_pieces += 1
        _record_event(
            conn,
            "PIECE_REGISTERED",
            "piece",
            code,
            detail={
                "name": name,
                "floor": floor,
                "stand_codes": list(stand_codes),
                "manifest_version": MANIFEST_VERSION,
                "seed": True,
            },
        )
        for stand_code in stand_codes:
            # 清单内部引用的支架刚在同一事务插入，外键与主键都确定存在。
            conn.execute(
                "INSERT INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (piece_id, stand_ids[stand_code]),
            )
            links += 1

    _record_event(
        conn,
        "DEMO_MANIFEST_INSTALLED",
        "scene",
        MANIFEST_ID,
        detail={
            "manifest_version": MANIFEST_VERSION,
            "fingerprint": MANIFEST_FINGERPRINT,
            "source": source,
            "stands": len(DEMO_STANDS),
            "pieces": len(DEMO_PIECES),
            "relations": links,
        },
    )
    _meta_set(conn, META_STATUS, STATUS_INSTALLED)
    _meta_set(conn, META_VERSION, MANIFEST_VERSION)
    _meta_set(conn, META_FINGERPRINT, MANIFEST_FINGERPRINT)
    _meta_set(conn, META_SOURCE, source)
    _meta_set(conn, META_INSTALLED_AT, _now_iso())
    _bump_revision(conn)

    return {
        "stands_inserted": inserted_stands,
        "pieces_inserted": inserted_pieces,
        "relations_inserted": links,
    }


def _already_installed_result(conn: Any) -> dict[str, Any]:
    meta = _meta_all(conn)
    drift = compute_drift(conn)
    source = meta.get(META_SOURCE, SOURCE_MANUAL)
    installed_at = meta.get(META_INSTALLED_AT)
    return {
        "ok": True,
        "outcome": "already_installed",
        "already_installed": True,
        "message": (
            f"当前台账已完整装过样例清单 {MANIFEST_VERSION}"
            f"（来源 {source}）；本次调用未写入或修改任何登记，"
            "人工改填的承托结果与清单版本均保留"
        ),
        "manifest_id": MANIFEST_ID,
        "manifest_version": meta.get(META_VERSION, MANIFEST_VERSION),
        "manifest_fingerprint": meta.get(META_FINGERPRINT, MANIFEST_FINGERPRINT),
        "source": source,
        "installed_at": installed_at,
        "drift": drift,
        "counts": _ledger_counts(conn),
    }


# ---------------------------------------------------------------------------
# 启动引导：只在首次建库自动装；已有卷只识别、不回写
# ---------------------------------------------------------------------------

def bootstrap_on_startup(db: Database, seed_enabled: bool) -> dict[str, Any]:
    """应用启动时调用一次，决定样例清单的初始生命周期动作。"""
    with db.write_tx() as conn:
        status = _meta_get(conn, META_STATUS)

        if status == STATUS_INSTALLED:
            return {
                "action": "skip_already_installed",
                "seed_enabled": seed_enabled,
                "manifest_version": _meta_get(conn, META_VERSION, MANIFEST_VERSION),
                "source": _meta_get(conn, META_SOURCE),
            }
        if status == STATUS_EMPTY:
            return {
                "action": "skip_empty_choice",
                "seed_enabled": seed_enabled,
                "manifest_version": MANIFEST_VERSION,
                "source": _meta_get(conn, META_SOURCE),
            }

        # 没有生命周期标记：可能是全新库，也可能是升级前旧版创建的卷。
        is_new_file = bool(getattr(db, "was_new_file", False))
        counts = _ledger_counts(conn)
        empty_ledger = counts["stands"] == 0 and counts["pieces"] == 0

        if is_new_file or empty_ledger:
            if seed_enabled:
                installed = _install_manifest_tx(conn, source=SOURCE_AUTO)
                return {
                    "action": "auto_installed_first_create",
                    "seed_enabled": True,
                    "manifest_version": MANIFEST_VERSION,
                    "installed": installed,
                }
            _meta_set(conn, META_STATUS, STATUS_EMPTY)
            _meta_set(conn, META_SOURCE, SOURCE_DISABLED)
            _meta_set(conn, META_INSTALLED_AT, _now_iso())
            return {
                "action": "fresh_database_seed_disabled",
                "seed_enabled": False,
                "manifest_version": MANIFEST_VERSION,
            }

        # 已有数据但无标记：升级前 SQLite 卷（旧版种子）或外部建账。
        if _manifest_codes_all_present(conn):
            # 旧版每次启动都会幂等补写这套编号；账上九项编号齐全即视为样例已装。
            # 只补记标记与审计，绝不 INSERT/UPDATE 业务表——人工改填（如删掉
            # P-01↔S-A）原样保留，重启不会复活任何关系。
            _meta_set(conn, META_STATUS, STATUS_INSTALLED)
            _meta_set(conn, META_VERSION, MANIFEST_VERSION)
            _meta_set(conn, META_FINGERPRINT, MANIFEST_FINGERPRINT)
            _meta_set(conn, META_SOURCE, SOURCE_LEGACY)
            _meta_set(conn, META_INSTALLED_AT, _now_iso())
            _record_event(
                conn,
                "DEMO_MANIFEST_RECOGNIZED",
                "scene",
                MANIFEST_ID,
                detail={
                    "manifest_version": MANIFEST_VERSION,
                    "fingerprint": MANIFEST_FINGERPRINT,
                    "reason": "pre_upgrade_sqlite_volume",
                    "preserved_existing_registrations": True,
                    "counts": counts,
                },
            )
            _bump_revision(conn)
            return {
                "action": "legacy_volume_recognized",
                "seed_enabled": seed_enabled,
                "manifest_version": MANIFEST_VERSION,
                "source": SOURCE_LEGACY,
                "counts": counts,
            }

        _meta_set(conn, META_STATUS, STATUS_UNMANAGED)
        _meta_set(conn, META_SOURCE, "existing_ledger_without_manifest")
        _meta_set(conn, META_INSTALLED_AT, _now_iso())
        return {
            "action": "unmanaged_existing_ledger",
            "seed_enabled": seed_enabled,
            "manifest_version": MANIFEST_VERSION,
            "counts": counts,
            "message": "已有台账不含整套样例编号，启动不自动写入；手动装样例将先做编号冲突核对",
        }


# ---------------------------------------------------------------------------
# 手动装样例：冲突整批退回 / 无冲突一次装齐 / 已装提示保留改填
# ---------------------------------------------------------------------------

def install_demo_manifest(db: Database) -> dict[str, Any]:
    with db.write_tx() as conn:
        if _meta_get(conn, META_STATUS) == STATUS_INSTALLED:
            return _already_installed_result(conn)

        conflicts = find_conflicts(conn)
        if conflicts:
            codes = [c["code"] for c in conflicts]
            raise APIError(
                409,
                "DEMO_MANIFEST_CONFLICT",
                f"样例清单 {MANIFEST_VERSION} 有 {len(conflicts)} 个件号/支架号与台账已登记编号"
                f"冲突（{', '.join(codes)}）；按整批核对规则本次安装全部退回，未写入任何样例数据",
                {
                    "manifest_id": MANIFEST_ID,
                    "manifest_version": MANIFEST_VERSION,
                    "manifest_fingerprint": MANIFEST_FINGERPRINT,
                    "batch_rejected": True,
                    "conflict_count": len(conflicts),
                    "conflict_codes": codes,
                    "conflicts": conflicts,
                    "hint": "请先在现场处理这些自建编号（改名/改编号或清场），再重新调用 "
                            "POST /api/demo/seed；冲突未解决前不会写入部分样例。",
                },
            )

        installed = _install_manifest_tx(conn, source=SOURCE_MANUAL)
        return {
            "ok": True,
            "outcome": "installed",
            "already_installed": False,
            "message": (
                f"样例清单 {MANIFEST_VERSION} 核对无冲突，已一次装齐："
                f"{installed['stands_inserted']} 副支架、{installed['pieces_inserted']} 个件、"
                f"{installed['relations_inserted']} 条独立承托关系"
            ),
            "manifest_id": MANIFEST_ID,
            "manifest_version": MANIFEST_VERSION,
            "manifest_fingerprint": MANIFEST_FINGERPRINT,
            "source": SOURCE_MANUAL,
            "installed": installed,
            # 兼容旧版响应包装 {"ok": True, "seed": {stands_inserted, ...}}。
            "seed": installed,
            "counts": _ledger_counts(conn),
        }


def demo_status(db: Database, seed_demo_env: bool = True) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        meta = _meta_all(conn)
        status = meta.get(META_STATUS)
        return {
            "ok": True,
            "manifest_id": MANIFEST_ID,
            "manifest_version": MANIFEST_VERSION,
            "manifest_fingerprint": MANIFEST_FINGERPRINT,
            "seed_demo_env": seed_demo_env,
            "auto_seed_policy": (
                "SEED_DEMO=true 时仅在数据库文件首次创建（或台账为空）自动装样例；"
                "已有卷重启只识别状态，不补写样例关系"
            ),
            "state": {
                "status": status,
                "source": meta.get(META_SOURCE),
                "installed_at": meta.get(META_INSTALLED_AT),
                "recorded_manifest_version": meta.get(META_VERSION),
            },
            "manifest": manifest_definition(),
            "drift": compute_drift(conn) if status == STATUS_INSTALLED else [],
            "counts": _ledger_counts(conn),
        }


# ---------------------------------------------------------------------------
# 清场：回填 demo 或留空 empty（留空选择持久化，重启仍为空）
# ---------------------------------------------------------------------------

def reset_ledger(db: Database, mode: str) -> dict[str, Any]:
    """清空单场全部记录；mode='demo' 清场后原子回填清单，mode='empty' 留空。"""
    if mode not in ("demo", "empty"):
        raise APIError(
            400,
            "INVALID_SEED_MODE",
            f"未知清场样例模式：{mode}；只支持 'demo'（回填样例）或 'empty'（留空）",
            {"mode": mode, "allowed": ["demo", "empty"]},
        )

    with db.write_tx() as conn:
        for table in (
            "audit_events",
            "orders",
            "piece_stands",
            "pieces",
            "stands",
            "app_meta",
            "counters",
        ):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")
        conn.execute(
            "INSERT INTO counters(key, value) VALUES ('revision', 0) "
            "ON CONFLICT(key) DO UPDATE SET value = 0"
        )
        conn.execute(
            "INSERT INTO counters(key, value) VALUES ('order_seq', 0) "
            "ON CONFLICT(key) DO UPDATE SET value = 0"
        )
        _record_event(
            conn,
            "LEDGER_RESET",
            "scene",
            MANIFEST_ID,
            detail={"mode": mode, "manifest_version": MANIFEST_VERSION},
        )

        if mode == "demo":
            installed = _install_manifest_tx(conn, source=SOURCE_RESET)
            return {
                "ok": True,
                "reset": True,
                "mode": "demo",
                "seeded": True,
                "message": f"已清场并回填样例清单 {MANIFEST_VERSION}",
                "manifest_version": MANIFEST_VERSION,
                "manifest_fingerprint": MANIFEST_FINGERPRINT,
                "seed": installed,
                "counts": _ledger_counts(conn),
            }

        _meta_set(conn, META_STATUS, STATUS_EMPTY)
        _meta_set(conn, META_SOURCE, SOURCE_RESET_EMPTY)
        _meta_set(conn, META_INSTALLED_AT, _now_iso())
        return {
            "ok": True,
            "reset": True,
            "mode": "empty",
            "seeded": False,
            # 兼容旧版重置响应中的 seed 字段（留空即无种子计数）。
            "seed": {},
            "message": (
                "已清空单场记录并选择留空；该选择已持久化，此后即使 SEED_DEMO=true "
                "重启服务台账仍为空。需要样例时调用 POST /api/demo/seed 手动装齐。"
            ),
            "manifest_version": MANIFEST_VERSION,
            "manifest_fingerprint": MANIFEST_FINGERPRINT,
            "counts": _ledger_counts(conn),
        }


def resolve_reset_mode(payload: Any, query_mode: str | None = None) -> str:
    """把 body/query 上各种写法归一为 'demo' | 'empty'。

    优先级：显式 seed_mode/mode（含中文/布尔风格词）> 旧布尔字段 seed/reseed
    > 默认 demo（保持 ``{"confirm": true}`` 旧契约：清场并重建演示）。
    """
    raw = (
        query_mode
        or getattr(payload, "seed_mode", None)
        or getattr(payload, "mode", None)
        or ""
    )
    raw = str(raw).strip().lower()
    if raw in ("empty", "blank", "none", "clear", "no-seed", "noseed", "留空", "空", "清空"):
        return "empty"
    if raw in ("demo", "seed", "seeddemo", "backfill", "sample", "fixture",
               "回填", "样例", "装样例", "演示"):
        return "demo"
    if raw:
        raise APIError(
            400,
            "INVALID_SEED_MODE",
            f"无法识别的清场样例模式：{raw!r}；支持 demo（回填）/ empty（留空）",
            {"mode": raw, "allowed": ["demo", "empty"]},
        )

    seed_flag = getattr(payload, "seed", None)
    reseed_flag = getattr(payload, "reseed", None)
    if seed_flag is False or reseed_flag is False:
        return "empty"
    if seed_flag is True or reseed_flag is True:
        return "demo"
    return "demo"
