"""领域服务：登记、承托安全核对、工单状态机、开拆清单。

所有写操作都在 `Database.write_tx()` 的 `BEGIN IMMEDIATE` 事务内完成，
核对依据是事务内重新读到的最新已入账状态（含本事务刚写入的在办单）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db import Database
from .errors import APIError
from .schemas import CancelIn, ClaimIn, PieceIn, StandIn

# 件状态
IN_PLACE = "in_place"   # 原位：可领单
ACTIVE = "active"       # 已有在办单：领单后、报拆完前
DISMANTLED = "done"     # 已报拆完：离场

# 单状态
ORDER_ACTIVE = "active"
ORDER_COMPLETED = "completed"
ORDER_CANCELLED = "cancelled"


# ---------------------------------------------------------------------------
# 序列化与读取辅助
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stand_brief(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "code": row["code"], "name": row["name"], "note": row["note"]}


def piece_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    supports_rows = conn.execute(
        """
        SELECT s.id AS id, s.code AS code, s.name AS name, s.note AS note,
               (SELECT GROUP_CONCAT(o.order_no, '||')
                  FROM orders o
                 WHERE o.stand_id = s.id AND o.status = 'active') AS committed_orders
          FROM piece_stands ps
          JOIN stands s ON s.id = ps.stand_id
         WHERE ps.piece_id = ?
         ORDER BY s.code
        """,
        (row["id"],),
    ).fetchall()
    supports: list[dict[str, Any]] = []
    for r in supports_rows:
        committed = [x for x in (r["committed_orders"] or "").split("||") if x]
        supports.append(
            {
                "id": r["id"],
                "code": r["code"],
                "name": r["name"],
                "note": r["note"],
                "committed_by_orders": committed,
                "currently_available": not committed,
            }
        )
    active_order = conn.execute(
        "SELECT order_no, worker, claimed_at FROM orders WHERE piece_id=? AND status='active'",
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "code": row["code"],
        "name": row["name"],
        "floor": bool(row["floor"]),
        "status": row["status"],
        "status_label": {"in_place": "原位", "active": "在办", "done": "已拆完"}.get(
            row["status"], row["status"]
        ),
        "registered_at": row["registered_at"],
        "updated_at": row["updated_at"],
        "supports": supports,
        "stand_codes": [s["code"] for s in supports],
        "support_count": len(supports),
        "effective_support_count": sum(1 for s in supports if s["currently_available"]),
        "active_order_no": active_order["order_no"] if active_order else None,
        "active_worker": active_order["worker"] if active_order else None,
    }


def order_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    piece = conn.execute(
        "SELECT id, code, name, floor, status FROM pieces WHERE id=?", (row["piece_id"],)
    ).fetchone()
    stand = None
    if row["stand_id"] is not None:
        s = conn.execute(
            "SELECT id, code, name, note FROM stands WHERE id=?", (row["stand_id"],)
        ).fetchone()
        stand = _stand_brief(s) if s else None
    return {
        "id": row["id"],
        "order_no": row["order_no"],
        "piece_id": row["piece_id"],
        "piece": dict(piece) if piece else None,
        "stand_id": row["stand_id"],
        "stand": stand,
        "worker": row["worker"],
        "status": row["status"],
        "status_label": {
            "active": "在办",
            "completed": "已报拆完",
            "cancelled": "已撤单",
        }.get(row["status"], row["status"]),
        "claim_note": row["claim_note"],
        "confirmed_in_place": bool(row["confirmed_in_place"]),
        "cancel_reason": row["cancel_reason"],
        "created_at": row["created_at"],
        "claimed_at": row["claimed_at"],
        "closed_at": row["closed_at"],
    }


def _find_piece(conn: sqlite3.Connection, code: str | None, piece_id: int | None) -> sqlite3.Row:
    if code:
        row = conn.execute("SELECT * FROM pieces WHERE code=?", (code,)).fetchone()
    elif piece_id is not None:
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    else:
        raise APIError(400, "PIECE_REFERENCE_REQUIRED", "必须提供 piece_code 或 piece_id")
    if row is None:
        ref = code if code is not None else f"id={piece_id}"
        raise APIError(404, "PIECE_NOT_FOUND", f"展品件不存在：{ref}")
    return row


def _find_stand(conn: sqlite3.Connection, code: str | None, stand_id: int | None) -> sqlite3.Row:
    if code:
        row = conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()
    elif stand_id is not None:
        row = conn.execute("SELECT * FROM stands WHERE id=?", (stand_id,)).fetchone()
    else:
        raise APIError(400, "STAND_REFERENCE_REQUIRED", "必须提供 stand_code 或 stand_id")
    if row is None:
        ref = code if code is not None else f"id={stand_id}"
        raise APIError(404, "STAND_NOT_FOUND", f"支架不存在：{ref}")
    return row


def _load_order(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_no=?", (order_no,)).fetchone()
    if row is None:
        raise APIError(404, "ORDER_NOT_FOUND", f"工单不存在：{order_no}")
    return row


def _record_event(
    conn: sqlite3.Connection,
    action: str,
    entity_type: str = "",
    entity_code: str = "",
    order_no: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_events(action, entity_type, entity_code, order_no, detail)
        VALUES (?, ?, ?, ?, ?)
        """,
        (action, entity_type, entity_code, order_no, json.dumps(detail or {}, ensure_ascii=False)),
    )


def _bump_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "UPDATE counters SET value = value + 1 WHERE key = 'revision' RETURNING value"
    ).fetchone()
    return int(row[0])


def _next_order_no(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "UPDATE counters SET value = value + 1 WHERE key = 'order_seq' RETURNING value"
    ).fetchone()
    seq = int(row[0])
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"WO-{day}-{seq:04d}"


def _active_committed_stand_ids(conn: sqlite3.Connection) -> set[int]:
    rows = conn.execute(
        "SELECT DISTINCT stand_id FROM orders WHERE status = 'active' AND stand_id IS NOT NULL"
    ).fetchall()
    return {int(r[0]) for r in rows}


def load_graph(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """一次性载入支架与件-支架关系（调用方须处于同一快照/事务内）。"""
    stands = [_stand_brief(r) for r in conn.execute("SELECT * FROM stands ORDER BY code")]
    pieces: list[dict[str, Any]] = []
    for p in conn.execute("SELECT * FROM pieces ORDER BY code"):
        supp = [
            _stand_brief(r)
            for r in conn.execute(
                """
                SELECT s.id, s.code, s.name, s.note
                  FROM piece_stands ps JOIN stands s ON s.id = ps.stand_id
                 WHERE ps.piece_id = ? ORDER BY s.code
                """,
                (p["id"],),
            )
        ]
        pieces.append(
            {
                "id": p["id"],
                "code": p["code"],
                "name": p["name"],
                "floor": bool(p["floor"]),
                "status": p["status"],
                "supports": supp,
            }
        )
    return {"stands": stands, "pieces": pieces}


def safety_violations(
    graph: dict[str, list[dict[str, Any]]],
    committed_stand_ids: set[int],
    extra_stand_id: int | None = None,
) -> list[dict[str, Any]]:
    """核对：所有在场（status != done）非落地件在“被占用支架”之外仍有承托。

    `committed_stand_ids` 为当前在办单已绑定的支架；`extra_stand_id` 用于
    清单里对某副支架做“假如现在拆它”的推演。
    """
    blocked = set(committed_stand_ids)
    if extra_stand_id is not None:
        blocked.add(extra_stand_id)
    violations: list[dict[str, Any]] = []
    for p in graph["pieces"]:
        if p["floor"] or p["status"] == DISMANTLED:
            continue
        registered = p["supports"]
        codes = [s["code"] for s in registered]
        if not registered:
            violations.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "reason": "EMPTY_SUPPORT_SET",
                    "message": f"件 {p['code']} 不是落地件却没有登记任何承托支架",
                    "registered_stand_codes": [],
                    "blocked_stand_codes": [],
                }
            )
            continue
        remaining = [s for s in registered if s["id"] not in blocked]
        if not remaining:
            violations.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "reason": "LAST_SUPPORT_LOST",
                    "message": (
                        f"在场件 {p['code']}（{p['name'] or '未命名'}）将失去最后一个支架："
                        f"{', '.join(s['code'] for s in registered)} 均不可用"
                    ),
                    "registered_stand_codes": codes,
                    "blocked_stand_codes": [
                        s["code"] for s in registered if s["id"] in blocked
                    ],
                }
            )
    return violations


# ---------------------------------------------------------------------------
# 登记
# ---------------------------------------------------------------------------

def register_stand(db: Database, payload: StandIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        exists = conn.execute("SELECT id FROM stands WHERE code=?", (payload.code,)).fetchone()
        if exists is not None:
            raise APIError(
                409,
                "STAND_EXISTS",
                f"支架编号已存在：{payload.code}",
                {"stand_code": payload.code, "stand_id": exists["id"]},
            )
        cur = conn.execute(
            "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
            (payload.code.strip(), payload.name.strip(), payload.note.strip()),
        )
        _record_event(conn, "STAND_REGISTERED", "stand", payload.code, detail=payload.model_dump())
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM stands WHERE id=?", (cur.lastrowid,)).fetchone()
        return _stand_brief(row)


def _upsert_stand_in_tx(
    conn: sqlite3.Connection, code: str, name: str = ""
) -> sqlite3.Row:
    conn.execute(
        "INSERT INTO stands(code, name) VALUES (?, ?) ON CONFLICT(code) DO NOTHING",
        (code, name or code),
    )
    return conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()


def register_piece(db: Database, payload: PieceIn) -> dict[str, Any]:
    codes = payload.all_stand_codes()
    with db.write_tx() as conn:
        existing = conn.execute("SELECT id, status FROM pieces WHERE code=?", (payload.code,)).fetchone()
        if existing is not None:
            raise APIError(
                409,
                "PIECE_EXISTS",
                f"展品件编号已登记：{payload.code}（如需修改承托登记请用 PUT /api/pieces/{{code}}）",
                {"piece_code": payload.code, "status": existing["status"]},
            )
        cur = conn.execute(
            "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
            (payload.code.strip(), payload.name.strip(), 1 if payload.floor else 0),
        )
        piece_id = int(cur.lastrowid)
        # 兼容 supports 中附带的支架名称。
        name_by_code: dict[str, str] = {}
        for ref in payload.supports:
            code = ref.ref_code()
            if code and ref.name:
                name_by_code[code] = ref.name.strip()
        linked: list[str] = []
        for code in codes:
            stand = _upsert_stand_in_tx(conn, code, name_by_code.get(code, ""))
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (piece_id, stand["id"]),
            )
            linked.append(code)
        _record_event(
            conn,
            "PIECE_REGISTERED",
            "piece",
            payload.code,
            detail={"floor": payload.floor, "stand_codes": linked},
        )
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
        return piece_dict(conn, row)


def update_piece(db: Database, code: str, payload: PieceIn) -> dict[str, Any]:
    """重新登记一件的就位信息与承托支架集合（替换式）。"""
    codes = payload.all_stand_codes()
    with db.write_tx() as conn:
        piece = _find_piece(conn, code, None)
        if piece["status"] == ACTIVE:
            raise APIError(
                409,
                "PIECE_IN_ACTIVE_ORDER",
                f"件 {code} 已有在办单，领单期间不能变更承托登记；请先报完或撤单",
                {"piece_code": code, "status": piece["status"]},
            )
        conn.execute(
            "UPDATE pieces SET name=?, floor=?, updated_at=datetime('now') WHERE id=?",
            (payload.name.strip(), 1 if payload.floor else 0, piece["id"]),
        )
        conn.execute("DELETE FROM piece_stands WHERE piece_id=?", (piece["id"],))
        linked: list[str] = []
        for stand_code in codes:
            stand = _upsert_stand_in_tx(conn, stand_code)
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (piece["id"], stand["id"]),
            )
            linked.append(stand_code)
        _record_event(
            conn,
            "PIECE_UPDATED",
            "piece",
            code,
            detail={"floor": payload.floor, "stand_codes": linked},
        )
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece["id"],)).fetchone()
        return piece_dict(conn, row)


# ---------------------------------------------------------------------------
# 工单：领单 / 报拆完 / 撤单
# ---------------------------------------------------------------------------

def claim_order(db: Database, payload: ClaimIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        piece = _find_piece(conn, payload.piece_code, payload.piece_id)

        # 1) 只给原位件发单；在办件直接回应当前单号（并发双领的串行化兜底）。
        if piece["status"] == ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (piece["id"],),
            ).fetchone()
            raise APIError(
                409,
                "PIECE_ALREADY_HAS_ACTIVE_ORDER",
                f"件 {piece['code']} 已有在办单 {current['order_no'] if current else ''}，"
                "不能重复发单",
                {
                    "piece_code": piece["code"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        if piece["status"] == DISMANTLED:
            raise APIError(
                409,
                "PIECE_DISMANTLED",
                f"件 {piece['code']} 已报拆完离场，不能再领单",
                {"piece_code": piece["code"], "status": DISMANTLED},
            )

        # 2) 可选绑定支架：必须是该件登记过的、能独立承托它的支架。
        stand_row = None
        if payload.stand_code or payload.stand_id is not None:
            stand_row = _find_stand(conn, payload.stand_code, payload.stand_id)
            link = conn.execute(
                "SELECT 1 FROM piece_stands WHERE piece_id=? AND stand_id=?",
                (piece["id"], stand_row["id"]),
            ).fetchone()
            if link is None:
                raise APIError(
                    400,
                    "STAND_NOT_IN_SUPPORT_SET",
                    f"支架 {stand_row['code']} 未登记为件 {piece['code']} 的独立承托支架",
                    {
                        "piece_code": piece["code"],
                        "stand_code": stand_row["code"],
                        "registered_stand_codes": [
                            r["code"]
                            for r in conn.execute(
                                """
                                SELECT s.code FROM piece_stands ps
                                JOIN stands s ON s.id = ps.stand_id
                                WHERE ps.piece_id=? ORDER BY s.code
                                """,
                                (piece["id"],),
                            )
                        ],
                    },
                )

        # 3) 生成单号并先落账（含部分唯一索引兜底并发同件双发）。
        order_no = _next_order_no(conn)
        try:
            conn.execute(
                """
                INSERT INTO orders(order_no, piece_id, stand_id, worker, status, claim_note)
                VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (
                    order_no,
                    piece["id"],
                    stand_row["id"] if stand_row is not None else None,
                    payload.worker.strip(),
                    payload.note.strip(),
                ),
            )
        except sqlite3.IntegrityError as exc:  # 理论上由状态检查先行拦截，这里是硬兜底
            raise APIError(
                409,
                "DUPLICATE_ACTIVE_ORDER",
                f"并发领单冲突：件 {piece['code']} 已存在在办单",
                {"piece_code": piece["code"]},
            ) from exc

        conn.execute(
            "UPDATE pieces SET status='active', updated_at=datetime('now') WHERE id=?",
            (piece["id"],),
        )

        # 4) 按入账后的最新状态核对承托安全（新单绑定的支架已计入占用）。
        graph = load_graph(conn)
        committed = _active_committed_stand_ids(conn)
        violations = safety_violations(graph, committed)
        if violations:
            # 抛错会触发 write_tx 回滚，刚写入的工单一并撤销。
            raise APIError(
                409,
                "LAST_SUPPORT_LOST",
                "领单核对未通过：该领单会让在场件失去最后一个支架，工单不予入账",
                {"violations": violations},
            )

        _record_event(
            conn,
            "ORDER_CLAIMED",
            "order",
            order_no,
            order_no=order_no,
            detail={
                "piece_code": piece["code"],
                "piece_id": piece["id"],
                "stand_code": stand_row["code"] if stand_row else None,
                "worker": payload.worker.strip(),
            },
        )
        revision = _bump_revision(conn)
        order_row = _load_order(conn, order_no)
        result = order_dict(conn, order_row)
        result["snapshot_revision"] = revision
        return result


def complete_order(db: Database, order_no: str, worker: str = "", note: str = "") -> dict[str, Any]:
    with db.write_tx() as conn:
        order = _load_order(conn, order_no)
        if order["status"] != ORDER_ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (order["piece_id"],),
            ).fetchone()
            raise APIError(
                409,
                "ORDER_NOT_ACTIVE",
                f"单号 {order_no} 当前为「{order['status']}」，不是当前在办单；旧单回报退回",
                {
                    "order_no": order_no,
                    "status": order["status"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        conn.execute(
            "UPDATE orders SET status='completed', closed_at=datetime('now'), cancel_reason=? "
            "WHERE id=?",
            (f"reported_complete worker={worker.strip()} {note.strip()}".strip(), order["id"]),
        )
        # 报拆完：件离场；其承托需求消失，绑定支架随工单关闭而释放占用。
        conn.execute(
            "UPDATE pieces SET status='done', updated_at=datetime('now') WHERE id=?",
            (order["piece_id"],),
        )
        piece = conn.execute("SELECT code FROM pieces WHERE id=?", (order["piece_id"],)).fetchone()
        _record_event(
            conn,
            "ORDER_COMPLETED",
            "order",
            order_no,
            order_no=order_no,
            detail={"piece_code": piece["code"] if piece else None, "worker": worker.strip(), "note": note},
        )
        _bump_revision(conn)
        return order_dict(conn, _load_order(conn, order_no))


def cancel_order(db: Database, order_no: str, payload: CancelIn | None = None) -> dict[str, Any]:
    payload = payload or CancelIn()
    with db.write_tx() as conn:
        order = _load_order(conn, order_no)
        if order["status"] != ORDER_ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (order["piece_id"],),
            ).fetchone()
            raise APIError(
                409,
                "ORDER_NOT_ACTIVE",
                f"单号 {order_no} 当前为「{order['status']}」，无法撤单；旧单回报退回",
                {
                    "order_no": order_no,
                    "status": order["status"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        reason = payload.reason.strip() or "工人确认该件仍在原位，撤单"
        conn.execute(
            """
            UPDATE orders
               SET status='cancelled', closed_at=datetime('now'),
                   confirmed_in_place=?, cancel_reason=?
             WHERE id=?
            """,
            (1 if payload.confirm_in_place else 0, reason, order["id"]),
        )
        # 撤单恢复：件回到原位可重新领单；该单绑定的支架不再被占用（资格恢复）。
        conn.execute(
            "UPDATE pieces SET status='in_place', updated_at=datetime('now') WHERE id=?",
            (order["piece_id"],),
        )
        piece = conn.execute("SELECT code FROM pieces WHERE id=?", (order["piece_id"],)).fetchone()
        stand_code = None
        if order["stand_id"] is not None:
            s = conn.execute("SELECT code FROM stands WHERE id=?", (order["stand_id"],)).fetchone()
            stand_code = s["code"] if s else None
        _record_event(
            conn,
            "ORDER_CANCELLED",
            "order",
            order_no,
            order_no=order_no,
            detail={
                "piece_code": piece["code"] if piece else None,
                "released_stand_code": stand_code,
                "worker": payload.worker.strip(),
                "reason": reason,
                "confirmed_in_place": payload.confirm_in_place,
            },
        )
        _bump_revision(conn)
        result = order_dict(conn, _load_order(conn, order_no))
        result["restored_piece_code"] = piece["code"] if piece else None
        result["restored_stand_code"] = stand_code
        return result


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_stands(db: Database) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        rows = conn.execute("SELECT * FROM stands ORDER BY code").fetchall()
        out = []
        for r in rows:
            d = _stand_brief(r)
            d["supporting_piece_count"] = conn.execute(
                "SELECT COUNT(*) AS c FROM piece_stands WHERE stand_id=?", (r["id"],)
            ).fetchone()["c"]
            out.append(d)
        return out


def get_stand(db: Database, code: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()
        if row is None:
            raise APIError(404, "STAND_NOT_FOUND", f"支架不存在：{code}")
        d = _stand_brief(row)
        d["supporting_piece_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM piece_stands WHERE stand_id=?", (row["id"],)
        ).fetchone()["c"]
        pieces = [piece_dict(conn, p) for p in conn.execute(
            """
            SELECT p.* FROM pieces p
            JOIN piece_stands ps ON ps.piece_id = p.id
            WHERE ps.stand_id = ? ORDER BY p.code
            """,
            (row["id"],),
        ).fetchall()]
        d["supporting_pieces"] = pieces
        return d


def list_pieces(db: Database, status: str | None = None) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM pieces WHERE status=? ORDER BY code", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM pieces ORDER BY code").fetchall()
        return [piece_dict(conn, r) for r in rows]


def get_piece(db: Database, code: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM pieces WHERE code=?", (code,)).fetchone()
        if row is None:
            raise APIError(404, "PIECE_NOT_FOUND", f"展品件不存在：{code}")
        return piece_dict(conn, row)


def list_orders(db: Database, status: str | None = None, piece_code: str | None = None) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        sql = "SELECT o.* FROM orders o"
        where: list[str] = []
        args: list[Any] = []
        if status:
            where.append("o.status = ?")
            args.append(status)
        if piece_code:
            where.append("EXISTS (SELECT 1 FROM pieces p WHERE p.id=o.piece_id AND p.code=?)")
            args.append(piece_code)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY o.id DESC"
        rows = conn.execute(sql, args).fetchall()
        return [order_dict(conn, r) for r in rows]


def get_order(db: Database, order_no: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        return order_dict(conn, _load_order(conn, order_no))


def list_audit(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    with db.read_snapshot() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(r["detail"] or "{}")
            except json.JSONDecodeError:
                d["detail"] = {"raw": r["detail"]}
            out.append(d)
        return out


def ledger_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM counters WHERE key='revision'").fetchone()
    return int(row["value"]) if row else 0


# ---------------------------------------------------------------------------
# 开拆清单（单快照一致性读）
# ---------------------------------------------------------------------------

def build_checklist(db: Database) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        revision = ledger_revision(conn)
        graph = load_graph(conn)
        committed = _active_committed_stand_ids(conn)
        orders_active = [
            order_dict(conn, r)
            for r in conn.execute(
                "SELECT * FROM orders WHERE status='active' ORDER BY id"
            ).fetchall()
        ]
        generated_at = _now_iso()

        pieces_by_id = {p["id"]: p for p in graph["pieces"]}
        stands_by_id = {s["id"]: s for s in graph["stands"]}

        # 每副支架的“假如拆除”影响分析（基于当前已入账状态 + 该支架被移除）。
        stand_impacts: list[dict[str, Any]] = []
        for s in graph["stands"]:
            direct = [
                p
                for p in graph["pieces"]
                if p["status"] != DISMANTLED
                and any(x["id"] == s["id"] for x in p["supports"])
            ]
            # 模拟拆掉该支架后的全局安全核对。
            stranded_violations = safety_violations(graph, committed, extra_stand_id=s["id"])
            stranded_here = [
                v for v in stranded_violations
                if s["code"] in v["blocked_stand_codes"]
            ]
            committed_orders = [
                o["order_no"] for o in orders_active if o.get("stand") and o["stand"]["id"] == s["id"]
            ]
            stand_impacts.append(
                {
                    "stand_code": s["code"],
                    "stand_name": s["name"],
                    "note": s["note"],
                    "committed_by_orders": committed_orders,
                    "in_dismantling": bool(committed_orders),
                    "directly_supports": [
                        {
                            "piece_code": p["code"],
                            "piece_name": p["name"],
                            "status": p["status"],
                            "floor": p["floor"],
                        }
                        for p in direct
                    ],
                    "would_lose_support": [p["code"] for p in direct],
                    "would_strand": [
                        {
                            "piece_code": v["piece_code"],
                            "piece_name": v["piece_name"],
                            "reason": v["reason"],
                            "message": v["message"],
                        }
                        for v in stranded_here
                    ],
                    "danger": bool(stranded_here),
                    "headline": (
                        f"拆 {s['code']} 会使 {', '.join(v['piece_code'] for v in stranded_here)} "
                        f"失去最后一个支架"
                        if stranded_here
                        else f"拆 {s['code']} 不会让任何在场件失去全部承托"
                    ),
                }
            )

        # 可领单的件（原位、无在办单），并给出每个绑定支架选项的安全推演。
        claimable: list[dict[str, Any]] = []
        for p in graph["pieces"]:
            if p["status"] != IN_PLACE:
                continue
            p_detail = piece_dict(
                conn,
                conn.execute("SELECT * FROM pieces WHERE id=?", (p["id"],)).fetchone(),
            )
            options = []
            for s in p["supports"]:
                violations = safety_violations(graph, committed, extra_stand_id=s["id"])
                here = [v for v in violations if v["piece_code"] == p["code"]]
                options.append(
                    {
                        "stand_code": s["code"],
                        "stand_name": s["name"],
                        "safe_to_bind": not violations,
                        # 绑定该支架后全局（含本件）会出的问题
                        "would_strand": [
                            {
                                "piece_code": v["piece_code"],
                                "message": v["message"],
                            }
                            for v in violations
                        ],
                        "self_remaining_supports": [
                            x["code"]
                            for x in p["supports"]
                            if x["id"] != s["id"] and x["id"] not in committed
                        ],
                    }
                )
            claimable.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "floor": p["floor"],
                    "claimable": True,
                    "claim_endpoint": "POST /api/orders",
                    "claim_body_example": {
                        "piece_code": p["code"],
                        **({"stand_code": p["supports"][0]["code"]} if p["supports"] else {}),
                        "worker": "工人姓名",
                    },
                    "supports": p_detail["supports"],
                    "support_count": p_detail["support_count"],
                    "effective_support_count": p_detail["effective_support_count"],
                    "single_last_stand": (
                        not p["floor"]
                        and len([s for s in p["supports"] if s["id"] not in committed]) == 1
                    ),
                    "bind_options": options,
                }
            )

        counts = {
            "stands": len(graph["stands"]),
            "pieces_total": len(graph["pieces"]),
            "pieces_in_place": sum(1 for p in graph["pieces"] if p["status"] == IN_PLACE),
            "pieces_active": sum(1 for p in graph["pieces"] if p["status"] == ACTIVE),
            "pieces_dismantled": sum(1 for p in graph["pieces"] if p["status"] == DISMANTLED),
            "floor_pieces": sum(1 for p in graph["pieces"] if p["floor"]),
            "claimable_pieces": len(claimable),
            "active_orders": len(orders_active),
            "danger_stands": sum(1 for s in stand_impacts if s["danger"]),
        }
        return {
            "title": "开拆清单（单场撤展）",
            "generated_at": generated_at,
            "snapshot": {
                "revision": revision,
                "mode": "single_sqlite_read_snapshot_transaction",
                "note": "本清单全部条目来自同一个只读事务快照；计算期间的领单/完工不影响本份结果",
            },
            "summary": counts,
            "claimable_pieces": claimable,
            "stand_impacts": stand_impacts,
            "active_orders": orders_active,
            "rules": [
                "只给原位件发单；同一件至多一张在办单。",
                "领单绑定支架后，所有在场件（含在办件自身）仍须有可用承托。",
                "工人凭当前单号报拆完；旧单号/已关闭单回报退回。",
                "确认件仍在原位可撤单，撤单恢复支架资格并允许重新领单。",
            ],
        }


def full_state(db: Database) -> dict[str, Any]:
    """一次性全量快照，便于演示与核对。"""
    return {
        "generated_at": _now_iso(),
        "stands": list_stands(db),
        "pieces": list_pieces(db),
        "orders": list_orders(db),
        "audit_recent": list_audit(db, limit=50),
    }
