"""舱位配重校核测试：单舱/整船同时承重核验、分舱放行签条、驳船交接与交接复算。

场景对应：前舱上限 30 吨、整船上限 70 吨，前舱从 28 增到 33 吨（迟到 5 吨），
全船 63 吨；后舱闭窗前先交驳船，再撤下 5 吨前舱货办理整船派用，
核对已占重量和发出的两种签条。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.services.stowage import (
    HoldState,
    Reason,
    SlipKind,
    SlipStatus,
    StowageBoard,
    TicketStatus,
)

client = TestClient(app)

FORE, AFT = "前舱", "后舱"


def _board() -> StowageBoard:
    """前舱上限 30t（F1+F2+F3=28t）、后舱上限 40t（A1+A2=30t）、整船上限 70t。"""
    board = StowageBoard(
        plan_id=0, ship_limit=70.0,
        holds={FORE: HoldState(FORE, 30.0), AFT: HoldState(AFT, 40.0)})
    for tid, hold, weight in [("F1", FORE, 10), ("F2", FORE, 8), ("F3", FORE, 10),
                              ("A1", AFT, 15), ("A2", AFT, 15)]:
        assert board.add_ticket(tid, hold, weight).approved
    return board


# ── 引擎：承重核验 ─────────────────────────────────────────────────

def test_hold_over_limit_rejected_even_when_ship_not_overloaded():
    """即使整船未超载，单舱重量也不能超过该舱上限。"""
    board = _board()
    board.add_ticket("F4", FORE, 5)  # 前舱 33t，全船 63t ≤ 70t
    decision = board.request_hold_release(FORE)
    assert not decision.approved
    assert decision.reason is Reason.HOLD_OVER_LIMIT
    assert "即使整船未超载" in decision.detail
    assert board.slips == []


def test_ship_over_limit_rejected_even_when_hold_ok():
    """单舱达标但整船超载时，单舱放行同样不准。"""
    board = _board()
    board.ship_limit = 25.0  # 整船上限低于前舱占用 28t
    decision = board.request_hold_release(FORE)
    assert not decision.approved
    assert decision.reason is Reason.SHIP_OVER_LIMIT


def test_simultaneous_requests_evaluated_on_same_snapshot():
    """调度员同时提交单舱放行申请与整船离港申请：同一快照评估。"""
    board = _board()
    board.add_ticket("F4", FORE, 5)  # 迟到货与前舱整船配载冲突
    d_hold, d_ship = board.submit([
        {"type": "hold_release", "hold_id": FORE},
        {"type": "ship_departure"},
    ])
    assert d_hold.reason is Reason.HOLD_OVER_LIMIT
    assert d_ship.reason is Reason.HOLD_OVER_LIMIT
    assert board.slips == []  # 均未签发


def test_hold_release_issues_slip_with_limit_snapshot():
    board = _board()
    decision = board.request_hold_release(AFT)
    assert decision.approved
    slip = decision.slip
    assert slip is not None and slip.kind is SlipKind.HOLD_RELEASE
    assert slip.limit_snapshot == 40.0
    assert slip.ticket_ids == ("A1", "A2")
    assert board.tickets["A1"].status is TicketStatus.HOLD_RELEASED
    # 装载员凭签条交接清单
    assert board.handover_manifest(AFT) == ("A1", "A2")
    assert board.handover_manifest(FORE) == ()
    # 重复申请幂等，不重复签发
    again = board.request_hold_release(AFT)
    assert again.approved and again.slip is slip


# ── 引擎：驳船交接与窗口 ───────────────────────────────────────────

def test_barge_handover_requires_slip_and_open_window():
    board = _board()
    # 未核准的舱不能交驳船
    denied = board.barge_handover(FORE)
    assert denied.reason is Reason.NO_ACTIVE_SLIP
    # 已条件放行的舱可先交驳船
    board.request_hold_release(AFT)
    handed = board.barge_handover(AFT)
    assert handed.approved
    assert board.tickets["A1"].status is TicketStatus.BARGE_HANDED
    # 闭窗后驳船不再接收
    board.close_hold_window(AFT)
    closed = board.barge_handover(AFT)
    assert closed.reason is Reason.HOLD_WINDOW_CLOSED


# ── 引擎：交接复算与改配 ───────────────────────────────────────────

def test_recheck_uses_snapshot_not_later_changed_limit():
    """值班交接后按放行时采用的舱位上限复算，后改的上限不覆盖旧签条。"""
    board = _board()
    slip = board.request_hold_release(AFT).slip
    board.change_hold_limit(AFT, 25.0)  # 后改的上限低于当前占用 30t
    (report,) = board.shift_handover_recheck()
    assert report.ok  # 30t ≤ 快照 40t
    assert report.limit_snapshot == 40.0
    assert report.current_limit == 25.0
    assert slip.status is SlipStatus.ACTIVE  # 旧签条不被覆盖


def test_recheck_fails_when_weight_exceeds_snapshot():
    board = _board()
    slip = board.request_hold_release(AFT).slip
    board.add_ticket("A3", AFT, 12)  # 后舱 42t > 快照 40t
    (report,) = board.shift_handover_recheck()
    assert not report.ok
    assert slip.status is SlipStatus.RECHECK_FAILED
    assert board.tickets["A1"].status is TicketStatus.MANIFESTED  # 退回待核


def test_released_ticket_cannot_be_removed_but_unsigned_hold_can_restow():
    """已签发放行的货票被签条锁定；未核准的舱可继续改配。"""
    board = _board()
    board.request_hold_release(AFT)
    locked = board.remove_ticket("A1")
    assert locked.reason is Reason.TICKET_LOCKED_BY_SLIP
    removed = board.remove_ticket("F3")
    assert removed.approved
    assert board.hold_occupied(FORE) == 18.0


def test_released_tickets_occupy_weight_only_once():
    """已签发放行的货票再参加整船配载时只能占用一次载重。"""
    board = _board()
    board.request_hold_release(AFT)          # 后舱 30t 先签发
    departure = board.request_ship_departure()  # 再参加整船配载
    assert departure.approved
    # 两张签条合计涉及 30t + 58t，但整船实际占用仍按票去重为 58t
    assert board.ship_occupied() == 58.0
    view = board.assignment_view()
    assert view["with_hold_slip"] == ["A1", "A2"]
    assert view["awaiting_ship_slip"] == []


# ── HTTP 端到端：题干完整场景 ──────────────────────────────────────

def _create(module: str, fields: dict) -> int:
    resp = client.post(f"/api/{module}", json={"values": fields})
    assert resp.status_code == 200, f"创建 {module} 失败: {resp.text}"
    data = resp.json()
    assert data["ok"], f"创建 {module}: {data.get('message')}"
    return data["entry"]["id"]


def _stowage_action(plan_id: int, action: str, params: dict | None = None) -> dict:
    resp = client.post(f"/api/load-plan/{plan_id}/stowage/actions",
                       json={"action": action, "params": params or {}})
    assert resp.status_code == 200
    return resp.json()


def _stowage_status(plan_id: int) -> dict:
    resp = client.get(f"/api/load-plan/{plan_id}/stowage")
    assert resp.status_code == 200
    return resp.json()


def test_full_stowage_scenario_over_http():
    # 登记船舶/航线/航次/运单/配载计划（装载顺序 + 舱位分配已存在）
    vessel_id = _create("vessel", {
        "船名": "测试驳运船", "船舶类型": "散货船", "载重吨位": "70吨"})
    route_id = _create("route", {
        "起点港": "测试装港", "终点港": "测试卸港", "航程公里": "120公里"})
    voyage_id = _create("voyage", {
        "航次编号": "TEST-STOW-001", "计划开航": "2026-11-28", "预计到达": "2026-11-29",
        "vessel_id": vessel_id, "route_id": route_id})
    manifest_id = _create("cargo_manifest", {
        "货物品名": "测试散货", "托运重量": "58", "装货港": "测试装港", "卸货港": "测试卸港",
        "voyage_id": voyage_id})
    plan_id = _create("load_plan", {
        "装载顺序": "先前舱后后舱", "舱位分配": "前舱28吨,后舱30吨",
        "voyage_id": voyage_id, "cargo_manifest_id": manifest_id})

    # 初始化配重校核：前舱上限 30t、后舱上限 40t、整船上限 70t
    resp = client.post(f"/api/load-plan/{plan_id}/stowage/setup", json={
        "ship_limit": 70,
        "holds": [{"hold_id": FORE, "limit": 30}, {"hold_id": AFT, "limit": 40}],
        "tickets": [
            {"ticket_id": "F1", "hold_id": FORE, "weight": 10},
            {"ticket_id": "F2", "hold_id": FORE, "weight": 8},
            {"ticket_id": "F3", "hold_id": FORE, "weight": 10},
            {"ticket_id": "A1", "hold_id": AFT, "weight": 15},
            {"ticket_id": "A2", "hold_id": AFT, "weight": 15},
        ],
    })
    assert resp.json()["ok"], resp.json()
    status = _stowage_status(plan_id)
    assert status["ship_occupied"] == 58
    assert status["vessel_id"] == vessel_id  # 船舶登记关联（沿航次解析）

    # 一票迟到的前舱货：前舱 28 → 33t，全船 63t
    arrived = _stowage_action(plan_id, "到货登记",
                              {"ticket_id": "F4", "hold_id": FORE, "weight": 5})
    assert arrived["ok"]
    status = _stowage_status(plan_id)
    assert status["ship_occupied"] == 63

    # 调度员同时提交单舱放行申请与整船离港申请 → 双双被前舱超限拦下
    batch = _stowage_action(plan_id, "提交申请", {"requests": [
        {"type": "hold_release", "hold_id": FORE},
        {"type": "ship_departure"},
    ]})
    assert not batch["ok"]
    d_hold, d_ship = batch["entry"]["decisions"]
    assert d_hold["reason"] == "HOLD_OVER_LIMIT"
    assert d_ship["reason"] == "HOLD_OVER_LIMIT"
    assert "即使整船未超载" in d_hold["detail"]  # 63t ≤ 70t 也不准
    assert _stowage_status(plan_id)["slips"] == []

    # 后舱单舱放行：签发分舱放行签条，装载员凭签条交接
    released = _stowage_action(plan_id, "单舱放行", {"hold_id": AFT})
    assert released["ok"]
    assert released["entry"]["decision"]["slip_id"] == "HR-001"
    status = _stowage_status(plan_id)
    aft = next(h for h in status["holds"] if h["hold_id"] == AFT)
    assert aft["released"] and aft["handover_manifest"] == ["A1", "A2"]

    # 后舱闭窗前办理驳货；前舱无签条不能交
    denied = _stowage_action(plan_id, "驳船交接", {"hold_id": FORE})
    assert denied["entry"]["decision"]["reason"] == "NO_ACTIVE_SLIP"
    handed = _stowage_action(plan_id, "驳船交接", {"hold_id": AFT})
    assert handed["ok"]
    _stowage_action(plan_id, "舱口闭窗", {"hold_id": AFT})
    closed = _stowage_action(plan_id, "驳船交接", {"hold_id": AFT})
    assert closed["entry"]["decision"]["reason"] == "HOLD_WINDOW_CLOSED"

    # 值班交接：后舱上限被改为 25t，复算仍按放行时快照 40t，旧签条有效
    _stowage_action(plan_id, "调整舱上限", {"hold_id": AFT, "limit": 25})
    recheck = _stowage_action(plan_id, "交接复算")
    assert recheck["ok"]
    (report,) = recheck["entry"]["reports"]
    assert report["limit_snapshot"] == 40 and report["current_limit"] == 25
    assert report["occupied"] == 30 and report["ok"]

    # 已签发的 A1 不能撤；未核准的前舱可继续改配：撤下 5 吨迟到货 F4
    locked = _stowage_action(plan_id, "撤下货票", {"ticket_id": "A1"})
    assert locked["entry"]["decision"]["reason"] == "TICKET_LOCKED_BY_SLIP"
    removed = _stowage_action(plan_id, "撤下货票", {"ticket_id": "F4"})
    assert removed["ok"]
    status = _stowage_status(plan_id)
    assert status["ship_occupied"] == 58

    # 派用请求分清两类货票：A1/A2 已有签条，F1/F2/F3 须等整船签发
    assert status["assignment"]["with_hold_slip"] == ["A1", "A2"]
    assert status["assignment"]["awaiting_ship_slip"] == ["F1", "F2", "F3"]

    # 整船派用：后舱按快照 40t 复算通过，签发整船签条
    departure = _stowage_action(plan_id, "整船离港")
    assert departure["ok"], departure
    assert departure["entry"]["decision"]["slip_id"] == "SD-001"

    # 核对已占重量：前舱 28t、后舱 30t、全船 58t，每票只计一次
    status = _stowage_status(plan_id)
    occupied = {h["hold_id"]: h["occupied"] for h in status["holds"]}
    assert occupied == {FORE: 28, AFT: 30}
    assert status["ship_occupied"] == 58

    # 核对发出的两种签条
    slips = {s["slip_id"]: s for s in status["slips"]}
    assert slips["HR-001"]["kind"] == "分舱放行签条"
    assert slips["HR-001"]["limit_snapshot"] == 40
    assert slips["SD-001"]["kind"] == "整船签发签条"
    assert slips["SD-001"]["limit_snapshot"] == 70
    tickets = {t["ticket_id"]: t["status"] for t in status["tickets"]}
    assert tickets["A1"] == "已交驳船"
    assert tickets["F1"] == "整船签发"
    assert tickets["F4"] == "已撤下"

    # 船舶登记关联分舱放行签条
    resp = client.get(f"/api/pipeline/vessel/{vessel_id}/release-slips")
    assert resp.status_code == 200
    linked = resp.json()
    assert linked["found"] and linked["vessel_name"] == "测试驳运船"
    kinds = {s["kind"] for s in linked["release_slips"]}
    assert kinds == {"分舱放行签条", "整船签发签条"}
