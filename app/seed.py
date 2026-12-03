"""单场演示场景种子（幂等）。

特意构造了关键教学案例：
- P-02 青瓷莲瓶只由 S-A 独立承托 → 清单会把 S-A 标为“危险支架”；
- P-01 青铜鼎由 S-A、S-B 两副支架各自独立承托（冗余）；
- P-04 铸铜落地雕塑是落地件，承托列表为空也可领单。
"""
from __future__ import annotations

from .db import Database
from .services import _record_event, _bump_revision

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


def seed_demo(db: Database) -> dict[str, int]:
    inserted_stands = 0
    inserted_pieces = 0
    links = 0
    with db.write_tx() as conn:
        stand_ids: dict[str, int] = {}
        for code, name, note in DEMO_STANDS:
            row = conn.execute("SELECT id FROM stands WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
                    (code, name, note),
                )
                stand_ids[code] = int(cur.lastrowid)
                inserted_stands += 1
                _record_event(conn, "STAND_REGISTERED", "stand", code,
                               detail={"name": name, "note": note, "seed": True})
            else:
                stand_ids[code] = int(row["id"])

        for code, name, floor, stand_codes in DEMO_PIECES:
            row = conn.execute("SELECT id FROM pieces WHERE code=?", (code,)).fetchone()
            if row is None:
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
                    detail={"name": name, "floor": floor, "stand_codes": stand_codes, "seed": True},
                )
            else:
                piece_id = int(row["id"])
            for stand_code in stand_codes:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                    (piece_id, stand_ids[stand_code]),
                )
                links += cur.rowcount or 0

        if inserted_stands or inserted_pieces:
            _record_event(
                conn,
                "SCENE_SEEDED",
                "scene",
                "DEMO-EXHIBITION-01",
                detail={
                    "stands": len(DEMO_STANDS),
                    "pieces": len(DEMO_PIECES),
                    "note": "单场撤展演示场景已登记",
                },
            )
            _bump_revision(conn)

    return {
        "stands_inserted": inserted_stands,
        "pieces_inserted": inserted_pieces,
        "relations_ensured": links,
    }
