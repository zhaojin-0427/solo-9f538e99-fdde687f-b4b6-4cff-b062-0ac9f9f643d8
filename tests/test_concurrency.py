"""服务层真实线程并发测试：直接打 SQLite（每调用独立连接 + IMMEDIATE 事务）。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.db import Database
from app.errors import APIError
from app.schemas import ClaimIn, PieceIn
from app import services


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "concurrency.db")
    yield database
    database.path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        p = tmp_path / f"concurrency.db{suffix}"
        p.unlink(missing_ok=True)


def _register(db: Database, code: str, stands: list[str], floor: bool = False) -> None:
    services.register_piece(db, PieceIn(code=code, name=code, floor=floor, stand_codes=stands))


def test_concurrent_double_claim_same_piece_single_winner(db: Database):
    _register(db, "DUP", ["DUP-S"])
    barrier = threading.Barrier(2)

    def work(_: int):
        barrier.wait()
        try:
            order = services.claim_order(db, ClaimIn(piece_code="DUP", worker="w"))
            return ("ok", order["order_no"])
        except APIError as exc:
            return ("err", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(work, range(2)))

    oks = [r for r in results if r[0] == "ok"]
    errs = [r for r in results if r[0] == "err"]
    assert len(oks) == 1, results
    assert len(errs) == 1
    assert errs[0][1] in {"PIECE_ALREADY_HAS_ACTIVE_ORDER", "DUPLICATE_ACTIVE_ORDER"}
    assert len(services.list_orders(db, status="active")) == 1


def test_concurrent_claims_on_different_stands_all_succeed(db: Database):
    for i in range(4):
        _register(db, f"M{i}", [f"M{i}A", f"M{i}B"])
    barrier = threading.Barrier(4)

    def work(i: int):
        barrier.wait()
        try:
            order = services.claim_order(
                db, ClaimIn(piece_code=f"M{i}", stand_code=f"M{i}A", worker=f"w{i}")
            )
            return ("ok", order["order_no"], order["stand"]["code"])
        except APIError as exc:
            return ("err", exc.code, exc.message)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(work, range(4)))

    assert all(r[0] == "ok" for r in results), results
    assert {r[2] for r in results} == {f"M{i}A" for i in range(4)}
    assert len(services.list_orders(db, status="active")) == 4


def test_concurrent_dangerous_shared_last_stand_all_rejected(db: Database):
    # W 只有 G；C 有 G 和备份 H；C 绑 G 会让 W 失去最后支架。
    _register(db, "WITNESS", ["G"])
    _register(db, "CANDIDATE", ["G", "H"])
    barrier = threading.Barrier(3)

    def work(_: int):
        barrier.wait()
        try:
            services.claim_order(db, ClaimIn(piece_code="CANDIDATE", stand_code="G"))
            return "ok"
        except APIError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(work, range(3)))
    assert all(code == "LAST_SUPPORT_LOST" for code in results), results
    # 没有任何在办单落账
    assert services.list_orders(db, status="active") == []


def test_cancel_then_reclaim_under_threads(db: Database):
    _register(db, "CYC", ["C1", "C2"])
    first = services.claim_order(db, ClaimIn(piece_code="CYC", stand_code="C1"))
    no1 = first["order_no"]
    services.cancel_order(db, no1)
    assert services.get_piece(db, "CYC")["status"] == "in_place"

    second = services.claim_order(db, ClaimIn(piece_code="CYC", stand_code="C1"))
    assert second["order_no"] != no1
    # 旧单回报退回
    with pytest.raises(APIError) as ei:
        services.complete_order(db, no1)
    assert ei.value.code == "ORDER_NOT_ACTIVE"
    # 新单可报完
    done = services.complete_order(db, second["order_no"])
    assert done["status"] == "completed"
    assert services.get_piece(db, "CYC")["status"] == "done"


def test_floor_piece_without_stands_claimable_and_complete(db: Database):
    _register(db, "FLOOR", [], floor=True)  # 落地件留空
    order = services.claim_order(db, ClaimIn(piece_code="FLOOR"))
    assert order["status"] == "active" and order["stand"] is None
    services.complete_order(db, order["order_no"])
    assert services.get_piece(db, "FLOOR")["status"] == "done"
