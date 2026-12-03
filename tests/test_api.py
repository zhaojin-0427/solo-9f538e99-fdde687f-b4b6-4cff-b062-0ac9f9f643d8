"""FastAPI 端到端测试：演示种子、清单语义、工单状态机、错误退回。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "api_test.db"), seed_demo_flag=True)
    with TestClient(app) as c:
        yield c


def test_docs_and_health(client: TestClient):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "healthy"
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for p in ("/api/checklist", "/api/orders", "/api/pieces", "/api/stands",
              "/api/orders/{order_no}/complete", "/api/orders/{order_no}/cancel"):
        assert p in paths, p
    assert client.get("/").status_code == 200


def test_demo_checklist_marks_last_stand_danger(client: TestClient):
    r = client.get("/api/checklist")
    assert r.status_code == 200
    cl = r.json()
    assert cl["summary"]["claimable_pieces"] == 5
    impacts = {x["stand_code"]: x for x in cl["stand_impacts"]}
    assert impacts["S-A"]["danger"] is True
    assert "P-02" in impacts["S-A"]["would_strand"][0]["piece_code"]
    # S-B 同时承托 P-01（有 S-A 备份）与 P-05（有 S-C 备份），不应判危险
    assert impacts["S-B"]["danger"] is False
    # P-04 是落地件，仍在可领单清单且无支架
    p04 = next(p for p in cl["claimable_pieces"] if p["piece_code"] == "P-04")
    assert p04["floor"] is True and p04["support_count"] == 0
    # P-02 绑定其唯一支架 S-A 的选项必须被推演为不安全
    p02 = next(p for p in cl["claimable_pieces"] if p["piece_code"] == "P-02")
    opt = next(o for o in p02["bind_options"] if o["stand_code"] == "S-A")
    assert opt["safe_to_bind"] is False


def test_full_flow_floor_piece_complete_and_duplicate_reject(client: TestClient):
    r = client.post("/api/orders", json={"piece_code": "P-04", "worker": "测试工"})
    assert r.status_code == 201, r.text
    no = r.json()["order_no"]
    assert no.startswith("WO-") and r.json()["status"] == "active"

    r = client.post("/api/orders", json={"piece_code": "P-04"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PIECE_ALREADY_HAS_ACTIVE_ORDER"

    r = client.post(f"/api/orders/{no}/complete", json={"worker": "测试工"})
    assert r.status_code == 200 and r.json()["status"] == "completed"
    assert client.get("/api/pieces/P-04").json()["status"] == "done"

    # 重复报完 / 对已完单撤单都退回
    assert client.post(f"/api/orders/{no}/complete").status_code == 409
    r = client.post(f"/api/orders/{no}/cancel")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ORDER_NOT_ACTIVE"
    # 已拆完件不能再领
    r = client.post("/api/orders", json={"piece_code": "P-04"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PIECE_DISMANTLED"


def test_cancel_restores_and_reclaim_with_old_report_rejected(client: TestClient):
    # P-01 = [S-A, S-B]；绑 S-B 安全（S-B 还托 P-05，P-05 另有 S-C）
    r = client.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B"})
    assert r.status_code == 201, r.text
    no1 = r.json()["order_no"]

    r = client.post(f"/api/orders/{no1}/cancel", json={"confirm_in_place": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert r.json()["restored_stand_code"] == "S-B"

    p = client.get("/api/pieces/P-01").json()
    assert p["status"] == "in_place" and p["active_order_no"] is None

    cl = client.get("/api/checklist").json()
    sb = next(x for x in cl["stand_impacts"] if x["stand_code"] == "S-B")
    assert sb["committed_by_orders"] == []

    r = client.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B",
                                         "worker": "新工人"})
    assert r.status_code == 201, r.text
    no2 = r.json()["order_no"]
    assert no2 != no1

    # 旧单回报全部退回
    r = client.post(f"/api/orders/{no1}/complete", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ORDER_NOT_ACTIVE"
    r = client.post("/api/orders/report-complete", json={"order_no": no1})
    assert r.status_code == 409

    # 当前新单可报完
    r = client.post(f"/api/orders/{no2}/complete", json={})
    assert r.status_code == 200 and r.json()["status"] == "completed"


def test_dangerous_claim_blocked_and_rolls_back(client: TestClient):
    # P-01 绑 S-A 会使仅靠 S-A 的 P-02 失托
    r = client.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-A"})
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "LAST_SUPPORT_LOST"
    codes = [v["piece_code"] for v in body["error"]["details"]["violations"]]
    assert "P-02" in codes
    # 回滚后 P-01 仍是原位、没有在办单
    p = client.get("/api/pieces/P-01").json()
    assert p["status"] == "in_place" and p["active_order_no"] is None
    assert client.get("/api/orders", params={"status": "active"}).json()["orders"] == []

    # P-02 绑自己唯一支架同样被拒（自身报完前仍须承托）
    r = client.post("/api/orders", json={"piece_code": "P-02", "stand_code": "S-A"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_SUPPORT_LOST"


def test_register_piece_flexible_and_conflict(client: TestClient):
    r = client.post("/api/pieces", json={
        "code": "T-01", "name": "临时件",
        "supports": ["X-1", {"code": "X-2", "name": "二号架"}],
    })
    assert r.status_code == 201, r.text
    p = r.json()
    assert {s["code"] for s in p["supports"]} == {"X-1", "X-2"}
    assert client.get("/api/stands/X-2").json()["name"] == "二号架"

    assert client.post("/api/pieces", json={"code": "T-01"}).status_code == 409
    assert client.post("/api/orders", json={}).status_code == 400

    # 不存在的件 / 支架
    assert client.post("/api/orders", json={"piece_code": "NOPE"}).status_code == 404
    assert client.post("/api/orders", json={"piece_code": "P-01", "stand_code": "NO-S"}).status_code == 404
    # 支架不属于该件登记集合
    assert client.post("/api/orders", json={"piece_code": "P-04", "stand_code": "S-A"}).status_code == 400


def test_checklist_uses_snapshot_revision_and_audit(client: TestClient):
    cl1 = client.get("/api/checklist").json()
    rev1 = cl1["snapshot"]["revision"]
    client.post("/api/orders", json={"piece_code": "P-03", "stand_code": "S-C"})
    cl2 = client.get("/api/checklist").json()
    assert cl2["snapshot"]["revision"] == rev1 + 1
    events = client.get("/api/audit?limit=50").json()["events"]
    actions = {e["action"] for e in events}
    assert "ORDER_CLAIMED" in actions and "PIECE_REGISTERED" in actions


def test_admin_reset_requires_confirm(client: TestClient):
    assert client.post("/api/admin/reset").status_code == 400
    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200 and r.json()["reset"] is True
    cl = client.get("/api/checklist").json()
    assert cl["summary"]["pieces_total"] == 5
